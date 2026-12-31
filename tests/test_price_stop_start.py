from collections.abc import Callable, Iterable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import replace
from datetime import date, datetime
from decimal import Decimal
from threading import Event
from typing import Any

import pytest
from django.db import connection, connections, transaction
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from pyracast.accounts.authorization import Member
from pyracast.background.failures import BACK_OFF, Deferrals
from pyracast.db import read_snapshot
from pyracast.epias import TIMEZONE
from pyracast.incidents.evidence import PRICE_CALL
from pyracast.incidents.models import IncidentRevision, PlantIncident
from pyracast.incidents.operations import (
    create_incidents,
    set_price_stops,
    settle_price_calls,
)
from pyracast.incidents.price_calls import PriceCall, price_calls_of
from pyracast.method_forecasts import price_stop_past, price_stop_runtime
from pyracast.method_forecasts.price_stop_limits import days_with_limit
from pyracast.method_forecasts.price_stop_past import enter_past_price_stops
from pyracast.method_forecasts.price_stop_runtime import enter_price_stops, price_awaited
from pyracast.method_forecasts.price_stops import price_stop_calls
from pyracast.method_forecasts.runtime import lock_plant_for_forecast
from pyracast.plants.capacity import capacity_rows, latest_capacity
from pyracast.plants.models import Plant, RegimeOrigin
from pyracast.plants.regime import RegimeRow, record_regime
from tests.support.domain import System
from tests.support.meter_periods import Meter, attach, detach
from tests.support.plant_operations import replace_capacity_rows
from tests.support.price_stops import DAY, HOUR, MONDAY, meter, prices, site
from tests.support.price_stops import market_fixture as market_fixture
from tests.support.production_history import upload

pytestmark = [pytest.mark.django_db(transaction=True), pytest.mark.usefixtures("market")]

NEW_YEAR = datetime(2027, 1, 1, tzinfo=TIMEZONE)
FIRST = (NEW_YEAR - MONDAY).days
EVENING = NEW_YEAR - 5 * HOUR
MINUTE = HOUR / 60
CHEAP = range(10, 14)

type Clock = Callable[[datetime], None]


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> Clock:
    monkeypatch.setattr(price_stop_runtime, "_tried", {})
    monkeypatch.setattr(price_stop_past, "_settled", {})
    for module in (price_stop_runtime, price_stop_past):
        monkeypatch.setattr(module, "_failed", Deferrals(BACK_OFF))
    return lambda moment: monkeypatch.setattr(timezone, "now", lambda: moment)


def day_prices(cheap: str = "0", **hours: str) -> dict[str, str]:
    return {
        str(hour): hours.get(f"h{hour}", cheap if hour in CHEAP else "500") for hour in range(24)
    }


def paid_until_new_year(system: System, plant: Plant, scheme: str = "yekdem") -> None:
    record_regime(
        plant,
        [
            RegimeRow(
                1,
                date(2026, 10, 1),
                "licensed",
                "self",
                scheme=scheme,
                scheme_ends_on=date(2026, 12, 31),
            )
        ],
        actor=system.member,
        revision=2,
        recorded_at=MONDAY,
        origin=RegimeOrigin.WORKSPACE,
    )


def pays(system: System, plant: Plant, *changes: tuple[date, str]) -> None:
    """The record a firm enters after its support ended: each scheme from its first day."""
    ended = RegimeRow(
        1,
        date(2026, 10, 1),
        "licensed",
        "self",
        scheme="yekdem",
        scheme_ends_on=date(2026, 12, 31),
    )
    rows = [
        replace(ended, entry=entry, first_day=first, scheme=scheme, scheme_ends_on=None)
        for entry, (first, scheme) in enumerate(changes, start=2)
    ]
    record_regime(
        plant,
        [ended, *rows],
        actor=system.member,
        revision=3,
        recorded_at=timezone.now(),
        origin=RegimeOrigin.WORKSPACE,
    )


