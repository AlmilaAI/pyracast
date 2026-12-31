from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import date, datetime, timedelta
from decimal import Decimal
from threading import Barrier
from typing import Any
from unittest.mock import MagicMock

import pytest
from django.db import connections
from django.utils import timezone

from pyracast.accounts.authorization import Member
from pyracast.background.failures import BACK_OFF, Deferrals, ItemsFailedError
from pyracast.incidents.evidence import PRICE_CALL, select_incidents
from pyracast.incidents.models import (
    IncidentRevision,
    PlantIncident,
    PriceStopSetting,
)
from pyracast.incidents.operations import (
    create_incidents,
    finish_incident,
    save_incident,
    set_price_stops,
)
from pyracast.method_forecasts import price_stop_runtime
from pyracast.method_forecasts.as_issued_reads import span_candidates
from pyracast.method_forecasts.price_stop_runtime import enter_price_stops, price_awaited
from pyracast.method_forecasts.price_stops import price_stop_calls
from pyracast.method_forecasts.runtime import lock_plant_for_forecast
from pyracast.plants.day_overlays import known_by_day
from pyracast.plants.measurements import select_configuration_meter
from pyracast.plants.models import Plant, PlantConfiguration, RegimeOrigin
from pyracast.plants.production import native_production_days
from pyracast.plants.regime import RegimeRow, record_regime
from pyracast.regions.models import RegionStatus
from pyracast.regions.operations import approve_location_change, request_location_change
from pyracast.regions.review import set_review_status
from pyracast.trash import trash_region
from tests.support.domain import System
from tests.support.plant_operations import set_plant_inverter
from tests.support.price_stops import DAY, HOUR, MONDAY, grid_fee, meter, prices, site
from tests.support.price_stops import market_fixture as market_fixture
from tests.support.production_history import upload

pytestmark = [pytest.mark.django_db(transaction=True), pytest.mark.usefixtures("market")]

TODAY = MONDAY + 5 * DAY
TOMORROW = TODAY + DAY
PRICED = TODAY + timedelta(hours=14, minutes=5)

type Clock = Callable[[datetime], None]
type Run = tuple[int, int]


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> Clock:
    return lambda moment: monkeypatch.setattr(timezone, "now", lambda: moment)


@pytest.fixture(autouse=True)
def fresh_process(monkeypatch: pytest.MonkeyPatch) -> Callable[[], None]:
    def restart() -> None:
        monkeypatch.setattr(price_stop_runtime, "_tried", {})
        monkeypatch.setattr(price_stop_runtime, "_failed", Deferrals(BACK_OFF))

    restart()
    return restart


def day_prices(base: str = "500", **hours: str) -> dict[str, str]:
    return {str(hour): hours.get(f"h{hour}", base) for hour in range(24)}


def habit(clock: Clock, label: str = "plant", scheme: str = "market") -> tuple[System, Plant]:
    """A plant that stood at 100 TL/MWh and below on three days and ran at 100.01."""
    system, plant = site(label, scheme)
    clock(TODAY)
    upload(
        system,
        plant,
        [meter(-4, "5")]
        + [
            meter(offset, output, hour)
            for offset in range(3)
            for hour, output in ((11, "0"), (12, "0"), (13, "4"))
        ],
    )
    return system, plant


def past_prices() -> None:
    for offset in range(3):
        prices(offset, TODAY, 1, **day_prices(h11="20", h12="100", h13="100.01"))


def step(clock: Clock, moment: datetime) -> None:
    clock(moment)
    enter_price_stops(moment)


def stops(plant: Plant, day: datetime = TOMORROW) -> list[Run]:
    """The system's stops of a day by their local hours."""
    return [
        (
            round((row.starts_at - day) / HOUR),
            round(((row.ends_at or day) - day) / HOUR),
        )
        for row in PlantIncident.objects.filter(
            plant=plant,
            automatic=True,
            cancelled_at__isnull=True,
            starts_at__gte=day,
            starts_at__lt=day + DAY,
        ).order_by("starts_at")
    ]


