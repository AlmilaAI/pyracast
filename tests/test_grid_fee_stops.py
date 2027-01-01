from collections.abc import Callable, Sequence
from dataclasses import replace
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest
from django.utils import timezone

from pyracast.accounts.authorization import Member
from pyracast.background.failures import BACK_OFF, Deferrals
from pyracast.epias import TIMEZONE
from pyracast.incidents.evidence import PRICE_CALL
from pyracast.incidents.models import IncidentRevision, PlantIncident
from pyracast.method_forecasts import price_stop_past, price_stop_runtime
from pyracast.method_forecasts.price_stop_costs import Loss, RunsAtLowPrices, runs_at_low_prices
from pyracast.method_forecasts.price_stop_limits import days_with_limit
from pyracast.method_forecasts.price_stop_past import enter_past_price_stops
from pyracast.method_forecasts.price_stop_runtime import enter_price_stops
from pyracast.method_forecasts.price_stops import price_stop_calls
from pyracast.plants.approval import ReviewDecision, decide_review
from pyracast.plants.capacity import capacity_rows
from pyracast.plants.models import MethodIssueOrigin, Plant, PlantMethodFacts, RegimeOrigin
from pyracast.plants.present_version import PRESENT_VERSION
from pyracast.plants.regime import RegimeRow, record_regime
from pyracast.regions.models import Region
from pyracast.regions.operations import approve_location_change, request_location_change
from tests.support.domain import System
from tests.support.meter_periods import Meter, attach
from tests.support.method_issues import capacity_of
from tests.support.outage_records import record_outage
from tests.support.plant_operations import replace_capacity_rows
from tests.support.price_stops import DAY, HOUR, MONDAY, grid_fee, meter, prices, site
from tests.support.price_stops import market_fixture as market_fixture
from tests.support.production_history import upload
from tests.support.retrospective import held_issue

pytestmark = [pytest.mark.django_db(transaction=True), pytest.mark.usefixtures("market")]

NEW_YEAR = datetime(2027, 1, 1, tzinfo=TIMEZONE)
FIRST = (NEW_YEAR - MONDAY).days
CHEAP = range(10, 14)
STARTING, FEE = "starting limit", "grid fee"

type Clock = Callable[[datetime], None]


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch, settings: Any) -> Clock:
    settings.PYRACAST_PRICE_STOP_PAST = "all"
    monkeypatch.setattr(price_stop_runtime, "_tried", {})
    monkeypatch.setattr(price_stop_past, "_settled", {})
    for module in (price_stop_runtime, price_stop_past):
        monkeypatch.setattr(module, "_failed", Deferrals(BACK_OFF))
    return lambda moment: monkeypatch.setattr(timezone, "now", lambda: moment)


def published(recorded_at: datetime = MONDAY) -> None:
    """The fees that were in the Official Gazette when 2027 began."""
    grid_fee(date(2026, 1, 1), recorded_at, transmission="170.39")
    grid_fee(date(2026, 4, 4), recorded_at, distribution="223.43")
    grid_fee(date(2027, 1, 1), recorded_at, transmission="273.62")


def evening(day: int) -> datetime:
    """The evening before a day of 2027, when its prices are out."""
    return NEW_YEAR + (day - 1) * DAY + 19 * HOUR


def priced(day: int, base: str = "500", **hours: str) -> None:
    seen = NEW_YEAR + (day - 1) * DAY + 14 * HOUR
    prices(FIRST + day, seen, 1, **{str(h): hours.get(f"h{h}", base) for h in range(24)})


def decided(clock: Clock, day: int, *, later: int = 0) -> None:
    moment = evening(day) + later * HOUR
    clock(moment)
    enter_price_stops(moment)


def output(
    clock: Clock, system: System, plant: Plant, day: int, mwh: str, hours: Sequence[int] = CHEAP
) -> None:
    clock(NEW_YEAR + day * DAY + 18 * HOUR)
    upload(
        system,
        plant,
        [meter(FIRST + day, "4", 8), *(meter(FIRST + day, mwh, hour) for hour in hours)],
    )