def step(clock: Clock, moment: datetime) -> None:
    clock(moment)
    enter_price_stops(moment)


def output(clock: Clock, plant: tuple[System, Plant], day: int, mwh: str) -> None:
    """What the plant delivered in the cheap hours of a day, read the evening of that day. It ran
    at eight in the morning."""
    clock(NEW_YEAR + day * DAY + 20 * HOUR)
    upload(
        *plant,
        [meter(FIRST + day, "4", 8), *(meter(FIRST + day, mwh, hour) for hour in CHEAP)],
    )


def stops(plant: Plant, day: int = 0) -> list[tuple[int, int]]:
    start = NEW_YEAR + day * DAY
    return [
        (round((row.starts_at - start) / HOUR), round(((row.ends_at or start) - start) / HOUR))
        for row in PlantIncident.objects.filter(
            plant=plant,
            automatic=True,
            cancelled_at__isnull=True,
            starts_at__gte=start,
            starts_at__lt=start + DAY,
        ).order_by("starts_at")
    ]


def reasons(plant: Plant, day: int = 0) -> list[tuple[str, float]]:
    """What the limit of each stop rests on, and the limit."""
    start = NEW_YEAR + day * DAY
    calls = [
        row.snapshot[PRICE_CALL]
        for row in IncidentRevision.objects.filter(
            incident__plant=plant,
            incident__starts_at__gte=start,
            incident__starts_at__lt=start + DAY,
        ).order_by("pk")
    ]
    return [(call["basis"], float(call["limit"])) for call in calls]


def test_a_plant_whose_fixed_pay_ends_is_called_from_its_first_market_day(clock: Clock) -> None:
    system, plant = site("leaves")
    paid_until_new_year(system, plant)
    # Under its fixed price it ran in every cheap hour, on the last evening too.
    for day in (-3, -2, -1):
        prices(FIRST + day, NEW_YEAR + (day - 1) * DAY + 14 * HOUR, 1, **day_prices())
        output(clock, (system, plant), day, "5")
    step(clock, NEW_YEAR - 2 * DAY + 15 * HOUR)
    assert not PlantIncident.objects.exists()

    prices(FIRST, NEW_YEAR - 10 * HOUR, 1, **day_prices(h11="100", h13="100.01", h15="0"))
    step(clock, EVENING)
    assert stops(plant) == [(10, 13), (15, 16)]
    assert reasons(plant) == [("starting limit", 100)] * 2
    price_stop_runtime._tried.clear()
    step(clock, EVENING + HOUR)
    assert IncidentRevision.objects.count() == 2


def test_a_plant_that_runs_at_a_free_price_is_called_no_more_two_days_later(clock: Clock) -> None:
    system, plant = site("runs")
    paid_until_new_year(system, plant)
    for day in range(6):
        prices(FIRST + day, NEW_YEAR + (day - 1) * DAY + 14 * HOUR, 1, **day_prices())
    # It ran on the first day, stood on the third and ran on the fourth.
    produced = {0: "5", 1: "5", 2: "0", 3: "5"}
    called = []
    for day in range(6):
        step(clock, NEW_YEAR + (day - 1) * DAY + 21 * HOUR)
        called.append(bool(stops(plant, day)))
        if day in produced:
            output(clock, (system, plant), day, produced[day])
    assert called == [True, True, False, False, True, False]


def test_the_learned_limit_follows_the_starting_one(clock: Clock) -> None:
    system, plant = site("learns")
    paid_until_new_year(system, plant)
    for day in range(6):
        prices(FIRST + day, NEW_YEAR + (day - 1) * DAY + 14 * HOUR, 1, **day_prices(h12="120"))
    for day in range(6):
        step(clock, NEW_YEAR + (day - 1) * DAY + 21 * HOUR)
        output(clock, (system, plant), day, "0")
    # Its first two days are no evidence of a habit; the next two are.
    assert [reasons(plant, day)[0] for day in range(6)] == [
        *[("starting limit", 100)] * 5,
        ("learned limit", 120),
    ]
    assert (stops(plant, 4), stops(plant, 5)) == ([(10, 12), (13, 14)], [(10, 14)])