def plan(system: System, plant: Plant, first: int, last: int, kind: str = "maintenance") -> Any:
    (row,) = create_incidents(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        periods=[(TOMORROW + first * HOUR, TOMORROW + last * HOUR)],
        kind=kind,
        title="",
        notes="",
        effect="plant_stopped",
        stations_out=[],
        available_dc_mw=None,
    )
    return row


def cancel(system: System, plant: Plant, row: PlantIncident) -> None:
    finish_incident(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        incident_id=row.pk,
        expected_revision=row.revision,
        cancel=True,
    )


def pays(plant: Plant, system: System, scheme: str, moment: datetime, revision: int) -> None:
    base = RegimeRow(1, date(2026, 10, 1), "licensed", "self", scheme="market")
    record_regime(
        plant,
        [
            replace(
                base,
                scheme=scheme,
                scheme_ends_on=None if scheme == "market" else date(2030, 1, 1),
            )
        ],
        actor=system.member,
        revision=revision,
        recorded_at=moment,
        origin=RegimeOrigin.WORKSPACE,
    )


def test_final_prices_enter_each_run_of_hours_at_or_below_the_learned_limit(
    clock: Clock, fresh_process: Callable[[], None]
) -> None:
    _, plant = habit(clock)
    past_prices()
    step(clock, PRICED - timedelta(minutes=5))
    assert stops(plant) == []

    prices(
        6, PRICED, 1, **day_prices(h8="0", h10="0", h11="100", h12="100.01", h13="99.99", h14="100")
    )
    step(clock, PRICED)

    assert stops(plant) == [(10, 12), (13, 15)]
    rows = list(PlantIncident.objects.order_by("starts_at"))
    assert all(
        (row.kind, row.effect, row.planned, row.created_by, row.updated_by)
        == ("price", "plant_stopped", True, None, None)
        for row in rows
    )
    first = IncidentRevision.objects.get(incident=rows[0])
    assert first.actor is None
    reason = first.snapshot[PRICE_CALL]
    assert (float(reason["limit"]), reason["pay"]["scheme"]) == (100, "market")
    assert [
        (round((datetime.fromisoformat(at) - TOMORROW) / HOUR), float(price))
        for at, price in reason["prices"]
    ] == [(10, 0), (11, 100)]
    assert [
        (row.called, row.planned)
        for row in select_incidents(plant.pk, TOMORROW, TOMORROW + DAY, PRICED)
    ] == [(True, True)] * 2

    step(clock, PRICED + HOUR)
    fresh_process()
    step(clock, PRICED + 2 * HOUR)
    assert IncidentRevision.objects.count() == 2


def test_a_free_day_is_a_stop_only_while_the_sun_is_high(clock: Clock) -> None:
    _, plant = habit(clock)
    past_prices()
    prices(6, PRICED, 1, **day_prices("0"))
    step(clock, PRICED)
    # Mid-hour heights at 40 N 29 E on 20 December, over a horizon that lies 0.8 lower:
    # 1.4 at 08:30, 10.5 at 09:30, 10.9 at 16:30 and 1.9 at 17:30.
    assert stops(plant) == [(9, 17)]