def called(plant: Plant, day: int) -> list[int]:
    """The hours of a day in which the system expects the plant to stand."""
    start = NEW_YEAR + day * DAY
    rows = PlantIncident.objects.filter(
        plant=plant,
        automatic=True,
        planned=True,
        cancelled_at__isnull=True,
        starts_at__gte=start,
        starts_at__lt=start + DAY,
    )
    return sorted(
        hour
        for row in rows
        for hour in range(
            round((row.starts_at - start) / HOUR), round(((row.ends_at or start) - start) / HOUR)
        )
    )


def reason(plant: Plant, day: int) -> tuple[str, Decimal]:
    start = NEW_YEAR + day * DAY
    newest = IncidentRevision.objects.filter(
        incident__plant=plant,
        incident__starts_at__gte=start,
        incident__starts_at__lt=start + DAY,
        incident__cancelled_at__isnull=True,
    ).latest("pk")
    call = newest.snapshot[PRICE_CALL]
    return call["basis"], Decimal(call["limit"])


def on_grid(system: System, plant: Plant, level: str) -> None:
    record_regime(
        plant,
        [RegimeRow(1, date(2026, 10, 1), "licensed", "self", scheme="market", grid_level=level)],
        actor=system.member,
        revision=2,
        recorded_at=MONDAY,
        origin=RegimeOrigin.WORKSPACE,
    )


def test_a_plant_is_called_below_the_fee_from_its_first_day_and_stays_called_when_it_runs(
    clock: Clock,
) -> None:
    published()
    system, plant = site("runs")
    for day in range(6):
        # At the fee itself a megawatt hour earns nothing and costs nothing.
        priced(day, h10="0", h11="223.42", h12="223.43", h13="100", h14="223.44", h4="0")
        decided(clock, day)
        assert called(plant, day) == [10, 11, 13]
        assert reason(plant, day) == (FEE, Decimal("223.43"))
        output(clock, system, plant, day, "5")


@pytest.mark.parametrize(
    ("level", "limit"), [("transmission", "273.62"), ("distribution", "223.43"), (None, "223.43")]
)
def test_the_fee_is_that_of_the_grid_level_and_the_lower_one_where_it_is_unknown(
    clock: Clock, level: str | None, limit: str
) -> None:
    published()
    system, plant = site("level")
    if level is not None:
        on_grid(system, plant, level)
    below, above = str(Decimal(limit) - Decimal("0.01")), str(Decimal(limit) + Decimal("0.01"))
    priced(0, h11=below, h12=limit, h13=above)
    decided(clock, 0)
    assert called(plant, 0) == [11]
    assert reason(plant, 0) == (FEE, Decimal(limit))


def test_a_level_whose_own_fee_is_unknown_counts_with_the_known_one(clock: Clock) -> None:
    grid_fee(date(2027, 1, 1), MONDAY, transmission="273.62")
    system, plant = site("distribution")
    on_grid(system, plant, "distribution")
    priced(0, h11="273.61", h12="273.62")
    decided(clock, 0)
    assert called(plant, 0) == [11]


def test_a_higher_limit_that_its_own_hours_teach_counts_until_it_runs_there(clock: Clock) -> None:
    published()
    system, plant = site("learns")
    clock(evening(-6))
    upload(system, plant, [meter(FIRST - 8, "4")])
    for day in range(7):
        # Dearer than 410.43 TL/MWh, one and a half times the fee, teaches nothing.
        priced(day, h10="0", h11="410.43", h12="410.44")
    for day in range(6):
        decided(clock, day)
        output(clock, system, plant, day, "0" if day < 4 else "5", range(10, 13))
    decided(clock, 6)
    assert [reason(plant, day)[0] for day in range(7)] == [
        *[FEE] * 3,
        *["learned limit"] * 3,
        FEE,
    ]
    assert reason(plant, 3)[1] == Decimal("410.43")
    # Above the fee running pays. Below it the plant stays called.
    assert [called(plant, day) for day in (2, 3, 6)] == [[10], [10, 11], [10]]