@pytest.mark.parametrize(
    ("scheme", "ends", "called"),
    [
        ("market", False, True),
        ("yekdem", False, False),
        ("yeka", True, True),
        ("other", True, False),
    ],
)
def test_only_market_pay_starts_without_any_reading(
    clock: Clock, scheme: str, ends: bool, called: bool
) -> None:
    system, plant = site("empty", scheme)
    if ends:
        paid_until_new_year(system, plant, scheme)
    prices(FIRST, EVENING, 1, **day_prices())
    step(clock, EVENING)
    assert stops(plant) == ([(10, 14)] if called else [])


def supported(monkeypatch: pytest.MonkeyPatch, system: System, plant: Plant) -> None:
    attach(monkeypatch, plant, system.admin, EVENING, Meter(3208, code="40W000005014943Y"))


def disconnected(monkeypatch: pytest.MonkeyPatch, system: System, plant: Plant) -> None:
    detach(monkeypatch, plant, system.admin, EVENING)


def with_battery(_: pytest.MonkeyPatch, system: System, plant: Plant) -> None:
    capacity = latest_capacity(plant.pk)
    assert capacity is not None
    replace_capacity_rows(
        plant,
        tuple(
            replace(row, storage=replace(row.storage, present=True))
            for row in capacity_rows(capacity)
        ),
    )


def switched_off(_: pytest.MonkeyPatch, system: System, plant: Plant) -> None:
    set_price_stops(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        automatic=False,
    )


@pytest.mark.parametrize("hindrance", [supported, disconnected, with_battery, switched_off])
def test_what_speaks_against_a_stop_speaks_against_the_first_one(
    clock: Clock, monkeypatch: pytest.MonkeyPatch, hindrance: Callable[..., None]
) -> None:
    _, called = site("called")
    system, plant = site("hindered")
    clock(EVENING)
    hindrance(monkeypatch, system, plant)
    prices(FIRST, EVENING, 1, **day_prices())
    step(clock, EVENING + HOUR)
    assert (stops(called), stops(plant)) == ([(10, 14)], [])


def test_a_persons_plan_and_a_corrected_price_change_the_first_stop(clock: Clock) -> None:
    system, plant = site("planned")
    clock(EVENING)
    create_incidents(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        periods=[(NEW_YEAR + 11 * HOUR, NEW_YEAR + 12 * HOUR)],
        kind="price",
        title="",
        notes="",
        effect="plant_stopped",
        stations_out=[],
        available_dc_mw=None,
    )
    prices(FIRST, EVENING, 1, **day_prices())
    step(clock, EVENING)
    assert stops(plant) == [(10, 11), (12, 14)]
    prices(FIRST, EVENING + HOUR, 2, **{"13": "100.01"})
    step(clock, EVENING + HOUR)
    assert stops(plant) == [(10, 11), (12, 13)]


def decided(plant: Plant, days: Iterable[date], now: datetime) -> list[str]:
    with read_snapshot():
        calls = price_stop_calls(plant, tuple(days), as_of=now)
    return [str(calls[day].decision.reason) for day in calls]


def test_days_before_the_start_keep_their_answer(clock: Clock, settings: Any) -> None:
    settings.PYRACAST_PRICE_STOP_PAST = "all"
    system, plant = site("past")
    now = NEW_YEAR + 2 * DAY + 4 * HOUR
    for day in (-2, -1, 0, 1):
        prices(FIRST + day, NEW_YEAR + (day - 1) * DAY + 14 * HOUR, 1, **day_prices())
    clock(now)
    upload(system, plant, [meter(FIRST - 3, "4")])
    enter_past_price_stops(now)
    assert [stops(plant, day) for day in (-2, -1, 0, 1)] == [[], [], [(10, 14)], [(10, 14)]]
    assert reasons(plant, 1) == [("starting limit", 100)]

    old, new = (NEW_YEAR - DAY).date(), NEW_YEAR.date()
    assert decided(plant, (old, new), now) == ["fewer than two stop dates", "starting limit"]
    # The learning leaves out the hours that stood only where a call protects the day.
    assert days_with_limit(plant, (old, new), as_of=now) == {new}