def test_a_day_without_a_cheap_hour_is_not_looked_at(
    clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, plant = habit(clock)
    past_prices()
    prices(6, PRICED, 1, **day_prices("300.01"))

    def refused(*_: object, **__: object) -> None:
        raise AssertionError("no plant is read without a cheap hour")

    monkeypatch.setattr(price_stop_runtime, "price_stop_calls", refused)
    step(clock, PRICED)
    assert stops(plant) == []


def test_only_plants_paid_by_the_market_are_called(clock: Clock) -> None:
    _, market = habit(clock, "market")
    _, unknown = habit(clock, "unknown", "other")
    _, fixed = habit(clock, "fixed", "yekdem")
    system, ran = site("ran")
    upload(system, ran, [meter(offset, "5", hour) for offset in range(3) for hour in (11, 12)])
    past_prices()
    prices(6, PRICED, 1, **day_prices(h12="0"))
    step(clock, PRICED)
    assert stops(market) == [(12, 13)]
    assert list(PlantIncident.objects.values_list("plant", flat=True)) == [market.pk]
    assert stops(unknown) == stops(fixed) == stops(ran) == []


def test_a_plant_without_a_stated_inverter_power_is_judged_by_its_panels(clock: Clock) -> None:
    """Hardly any firm states its inverter power."""
    _, plant = habit(clock)
    set_plant_inverter(plant, None)
    past_prices()
    prices(6, PRICED, 1, **day_prices(h11="100", h13="100.01"))
    step(clock, PRICED)
    assert stops(plant) == [(11, 12)]


def test_late_and_corrected_prices_change_the_stops_until_midnight(clock: Clock) -> None:
    _, plant = habit(clock)
    past_prices()
    late = TODAY + timedelta(hours=15, minutes=45)
    prices(6, late, 1, **day_prices(h11="50", h12="60"))
    step(clock, late)
    assert stops(plant) == [(11, 13)]

    # The hours stay, their reason changes.
    prices(6, late + HOUR, 2, **{"11": "40"})
    step(clock, late + HOUR)
    row = PlantIncident.objects.get()
    assert (row.revision, stops(plant)) == (2, [(11, 13)])
    newest = IncidentRevision.objects.get(incident=row, revision=2)
    assert Decimal(newest.snapshot[PRICE_CALL]["prices"][0][1]) == 40

    prices(6, late + 2 * HOUR, 3, **{"12": "400", "14": "0"})
    step(clock, late + 2 * HOUR)
    assert stops(plant) == [(11, 12), (14, 15)]
    assert PlantIncident.objects.filter(cancelled_at__isnull=False).get() == row

    prices(6, late + 3 * HOUR, 4, **{"11": "400", "14": "400"})
    step(clock, late + 3 * HOUR)
    assert stops(plant) == []

    prices(6, late + 4 * HOUR, 5, **{"13": "0"})
    step(clock, late + 4 * HOUR)
    prices(6, TOMORROW, 6, **{"13": "400"})
    step(clock, TOMORROW + timedelta(minutes=1))
    assert stops(plant) == [(13, 14)]


def test_a_change_of_pay_or_readings_changes_the_stops(clock: Clock) -> None:
    system, plant = habit(clock)
    past_prices()
    prices(6, PRICED, 1, **day_prices(h12="0"))
    step(clock, PRICED)
    assert stops(plant) == [(12, 13)]

    clock(PRICED + HOUR)
    pays(plant, system, "yekdem", PRICED + HOUR, 2)
    step(clock, PRICED + HOUR)
    assert stops(plant) == []
    clock(PRICED + 2 * HOUR)
    pays(plant, system, "market", PRICED + 2 * HOUR, 3)
    step(clock, PRICED + 2 * HOUR)
    assert stops(plant) == [(12, 13)]

    # The readings of two days ago arrive late: on the last cheap day the plant ran.
    clock(PRICED + 3 * HOUR)
    upload(system, plant, [meter(2, "5", hour) for hour in (11, 12)])
    step(clock, PRICED + 3 * HOUR)
    assert stops(plant) == []


def test_the_switch_ends_the_stops_at_once_and_belongs_to_the_firm(clock: Clock) -> None:
    from django.core.exceptions import ObjectDoesNotExist

    from pyracast.errors import ForbiddenError
    from tests.support.domain import make_system

    system, plant = habit(clock)
    past_prices()
    prices(6, PRICED, 1, **day_prices(h12="0"))
    step(clock, PRICED)
    where = (system.tenant.pk, system.region.pk, plant.pk)
    stranger = make_system(approved=True, label="stranger")
    with pytest.raises(ForbiddenError):
        set_price_stops(Member(stranger.member), *where, automatic=False)
    with pytest.raises(ObjectDoesNotExist):
        set_price_stops(
            Member(stranger.member),
            stranger.tenant.pk,
            stranger.region.pk,
            plant.pk,
            automatic=False,
        )
    assert not PriceStopSetting.objects.exists()

    set_price_stops(Member(system.member), *where, automatic=False)
    assert stops(plant) == []
    step(clock, PRICED + HOUR)
    assert stops(plant) == []
    set_price_stops(Member(system.member), *where, automatic=True)
    step(clock, PRICED + 2 * HOUR)
    assert stops(plant) == [(12, 13)]


def learned(plant: Plant, day: datetime, moment: datetime) -> list[int]:
    """The metered hours of a day that the learning reads."""
    configurations = list(PlantConfiguration.objects.filter(plant=plant).order_by("pk"))
    rows, _ = select_configuration_meter(configurations, day, day + DAY, moment)
    return [round((row.starts_at - day) / HOUR) for row in rows]


def test_a_wrong_stop_stays_in_the_past_day_and_only_the_learning_cuts_it(clock: Clock) -> None:
    system, plant = habit(clock)
    past_prices()
    prices(6, PRICED, 1, **day_prices(h11="0", h12="0", h13="0"))
    step(clock, PRICED)
    after = TOMORROW + timedelta(hours=20)
    clock(after)
    upload(system, plant, [meter(6, mwh, hour) for hour, mwh in ((11, "0"), (12, "5"), (13, "0"))])
    upload(system, plant, [meter(6, "5", 14)])

    later = TOMORROW + 2 * DAY
    clock(later)
    day = TOMORROW.date()
    readings = {row.date: row for row in native_production_days(plant, day, day, later).days}
    _, known = known_by_day(plant, [day], later, readings)
    assert [
        (round((row.starts_at - TOMORROW) / HOUR), round((row.ends_at - TOMORROW) / HOUR))
        for row in known.stops
        if row.ends_at
    ] == [(11, 14)]
    assert learned(plant, TOMORROW, later) == [12, 14]


@pytest.mark.parametrize("reason", ["switch", "pay"])
def test_stops_no_longer_called_are_not_kept_from_the_learning_either(
    clock: Clock, reason: str
) -> None:
    system, plant = habit(clock)
    where = (system.tenant.pk, system.region.pk, plant.pk)
    past_prices()
    prices(6, PRICED, 1, **day_prices(h11="0", h12="0"))
    step(clock, PRICED)
    clock(TOMORROW + timedelta(hours=20))
    upload(system, plant, [meter(6, mwh, hour) for hour, mwh in ((11, "0"), (12, "0"), (13, "5"))])
    typed = TOMORROW + timedelta(hours=21)
    clock(typed)
    create_incidents(
        Member(system.member),
        *where,
        periods=[(TOMORROW + 13 * HOUR, TOMORROW + 14 * HOUR)],
        kind="price",
        title="",
        notes="",
        effect="plant_stopped",
        stations_out=[],
        available_dc_mw=None,
    )
    later = TOMORROW + 2 * DAY
    step(clock, later)
    assert learned(plant, TOMORROW, later) == []

    def change(ends: bool, moment: datetime, revision: int) -> None:
        clock(moment)
        if reason == "switch":
            set_price_stops(Member(system.member), *where, automatic=not ends)
        else:
            pays(plant, system, "other" if ends else "market", moment, revision)
        step(clock, moment)

    change(True, later + HOUR, 2)
    assert learned(plant, TOMORROW, later + HOUR) == [11, 12]
    # What was known before stays as it was, and the stop is still told as called.
    assert learned(plant, TOMORROW, later) == []
    [row] = [
        r for r in select_incidents(plant.pk, TOMORROW, TOMORROW + DAY, timezone.now()) if r.called
    ]
    assert row.read_by_learning
    change(False, later + 2 * HOUR, 3)
    assert learned(plant, TOMORROW, later + 2 * HOUR) == []

    # Under a fixed price the plant runs in cheap hours, so its earlier stops teach nothing,
    # whatever the switch was left at.
    clock(later + 3 * HOUR)
    set_price_stops(Member(system.member), *where, automatic=reason == "pay")
    pays(plant, system, "yekdem", later + 3 * HOUR, 4 if reason == "pay" else 2)
    step(clock, later + 3 * HOUR)
    assert learned(plant, TOMORROW, later + 3 * HOUR) == []


def test_a_plant_whose_earlier_stops_fail_does_not_hold_up_the_stops_of_tomorrow(
    clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    system, switched_off = habit(clock)
    past_prices()
    prices(6, PRICED, 1, **day_prices(h11="0", h12="0"))
    step(clock, PRICED)
    _, other = habit(clock, "other")
    clock(TOMORROW)
    set_price_stops(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        switched_off.pk,
        automatic=False,
    )
    clock(PRICED + HOUR)
    monkeypatch.setattr(price_stop_runtime, "hide_price_calls", MagicMock(side_effect=OSError))
    with pytest.raises(ItemsFailedError):
        enter_price_stops(PRICED + HOUR)
    assert stops(other) == [(11, 13)]


@pytest.mark.parametrize(
    ("seen", "zero_at"), [((14, 0), ["15:30", "18:00"]), ((15, 31), ["18:00"])]
)
def test_the_kgup_figure_counts_only_stops_entered_before_its_hour(
    clock: Clock, seen: tuple[int, int], zero_at: list[str]
) -> None:
    _, plant = habit(clock)
    past_prices()
    out = TODAY + timedelta(hours=seen[0], minutes=seen[1])
    prices(6, out, 1, **day_prices(h12="0"))
    step(clock, out)
    day = TOMORROW.date()
    noon = TOMORROW + 12 * HOUR
    span = span_candidates(plant.pk, day, day, TOMORROW + 2 * DAY)
    limits = {"12:30": (12, 30), "15:30": (15, 30), "18:00": (18, 0)}
    assert [
        name
        for name, (hour, minute) in limits.items()
        if span.with_called_stops(
            {noon: 5.0, noon + HOUR: 5.0},
            day,
            TODAY + timedelta(hours=hour, minutes=minute),
        )
        == {noon: 0.0, noon + HOUR: 5.0}
    ] == zero_at


def test_prices_are_awaited_where_they_may_still_zero_hours(clock: Clock) -> None:
    system, plant = habit(clock)
    past_prices()
    day = TOMORROW.date()
    # Its limit is learned, though nobody has called it yet.
    assert price_awaited(plant.pk, day, PRICED)
    prices(6, PRICED, 1, **day_prices(h12="0"))
    step(clock, PRICED)

    morning = TOMORROW + 9 * HOUR
    assert price_awaited(plant.pk, day + DAY, morning)
    assert not price_awaited(plant.pk, day, morning)
    prices(7, morning + HOUR, 1, **{str(hour): "500" for hour in range(23)})
    assert price_awaited(plant.pk, day + DAY, morning + HOUR)
    prices(7, morning + 2 * HOUR, 2, **{"23": "500"})
    assert not price_awaited(plant.pk, day + DAY, morning + 2 * HOUR)
    clock(morning + 3 * HOUR)
    where = (system.tenant.pk, system.region.pk, plant.pk)
    set_price_stops(Member(system.member), *where, automatic=False)
    assert not price_awaited(plant.pk, day + DAY, morning + HOUR)


def test_a_persons_plan_takes_its_hours_and_keeps_them(
    clock: Clock, fresh_process: Callable[[], None]
) -> None:
    system, plant = habit(clock)
    past_prices()
    prices(6, PRICED, 1, **day_prices(**{f"h{hour}": "0" for hour in range(10, 16)}))
    step(clock, PRICED)
    assert stops(plant) == [(10, 16)]

    work = plan(system, plant, 12, 14)
    assert stops(plant) == [(10, 12), (14, 16)]
    step(clock, PRICED + HOUR)
    fresh_process()
    step(clock, PRICED + HOUR)
    assert stops(plant) == [(10, 12), (14, 16)]

    # Maintenance that is called off gives its hours back.
    cancel(system, plant, work)
    step(clock, PRICED + 2 * HOUR)
    assert stops(plant) == [(10, 16)]


def test_the_hours_left_of_a_stop_that_a_person_splits_stay_foretold(clock: Clock) -> None:
    system, plant = habit(clock)
    past_prices()
    prices(6, PRICED, 1, **day_prices(**{f"h{hour}": "0" for hour in range(10, 16)}))
    step(clock, PRICED)
    clock(TOMORROW + timedelta(hours=11, minutes=30))
    plan(system, plant, 10, 11, "price")
    # What a person saw stands beside what was foretold.
    assert stops(plant) == [(10, 16)]
    clock(TOMORROW + timedelta(hours=12, minutes=30))
    work = plan(system, plant, 12, 14)
    assert stops(plant) == [(10, 12), (14, 16)]
    clock(TOMORROW + timedelta(hours=13, minutes=10))
    save_incident(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        incident_id=work.pk,
        expected_revision=work.revision,
        kind="maintenance",
        title="",
        notes="",
        starts_at=TOMORROW + 11 * HOUR,
        ends_at=TOMORROW + 14 * HOUR,
        effect="plant_stopped",
        stations_out=[],
        available_dc_mw=None,
    )
    assert stops(plant) == [(10, 11), (14, 16)]
    assert set(PlantIncident.objects.filter(automatic=True).values_list("planned")) == {(True,)}


def test_hours_a_person_removed_from_a_stop_stay_out_for_good(
    clock: Clock, fresh_process: Callable[[], None]
) -> None:
    system, plant = habit(clock)
    past_prices()
    prices(6, PRICED, 1, **day_prices(h11="0", h12="0"))
    step(clock, PRICED)
    row = PlantIncident.objects.get()
    cancel(system, plant, row)
    prices(6, PRICED + HOUR, 2, **{"13": "0"})
    fresh_process()
    step(clock, PRICED + HOUR)
    assert stops(plant) == [(13, 14)]
    row.refresh_from_db()
    assert (row.automatic, row.cancelled_at is not None) == (False, True)

    # They bind that day alone.
    prices(7, PRICED + DAY, 1, **day_prices(h11="0", h12="0"))
    step(clock, PRICED + DAY)
    assert stops(plant, TOMORROW + DAY) == [(11, 13)]


def test_a_person_who_acts_while_the_system_reads_wins(
    clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    system, plant = habit(clock)
    past_prices()
    prices(6, PRICED, 1, **day_prices(h11="0", h12="0"))
    read = price_stop_calls

    def with_a_person(*args: Any, **values: Any) -> Any:
        calls = read(*args, **values)
        if not PlantIncident.objects.exists():
            plan(system, plant, 12, 13)
        return calls

    monkeypatch.setattr(price_stop_runtime, "price_stop_calls", with_a_person)
    step(clock, PRICED)
    assert stops(plant) == []
    step(clock, PRICED + timedelta(minutes=1))
    assert stops(plant) == [(11, 12)]


@pytest.mark.parametrize("hides", [False, True])
def test_a_plant_deleted_while_the_system_works_is_left_as_it_is(
    clock: Clock, monkeypatch: pytest.MonkeyPatch, hides: bool
) -> None:
    system, plant = habit(clock)
    past_prices()
    prices(6, PRICED, 1, **day_prices(h11="0", h12="0"))
    if hides:
        step(clock, PRICED)
        pays(plant, system, "other", PRICED, 2)
    lock = lock_plant_for_forecast

    def deleted_first(*args: Any, **values: Any) -> Any:
        trash_region(Member(system.member), system.tenant.pk, system.region.pk)
        return lock(*args, **values)

    monkeypatch.setattr(price_stop_runtime, "lock_plant_for_forecast", deleted_first)
    step(clock, PRICED + HOUR)
    assert IncidentRevision.objects.count() == int(hides)


def test_a_stop_stands_while_an_approved_location_waits_for_its_configuration(
    clock: Clock,
) -> None:
    system, plant = habit(clock)
    past_prices()
    prices(6, PRICED, 1, **day_prices(h11="0", h12="0"))
    step(clock, PRICED)
    clock(PRICED + HOUR)
    change = request_location_change(
        Member(system.member),
        system.region.pk,
        system.tenant.pk,
        expected_revision=system.region.revision,
        latitude=41,
        longitude=36,
    )
    approve_location_change(system.admin, change.pk, expected_revision=change.base_revision)
    system.region.refresh_from_db()
    set_review_status(system.region, RegionStatus.APPROVED, now=PRICED + HOUR)
    prices(6, PRICED + HOUR, 2, **{"12": "500"})
    step(clock, PRICED + HOUR)
    assert stops(plant) == [(11, 13)]


def test_two_workers_enter_a_stop_once(clock: Clock, monkeypatch: pytest.MonkeyPatch) -> None:
    _, plant = habit(clock)
    past_prices()
    prices(6, PRICED, 1, **day_prices(h11="0", h14="0"))
    clock(PRICED)
    both = Barrier(2, timeout=30)
    read = price_stop_calls

    def together(*args: Any, **values: Any) -> Any:
        calls = read(*args, **values)
        both.wait()
        return calls

    monkeypatch.setattr(price_stop_runtime, "price_stop_calls", together)

    def work() -> None:
        try:
            enter_price_stops(PRICED)
        finally:
            connections.close_all()

    with ThreadPoolExecutor(2) as pool:
        for job in [pool.submit(work) for _ in range(2)]:
            job.result(timeout=60)
    assert stops(plant) == [(11, 12), (14, 15)]
    assert PlantIncident.objects.count() == IncidentRevision.objects.count() == 2


def test_no_plant_is_read_while_all_prices_lie_above_the_cap(
    clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    system, plant = site("cap")
    # MONDAY = 2026-12-14: offset 17 is 2026-12-31, offset 18 is 2027-01-01.
    dec30 = MONDAY + 16 * DAY + timedelta(hours=14, minutes=5)
    clock(dec30)
    grid_fee(date(2027, 1, 1), dec30, transmission="273.62")
    upload(system, plant, [meter(12, "5"), meter(14, "0"), meter(15, "0")])
    for offset in (14, 15):
        prices(offset, dec30, 1, **day_prices(h12="0"))

    def refused(*_: object, **__: object) -> None:
        raise AssertionError("no plant is read when all prices lie above the cap")

    # 350 TL on 2026-12-31 lies above the 300 TL cap for 2026: nothing is read.
    prices(17, dec30, 1, **day_prices("350"))
    with monkeypatch.context() as guarded:
        guarded.setattr(price_stop_runtime, "price_stop_calls", refused)
        step(clock, dec30)
    assert stops(plant, MONDAY + 17 * DAY) == []

    # Readings on Dec 31 (350, ignored) and Jan 1 (350, learned) and Jan 2 (410.43, learned).
    jan2 = MONDAY + 19 * DAY + timedelta(hours=14, minutes=5)
    clock(jan2)
    upload(system, plant, [meter(17, "0"), meter(18, "0")])
    prices(18, jan2, 1, **day_prices(h12="350"))

    # All prices at 410.44 TL on 2027-01-03 lie above the 410.43 TL cap: nothing is read.
    prices(20, jan2, 1, **day_prices("410.44"))
    with monkeypatch.context() as guarded:
        guarded.setattr(price_stop_runtime, "price_stop_calls", refused)
        step(clock, jan2)
    assert stops(plant, MONDAY + 20 * DAY) == []

    # A 2027 day whose lowest price is 350 TL (above 300, within 410.43) enters the learned stop.
    prices(20, jan2 + HOUR, 2, **{"12": "350", "13": "410.43"})
    step(clock, jan2 + HOUR)
    assert stops(plant, MONDAY + 20 * DAY) == [(12, 13)]
    rev = IncidentRevision.objects.order_by("-pk").first()
    assert rev is not None
    assert (rev.snapshot[PRICE_CALL]["rule"], Decimal(rev.snapshot[PRICE_CALL]["limit"])) == (
        "price-stops-3",
        Decimal(350),
    )

    jan3 = MONDAY + 20 * DAY + timedelta(hours=14, minutes=5)
    clock(jan3)
    upload(system, plant, [meter(19, "0")])
    prices(19, jan3, 1, **day_prices(h12="410.43"))
    prices(21, jan3, 1, **day_prices(h12="410.43", h13="410.44"))
    step(clock, jan3)
    assert stops(plant, MONDAY + 21 * DAY) == [(12, 13)]
    rev2 = IncidentRevision.objects.order_by("-pk").first()
    assert rev2 is not None
    assert Decimal(rev2.snapshot[PRICE_CALL]["limit"]) == Decimal("410.43")