def test_a_fee_that_is_recorded_late_changes_no_day_that_had_begun(clock: Clock) -> None:
    _, plant = site("late")
    for day in range(4):
        priced(day, h11="100", h12="100.01", h13="200")
    for day in range(2):
        decided(clock, day)
    # The hours of 2 January had begun.
    published(NEW_YEAR + DAY + 9 * HOUR)
    for day in (2, 3):
        decided(clock, day)
    assert [called(plant, day) for day in range(4)] == [[11], [11], [11, 12, 13], [11, 12, 13]]
    assert [reason(plant, day)[0] for day in range(4)] == [STARTING, STARTING, FEE, FEE]

    before = list(IncidentRevision.objects.order_by("pk").values())
    moment = NEW_YEAR + 4 * DAY + 4 * HOUR
    clock(moment)
    enter_past_price_stops(moment)
    assert price_stop_past._settled.keys() == {plant.pk}
    assert list(IncidentRevision.objects.order_by("pk").values()) == before


def test_past_days_of_a_new_plant_are_told_with_the_fee_known_then(clock: Clock) -> None:
    grid_fee(date(2027, 1, 1), NEW_YEAR + 9 * HOUR, transmission="150")
    grid_fee(date(2027, 1, 1), NEW_YEAR + 3 * DAY + 9 * HOUR, transmission="250")
    _, plant = site("joins")
    for day in range(-3, 6):
        priced(day, h11="100", h12="149", h13="249")
    moment = NEW_YEAR + 6 * DAY + 4 * HOUR
    clock(moment)
    enter_past_price_stops(moment)
    assert [called(plant, day) for day in range(-3, 6)] == [
        *[[]] * 3,
        [11],
        *[[11, 12]] * 3,
        *[[11, 12, 13]] * 2,
    ]
    known = [(NEW_YEAR + day * DAY).date() for day in range(-3, 6)]
    assert days_with_limit(plant, known, as_of=moment) == set(known[3:])


def test_past_days_without_a_live_forecast_take_the_fee_of_their_time(clock: Clock) -> None:
    system, plant = site("known")
    for day in range(-9, 0):
        priced(day, h11="100", h12="170", h13="223", h14="300")
        output(clock, system, plant, day, "5")
    facts = PlantMethodFacts.objects.create(
        plant=plant,
        revision=1,
        altitude_m=0,
        latitude=system.region.latitude,
        longitude=system.region.longitude,
        history_from=MONDAY.date(),
        recorded_at=MONDAY,
        actor=system.admin,
        reason="History",
    )
    days = [(NEW_YEAR + day * DAY).date() for day in range(-9, 0)]
    slot = NEW_YEAR - 6 * DAY + timedelta(hours=8, minutes=40)
    held_issue(
        facts,
        day=days[4],
        slot=slot,
        origin=MethodIssueOrigin.LIVE,
        issued_at=slot,
        cutoff_at=slot + DAY,
        version=PRESENT_VERSION,
    )
    moment = NEW_YEAR + 4 * HOUR
    clock(moment)
    enter_past_price_stops(moment)
    assert PlantIncident.objects.count() == 0

    # Recorded after all of them, each counts from its own first day.
    grid_fee(days[2], moment, transmission="170.39")
    grid_fee(days[6], moment, transmission="250", distribution="223.43")
    price_stop_past._settled.clear()
    moment += HOUR
    clock(moment)
    enter_past_price_stops(moment)
    assert [called(plant, day) for day in range(-9, 0)] == [
        *[[]] * 2,
        *[[11, 12]] * 2,
        [],
        [11, 12],
        *[[11, 12, 13]] * 3,
    ]
    assert days_with_limit(plant, days, as_of=moment) == {*days[2:4], *days[5:]}
    # What is made of a day before it is over is no forecast of the past.
    assert days_with_limit(plant, days[-1:], as_of=NEW_YEAR - HOUR) == frozenset()