def test_a_new_name_of_the_rule_rewrites_no_past_stop(
    clock: Clock, settings: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings.PYRACAST_PRICE_STOP_PAST = "all"
    system, plant = site("renamed")
    now = NEW_YEAR - DAY + 4 * HOUR
    clock(now)
    for day in range(-7, -1):
        prices(FIRST + day, NEW_YEAR + (day - 1) * DAY + 14 * HOUR, 1, **day_prices())
    upload(system, plant, [meter(FIRST - 9, "4")])
    upload(
        system, plant, [meter(FIRST + day, "0", hour) for day in range(-7, -2) for hour in CHEAP]
    )
    with monkeypatch.context() as before:
        before.setattr(price_stop_runtime, "RULE_VERSION", "price-stops-1")
        enter_past_price_stops(now)
    written = list(IncidentRevision.objects.order_by("pk").values("pk", "snapshot"))
    assert written
    clock(now + HOUR)
    price_stop_past._settled.clear()
    enter_past_price_stops(now + HOUR)
    assert plant.pk in price_stop_past._settled
    assert list(IncidentRevision.objects.order_by("pk").values("pk", "snapshot")) == written


@pytest.mark.parametrize(("between", "called"), [("market", False), ("other", True)])
def test_only_a_break_in_market_pay_empties_what_the_plant_did(
    clock: Clock, between: str, called: bool
) -> None:
    system, plant = site("renews")
    paid_until_new_year(system, plant)
    for day in (0, 3):
        prices(FIRST + day, NEW_YEAR + (day - 1) * DAY + 14 * HOUR, 1, **day_prices())
    output(clock, (system, plant), 0, "5")
    pays(system, plant, (date(2027, 1, 2), between), (date(2027, 1, 3), "market"))
    # The day before the last two is what counts, and on the first of January it ran.
    step(clock, NEW_YEAR + 2 * DAY + 21 * HOUR)
    assert bool(stops(plant, 3)) is called


def test_a_price_corrected_while_the_stop_is_written_is_applied_in_the_next_cycle(
    clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Also with more plants waiting than a cycle takes."""
    monkeypatch.setattr(price_stop_runtime, "PLANTS_PER_CYCLE", 1)
    plant, *waiting = [site(label)[1] for label in ("corrected", "second", "third")]
    prices(FIRST, EVENING, 1, **day_prices())

    def correct() -> None:
        try:
            prices(FIRST, EVENING, 2, **{"13": "500"})
        finally:
            connections.close_all()

    def corrected_meanwhile(*args: Any, **values: Any) -> bool:
        with ThreadPoolExecutor(1) as pool:
            pool.submit(correct).result(timeout=10)
        return settle_price_calls(*args, **values)

    with monkeypatch.context() as writing:
        writing.setattr(price_stop_runtime, "settle_price_calls", corrected_meanwhile)
        step(clock, EVENING)
    assert stops(plant) == [(10, 14)]
    step(clock, EVENING + MINUTE)
    assert stops(plant) == [(10, 13)]
    for cycle in (2, 3):
        step(clock, EVENING + cycle * MINUTE)
    assert [stops(row) for row in waiting] == [[(10, 13)]] * 2


def test_a_stop_that_the_pay_ended_goes_in_the_first_cycle_after_a_restart(
    clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(price_stop_runtime, "PLANTS_PER_CYCLE", 1)
    stay = [site(label)[1] for label in ("first", "second")]
    system, leaves = site("leaves")
    prices(FIRST, EVENING, 1, **day_prices())
    for cycle in range(3):
        step(clock, EVENING + cycle * MINUTE)
    assert [stops(plant) for plant in (*stay, leaves)] == [[(10, 14)]] * 3

    pays(system, leaves, (date(2027, 1, 1), "yekdem"))
    price_stop_runtime._tried.clear()
    step(clock, EVENING + 3 * MINUTE)
    assert [stops(plant) for plant in (*stay, leaves)] == [[(10, 14)], [(10, 14)], []]


@contextmanager
def held_by_another_worker(plants: Iterable[Plant]) -> Iterator[None]:
    taken, done = Event(), Event()

    def hold() -> None:
        try:
            with transaction.atomic():
                rows = Plant.objects.select_for_update().filter(pk__in=[row.pk for row in plants])
                assert rows.count() == len(list(rows))
                taken.set()
                assert done.wait(60)
        finally:
            connections.close_all()

    with ThreadPoolExecutor(1) as pool:
        holding = pool.submit(hold)
        try:
            assert taken.wait(30)
            yield
        finally:
            done.set()
            holding.result(timeout=30)


def test_plants_that_another_worker_holds_do_not_hold_up_the_others(clock: Clock) -> None:
    held = [site(f"held-{n}")[1] for n in range(price_stop_runtime.PLANTS_PER_CYCLE)]
    _, free = site("free")
    prices(FIRST, EVENING, 1, **day_prices())
    with held_by_another_worker(held):
        step(clock, EVENING)
        assert not PlantIncident.objects.exists()
        step(clock, EVENING + MINUTE)
        assert stops(free) == [(10, 14)]
    step(clock, EVENING + 2 * MINUTE)
    assert [stops(plant) for plant in held] == [[(10, 14)]] * len(held)


def test_a_plant_that_no_price_stops_costs_nothing(
    clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    site("fixed", "yekdem")
    _, called = site("called")
    prices(FIRST, EVENING, 1, **day_prices())
    step(clock, EVENING)
    assert stops(called) == [(10, 14)]
    locked: list[int] = []

    def noted(tenant: int, region: int, plant: int, *, nowait: bool = False) -> Plant | None:
        locked.append(plant)
        return lock_plant_for_forecast(tenant, region, plant, nowait=nowait)

    monkeypatch.setattr(price_stop_runtime, "lock_plant_for_forecast", noted)

    def queries_after_a_restart() -> int:
        price_stop_runtime._tried.clear()
        with CaptureQueriesContext(connection) as queries:
            step(clock, EVENING + MINUTE)
        return len(queries)

    before = queries_after_a_restart()
    for label in ("second", "third"):
        site(label, "yekdem")
    assert queries_after_a_restart() == before
    assert locked == [called.pk] * 2


def test_prices_are_awaited_wherever_the_market_pays_tomorrow(
    clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    leaving, fixed, battery = site("leaving"), site("fixed", "yekdem"), site("battery")
    paid_until_new_year(*leaving)
    clock(NEW_YEAR - 3 * DAY)
    with_battery(monkeypatch, *battery)

    def awaited(day: int) -> list[bool]:
        """In the morning of the day before."""
        morning = NEW_YEAR + (day - 1) * DAY + 9 * HOUR
        clock(morning)
        when = (NEW_YEAR + day * DAY).date()
        return [price_awaited(plant.pk, when, morning) for _, plant in (leaving, fixed, battery)]

    assert awaited(-1) == [False, False, True]
    assert awaited(0) == [True, False, True]
    # No matter what it did at such prices, and without reading it.
    prices(FIRST, NEW_YEAR - 10 * HOUR, 1, **day_prices())
    output(clock, leaving, 0, "5")
    with CaptureQueriesContext(connection) as queries:
        assert awaited(3) == [True, False, True]
    assert not [query for query in queries if "observation" in query["sql"]]
    switched_off(monkeypatch, *leaving)
    assert awaited(3) == [False, False, True]


def test_a_stop_of_the_first_rule_stands_under_the_next_one(
    clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    system, plant = site("before")
    clock(NEW_YEAR - 2 * DAY)
    for day in (-10, -9, -8):
        prices(FIRST + day, NEW_YEAR + (day - 1) * DAY + 14 * HOUR, 1, **day_prices("5"))
    upload(system, plant, [meter(FIRST - 13, "4")])
    upload(
        system, plant, [meter(FIRST + day, "0", hour) for day in (-10, -9, -8) for hour in CHEAP]
    )
    prices(FIRST, EVENING, 1, **day_prices("5"))
    written = PriceCall.as_dict

    def by_the_first_rule(call: PriceCall) -> dict[str, object]:
        return {name: value for name, value in written(call).items() if name != "basis"}

    with monkeypatch.context() as before:
        before.setattr(price_stop_runtime, "RULE_VERSION", "price-stops-1")
        before.setattr(PriceCall, "as_dict", by_the_first_rule)
        step(clock, EVENING)
    (row,) = PlantIncident.objects.all()
    (first,) = IncidentRevision.objects.all()
    assert set(first.snapshot[PRICE_CALL]) == {"rule", "limit", "pay", "prices"}
    assert price_calls_of([row])[row.pk].basis == "learned limit"

    price_stop_runtime._tried.clear()
    step(clock, EVENING + HOUR)
    assert price_stop_runtime._tried[plant.pk].facts
    assert IncidentRevision.objects.get() == first

    # A change of its facts is told by the present rule.
    prices(FIRST, EVENING + 2 * HOUR, 2, **{"11": "4"})
    step(clock, EVENING + 2 * HOUR)
    newest = IncidentRevision.objects.get(incident=row, revision=2).snapshot[PRICE_CALL]
    assert (newest["rule"], newest["basis"]) == ("price-stops-3", "learned limit")


def test_days_before_2027_keep_their_stops_and_forecasts_row_for_row(
    clock: Clock, settings: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from pyracast.method_forecasts.forecast_update_scope import assess_plant_calls
    from pyracast.method_forecasts.inputs import prepare
    from pyracast.method_forecasts.retrospective import day_ahead_slot
    from pyracast.method_forecasts.retrospective_freshness import SlotState, classify_slots
    from pyracast.method_forecasts.retrospective_runtime import past_weather_site
    from pyracast.openmeteo.access import Mode
    from pyracast.plants.models import MethodIssue, MethodIssueOrigin, PlantMethodFacts
    from pyracast.plants.present_version import PRESENT_VERSION
    from tests.support.method_issues import capacity_of
    from tests.support.retrospective import held_issue

    settings.PYRACAST_PRICE_STOP_PAST = "all"
    system, plant = site("before-2027")
    # 04:00 on 1 January 2027 settles past days through 31 December 2026 inclusive.
    new_year_morning = NEW_YEAR + 4 * HOUR
    clock(new_year_morning)
    # Include a 350 TL standing hour in Dec 2026: it must remain ignored before 2027.
    for day in range(-7, 0):
        prices(FIRST + day, NEW_YEAR + (day - 1) * DAY + 14 * HOUR, 1, **day_prices(h14="350"))
    upload(system, plant, [meter(FIRST - 9, "4")])
    upload(
        system,
        plant,
        [meter(FIRST + day, "0", hour) for day in range(-7, 0) for hour in (*CHEAP, 14)],
    )
    with monkeypatch.context() as prior:
        prior.setattr(price_stop_runtime, "RULE_VERSION", "price-stops-2")
        enter_past_price_stops(new_year_morning)

    facts = PlantMethodFacts.objects.create(
        plant=plant,
        revision=1,
        altitude_m=0,
        latitude=system.region.latitude,
        longitude=system.region.longitude,
        history_from=MONDAY.date(),
        recorded_at=MONDAY,
        actor=system.admin,
        reason="Pre-2027 history",
    )
    capacity = capacity_of(plant)
    assert plant.current_configuration is not None
    basis = plant.current_configuration.measurement_basis
    dec28, dec29 = date(2026, 12, 28), date(2026, 12, 29)
    slot28 = day_ahead_slot(dec28)
    prepared28 = prepare(
        past_weather_site(plant, facts, capacity, slot28.slot_at, Mode.PAID, basis),
        new_year_morning,
        {},
        meter_known_by=new_year_morning,
        target_days=(dec28,),
    )
    held_issue(
        facts,
        day=dec28,
        slot=slot28.slot_at,
        origin=MethodIssueOrigin.RETROSPECTIVE,
        inputs=prepared28.manifest,
        issued_at=new_year_morning,
        version=PRESENT_VERSION,
    )
    slot29 = day_ahead_slot(dec29)
    prepared29 = prepare(
        past_weather_site(plant, facts, capacity, slot29.slot_at, Mode.PAID, basis),
        new_year_morning,
        {},
        target_days=(dec29,),
    )
    held_issue(
        facts,
        day=dec29,
        slot=slot29.slot_at,
        origin=MethodIssueOrigin.LIVE,
        inputs=prepared29.manifest,
        issued_at=slot29.slot_at + MINUTE,
        cutoff_at=NEW_YEAR - 2 * DAY + 7 * HOUR,
        version=PRESENT_VERSION,
    )
    assert classify_slots(plant, facts, capacity, (slot28,), new_year_morning)[0].state == (
        SlotState.CURRENT
    )
    incidents_before = list(PlantIncident.objects.order_by("pk").values())
    revisions_before = list(IncidentRevision.objects.order_by("pk").values())
    issues_before = list(MethodIssue.objects.order_by("pk").values())
    assert incidents_before
    assert revisions_before
    assert issues_before

    # Re-running past stops under the new rule rewrites nothing and stales no pre-2027 forecast.
    recheck = new_year_morning + HOUR
    clock(recheck)
    price_stop_past._settled.clear()
    enter_past_price_stops(recheck)
    assert plant.pk in price_stop_past._settled
    assert list(PlantIncident.objects.order_by("pk").values()) == incidents_before
    assert list(IncidentRevision.objects.order_by("pk").values()) == revisions_before
    assert list(MethodIssue.objects.order_by("pk").values()) == issues_before
    assert classify_slots(plant, facts, capacity, (slot28,), recheck)[0].state == SlotState.CURRENT
    assert not assess_plant_calls(plant, recheck).due

    # Advancing into 2027 learns 350 TL from Jan 1 while keeping every pre-2027 row untouched.
    jan4 = NEW_YEAR + 3 * DAY + 4 * HOUR
    clock(jan4)
    for day in (0, 1, 2):
        prices(FIRST + day, NEW_YEAR + (day - 1) * DAY + 14 * HOUR, 1, **day_prices(h14="350"))
    upload(system, plant, [meter(FIRST, "0", hour) for hour in (*CHEAP, 14)])
    price_stop_past._settled.clear()
    enter_past_price_stops(jan4)
    assert (
        list(PlantIncident.objects.filter(starts_at__lt=NEW_YEAR).order_by("pk").values())
        == incidents_before
    )
    assert (
        list(
            IncidentRevision.objects.filter(incident__starts_at__lt=NEW_YEAR)
            .order_by("pk")
            .values()
        )
        == revisions_before
    )
    assert list(MethodIssue.objects.order_by("pk").values()) == issues_before
    assert classify_slots(plant, facts, capacity, (slot28,), jan4)[0].state == SlotState.CURRENT
    assert stops(plant, 2) == [(10, 15)]
    jan3_rev = IncidentRevision.objects.filter(
        incident__plant=plant, incident__starts_at__gte=NEW_YEAR + 2 * DAY
    ).get()
    assert (
        jan3_rev.snapshot[PRICE_CALL]["rule"],
        Decimal(jan3_rev.snapshot[PRICE_CALL]["limit"]),
    ) == ("price-stops-3", Decimal(350))