def test_a_correction_an_undoing_and_a_new_fee_within_the_year_count_from_the_next_day(
    clock: Clock,
) -> None:
    first = date(2027, 1, 1)
    _, plant = site("changes")
    for day in range(6):
        priced(day, h11="99", h12="120", h13="180", h14="260")

    def limits(day: int, *, later: int = 0) -> tuple[list[int], Decimal]:
        decided(clock, day, later=later)
        return called(plant, day), reason(plant, day)[1]

    slip = grid_fee(first, evening(0) - 2 * HOUR, transmission="117.36")
    assert limits(0) == ([11], Decimal("117.36"))
    corrected = grid_fee(first, evening(0) + HOUR, transmission="273.62")
    assert limits(0, later=2) == ([11, 12, 13, 14], Decimal("273.62"))
    # A draft waits until it is final.
    grid_fee(date(2027, 1, 2), evening(0) + HOUR, transmission="90", is_final=False)
    assert limits(1) == ([11, 12, 13, 14], Decimal("273.62"))
    lowered = grid_fee(date(2027, 1, 4), evening(1), transmission="150")
    assert [limits(day) for day in (2, 3)] == [
        ([11, 12, 13, 14], Decimal("273.62")),
        ([11, 12], Decimal(150)),
    ]
    newest = grid_fee(date(2027, 1, 5), evening(3), transmission="200")
    grid_fee(newest.first_day, evening(3) + HOUR, undoes=newest)
    assert limits(4) == ([11, 12], Decimal(150))
    # Without any fee the limit is that of the first day without a habit.
    for row in (lowered, corrected, slip):
        grid_fee(row.first_day, evening(4), undoes=row)
    assert limits(5) == ([11], Decimal(100))
    assert reason(plant, 5)[0] == STARTING


def test_a_fee_corrected_in_the_evening_decides_it_anew(
    clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    first = date(2027, 1, 1)
    grid_fee(first, MONDAY, transmission="120")
    _, plant = site("late")
    for day in range(2):
        priced(day, h11="200")

    def cycle(day: int, minute: int) -> list[int]:
        moment = evening(day) + timedelta(minutes=minute)
        clock(moment)
        enter_price_stops(moment)
        return called(plant, day)

    assert cycle(0, 0) == []
    grid_fee(first, evening(0) + timedelta(minutes=1), transmission="273.62")
    assert cycle(0, 2) == [11]

    def corrected_meanwhile(*args: Any, **options: Any) -> Any:
        decision = price_stop_calls(*args, **options)
        grid_fee(first, evening(1), transmission="120")
        return decision

    with monkeypatch.context() as deciding:
        deciding.setattr(price_stop_runtime, "price_stop_calls", corrected_meanwhile)
        assert cycle(1, 0) == []
    assert cycle(1, 1) == []


def test_no_plant_is_read_while_all_prices_lie_above_every_fee(
    clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    def refused(*_: object, **__: object) -> None:
        raise AssertionError("no plant is read")

    grid_fee(date(2027, 1, 1), MONDAY, transmission="100", distribution="450")
    system, plant = site("dear")
    on_grid(system, plant, "distribution")
    priced(0, "450.01")
    with monkeypatch.context() as guarded:
        guarded.setattr(price_stop_runtime, "price_stop_calls", refused)
        decided(clock, 0)
    prices(FIRST, evening(0), 2, **{"12": "449.99"})
    decided(clock, 0, later=1)
    assert called(plant, 0) == [12]


@pytest.mark.parametrize("scheme", ["yekdem", "other"])
def test_only_market_pay_is_called_below_the_fee(clock: Clock, scheme: str) -> None:
    published()
    _, plant = site("paid", scheme)
    priced(0, h11="0", h12="200")
    decided(clock, 0)
    assert called(plant, 0) == []
    assert days_with_limit(plant, [NEW_YEAR.date()], as_of=evening(0)) == frozenset()


def ran(clock: Clock, plant: Plant, day: int) -> RunsAtLowPrices:
    moment = NEW_YEAR + day * DAY + 20 * HOUR
    clock(moment)
    found = runs_at_low_prices(plant, moment)
    assert found is not None
    return found


def test_running_below_the_fee_is_counted_in_hours_energy_and_money(clock: Clock) -> None:
    published()
    system, plant = site("cost")
    priced(0, h10="0", h11="200", h12="223.43", h13="20")
    priced(1, h11="0")
    for day in range(2):
        decided(clock, day)
    assert ran(clock, plant, 0) == RunsAtLowPrices(Decimal("223.43"), None, always_ran=False)
    clock(NEW_YEAR + 18 * HOUR)
    # At 13:00 two hundredths of the rated 10 MW: the plant stood.
    upload(
        system,
        plant,
        [
            meter(FIRST, value, hour)
            for hour, value in ((10, "5"), (11, "2"), (12, "7"), (13, "0.2"), (14, "8"))
        ],
    )
    assert ran(clock, plant, 0).loss == Loss(2, 7.0, 1164)
    # The fee that was owed counts, also when it is recorded late.
    grid_fee(date(2027, 1, 1), NEW_YEAR + 19 * HOUR, distribution="250")
    assert ran(clock, plant, 0).loss == Loss(2, 7.0, 1350)
    # Of the second day the meter has not told anything yet.
    assert ran(clock, plant, 1).loss == Loss(2, 7.0, 1350)
    # The price that stands now was paid, whatever the stop was told by.
    prices(FIRST, NEW_YEAR + DAY, 2, **{"10": "150", "11": "500"})
    assert ran(clock, plant, 1).loss == Loss(1, 5.0, 500)
    assert called(plant, 0) == [10, 11, 13]
    assert ran(clock, plant, 366).loss is None


def test_the_rest_of_a_plant_with_a_loss_runs_at_a_low_price_too(clock: Clock) -> None:
    published()
    system, plant = site("rest")
    priced(0, h10="0", h11="0")
    decided(clock, 0)
    assert called(plant, 0) == [10, 11]
    clock(NEW_YEAR + 18 * HOUR)
    # A tenth of the panels is in service: 1 % of the 10 MW shows that they run.
    record_outage(system, plant, NEW_YEAR, None, "reduced_capacity", panels_mw=1.2)
    upload(system, plant, [meter(FIRST, "0.1", 10), meter(FIRST, "0", 11)])
    assert ran(clock, plant, 0).loss == Loss(1, 0.1, 22)


def test_what_the_inverters_made_doubts_the_pay_and_is_no_loss(clock: Clock) -> None:
    published()
    system, plant = site("inverters", basis="ac_generation")
    for day in range(10):
        priced(day, h10="0", h11="0")
        decided(clock, day)
        assert called(plant, day) == [10, 11]
        assert ran(clock, plant, day) == RunsAtLowPrices(Decimal("223.43"), None, always_ran=False)
        output(clock, system, plant, day, "5")
    assert ran(clock, plant, 9) == RunsAtLowPrices(Decimal("223.43"), None, always_ran=True)


def on_the_support_list(monkeypatch: pytest.MonkeyPatch, system: System, plant: Plant) -> None:
    attach(monkeypatch, plant, system.admin, evening(0), Meter(3208, code="40W000005014943Y"))


def with_battery(_: pytest.MonkeyPatch, system: System, plant: Plant) -> None:
    rows = capacity_rows(capacity_of(plant))
    stored = (replace(row, storage=replace(row.storage, present=True)) for row in rows)
    replace_capacity_rows(plant, tuple(stored))


def moved(_: pytest.MonkeyPatch, system: System, plant: Plant) -> None:
    change = request_location_change(
        Member(system.member),
        system.region.pk,
        system.tenant.pk,
        expected_revision=system.region.revision,
        latitude=41,
        longitude=36,
    )
    approve_location_change(system.admin, change.pk, expected_revision=change.base_revision)


def suspended(_: pytest.MonkeyPatch, system: System, plant: Plant) -> None:
    decide_review(system.admin, system.region.pk, ReviewDecision.SUSPEND, reason="Paused")


def without_delivery(_: pytest.MonkeyPatch, system: System, plant: Plant) -> None:
    Region.objects.filter(pk=system.region.pk).update(delivery_ends_at=NEW_YEAR)


@pytest.mark.parametrize(
    "hindrance", [on_the_support_list, with_battery, moved, suspended, without_delivery]
)
def test_a_plant_that_the_rule_would_not_call_reads_no_advice(
    clock: Clock, monkeypatch: pytest.MonkeyPatch, hindrance: Callable[..., None]
) -> None:
    published()
    system, plant = site("hindered")
    priced(0, h11="0")
    clock(evening(0))
    assert runs_at_low_prices(plant, evening(0)) is not None
    hindrance(monkeypatch, system, plant)
    plant = Plant.objects.get(pk=plant.pk)
    assert runs_at_low_prices(plant, evening(0) + HOUR) is None
    decided(clock, 0, later=1)
    assert called(plant, 0) == []


def test_running_above_the_fee_or_under_fixed_pay_is_no_loss(clock: Clock) -> None:
    published()
    system, plant = site("pays")
    clock(evening(-6))
    upload(system, plant, [meter(FIRST - 8, "4")])
    for day in range(5):
        priced(day, h10="0", h11="400")
        decided(clock, day)
        output(clock, system, plant, day, "0" if day < 3 else "5", range(10, 12))
    assert called(plant, 4) == [10, 11]
    assert ran(clock, plant, 4).loss == Loss(2, 10.0, 2234)

    def fixed_until(day: int, revision: int) -> None:
        ends = (NEW_YEAR + day * DAY).date()
        row = RegimeRow(1, date(2026, 10, 1), "licensed", "self", scheme="yekdem")
        record_regime(
            plant,
            [replace(row, scheme_ends_on=ends, grid_level="transmission")],
            actor=system.member,
            revision=revision,
            recorded_at=NEW_YEAR + 4 * DAY,
            origin=RegimeOrigin.WORKSPACE,
        )

    fixed_until(3, 2)
    assert ran(clock, plant, 4).loss == Loss(1, 5.0, 1368)
    fixed_until(4, 3)
    assert ran(clock, plant, 4).loss is None


def test_ten_days_without_one_stop_put_the_pay_in_doubt(clock: Clock) -> None:
    system, plant = site("doubt")
    for day in range(13):
        priced(day, h11="0", h12="0")
        if day != 11:
            decided(clock, day)
    output(clock, system, plant, 0, "0", (11, 12))
    for day in range(1, 11):
        output(clock, system, plant, day, "5", (11,))
    # An hour without a reading may be the one in which it stood.
    assert not ran(clock, plant, 10).always_ran
    for day in range(1, 11):
        assert not ran(clock, plant, 10).always_ran
        output(clock, system, plant, day, "5", (12,))
    found = ran(clock, plant, 10)
    # No fee is known: that the plant always runs shows all the same.
    assert (found.grid_fee, found.loss, found.always_ran) == (None, None, True)
    output(clock, system, plant, 11, "0", (11, 12))
    assert ran(clock, plant, 11).always_ran
    clock(NEW_YEAR + 12 * DAY + 18 * HOUR)
    upload(system, plant, [meter(FIRST + 12, "5", 11), meter(FIRST + 12, "0", 12)])
    assert not ran(clock, plant, 12).always_ran
