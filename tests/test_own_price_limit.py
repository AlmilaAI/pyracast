from collections.abc import Callable
from dataclasses import replace
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from io import BytesIO
from typing import Any

import pytest
from django.core import mail
from django.db import IntegrityError
from django.utils import timezone
from openpyxl import load_workbook
from openpyxl.worksheet.worksheet import Worksheet

from pyracast.accounts.authorization import Member
from pyracast.background.failures import BACK_OFF, Deferrals
from pyracast.epias import TIMEZONE
from pyracast.incidents import operations
from pyracast.incidents.evidence import PRICE_CALL, select_incidents
from pyracast.incidents.models import IncidentRevision, PlantIncident, PriceStopSetting
from pyracast.incidents.operations import set_price_stops
from pyracast.metering.market_price_models import MarketPrice, PriceSeries
from pyracast.method_forecasts import price_stop_past, price_stop_runtime
from pyracast.method_forecasts.price_stop_limits import days_with_limit
from pyracast.method_forecasts.price_stop_past import enter_past_price_stops
from pyracast.method_forecasts.price_stop_runtime import enter_price_stops, price_awaited
from pyracast.notifications.jobs import process_notification
from pyracast.notifications.scheduler import enqueue_due
from pyracast.plants.capacity import Values
from pyracast.plants.models import MethodIssue, Plant, RegimeOrigin
from pyracast.plants.operations import create_plant
from pyracast.plants.parameters import PlantParameters
from pyracast.plants.regime import RegimeRow, plant_regime, record_regime
from tests.support.concurrency import paused_in
from tests.support.domain import System, make_system
from tests.support.method_email import TOMORROW
from tests.support.method_email import local_mail as local_mail
from tests.support.notifications import SLOT, attached_sheet
from tests.support.price_stops import DAY, HOUR, MONDAY, grid_fee, meter, prices, site
from tests.support.price_stops import market_fixture as market_fixture
from tests.support.priced_day import MIDNIGHT, at, publish_forecast
from tests.support.production_history import upload
from tests.support.updated_forecast_mail import Morning
from tests.support.updated_forecast_mail import morning as morning
from tests.support.workspace_screens import client_for

pytestmark = pytest.mark.django_db(transaction=True, databases=["default", "auth_cache"])

NEW_YEAR = datetime(2027, 1, 1, tzinfo=TIMEZONE)
FIRST = (NEW_YEAR - MONDAY).days
MINUTE = timedelta(minutes=1)

type Clock = Callable[[datetime], None]


@pytest.fixture
def clock(market: None, monkeypatch: pytest.MonkeyPatch, settings: Any) -> Clock:
    settings.PYRACAST_PRICE_STOP_PAST = "all"
    monkeypatch.setattr(price_stop_runtime, "_tried", {})
    monkeypatch.setattr(price_stop_past, "_settled", {})
    for module in (price_stop_runtime, price_stop_past):
        monkeypatch.setattr(module, "_failed", Deferrals(BACK_OFF))
    return lambda moment: monkeypatch.setattr(timezone, "now", lambda: moment)


def evening(day: int) -> datetime:
    """The evening before a day of 2027, when its prices are out."""
    return NEW_YEAR + (day - 1) * DAY + 19 * HOUR


def priced(day: int, base: str = "500", **hours: str) -> None:
    seen = NEW_YEAR + (day - 1) * DAY + 14 * HOUR
    prices(FIRST + day, seen, 1, **{str(h): hours.get(f"h{h}", base) for h in range(24)})


def step(clock: Clock, moment: datetime) -> None:
    clock(moment)
    enter_price_stops(moment)


def night(clock: Clock, moment: datetime) -> None:
    clock(moment)
    enter_past_price_stops(moment)


def choose(system: System, plant: Plant, limit: str | None, *, automatic: bool = True) -> None:
    set_price_stops(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        automatic=automatic,
        own_limit=None if limit is None else Decimal(limit),
    )


def pays(
    system: System,
    plant: Plant,
    scheme: str,
    first_day: date | None = None,
    *,
    ends_on: date | None = None,
) -> None:
    """Every row of the plant's pay from a day on, or of all days, has this scheme."""
    held = plant_regime(plant)
    base = RegimeRow(1, date(2026, 10, 1), "licensed", "self", scheme=scheme)
    rows = [base]
    if first_day is not None:
        assert held
        rows = [held[1][0], replace(base, entry=2, first_day=first_day, scheme_ends_on=ends_on)]
    record_regime(
        plant,
        rows,
        actor=system.member,
        revision=held[0] + 1 if held else 1,
        recorded_at=timezone.now(),
        origin=RegimeOrigin.WORKSPACE,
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


def reason(plant: Plant) -> dict[str, Any]:
    newest = IncidentRevision.objects.filter(incident__plant=plant).latest("pk")
    call: dict[str, Any] = newest.snapshot[PRICE_CALL]
    return call


def fees() -> None:
    grid_fee(date(2026, 1, 1), MONDAY - DAY, transmission="170.39")
    grid_fee(date(2027, 1, 1), MONDAY - DAY, transmission="273.62")


@pytest.mark.parametrize("scheme", ["yekdem", "other", "market", None])
def test_the_plant_stands_up_to_the_firms_price_whatever_its_pay(
    clock: Clock, scheme: str | None
) -> None:
    fees()
    system, plant = site("states", scheme)
    clock(evening(3) - HOUR)
    choose(system, plant, "100")
    priced(3, h8="0", h10="100", h11="100.01", h12="99.99", h17="50", h20="0")
    step(clock, evening(3))
    # Above its price it runs, below the grid fee too; in the first and last light it stands.
    assert called(plant, 3) == [8, 10, 12, 17]
    call = reason(plant)
    assert (call["basis"], call["limit"], call.get("until")) == ("firm limit", "100.00", None)

    written = IncidentRevision.objects.count()
    price_stop_runtime._tried.clear()
    step(clock, evening(3) + HOUR)
    assert IncidentRevision.objects.count() == written


def test_the_firms_price_counts_without_a_word_of_the_meter_or_the_register(clock: Clock) -> None:
    system, plant = site("ran")
    clock(evening(3) - 2 * HOUR)
    upload(system, plant, [meter(FIRST + day, "5", hour) for day in range(3) for hour in (11, 12)])
    priced(3, "400", h12="350")
    step(clock, evening(3) - HOUR)
    assert called(plant, 3) == []
    # All of the day lies above every limit that the system finds itself.
    choose(system, plant, "350")
    step(clock, evening(3))
    assert called(plant, 3) == [12]


def test_a_plant_without_a_record_of_its_pay_stands_too(clock: Clock) -> None:
    system = make_system(approved=True, label="silent")
    plant = create_plant(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        PlantParameters(name="Site", production_start=date(2026, 10, 1)),
        Values(8, 12, inverter_capacity_mw=10),
    )
    clock(evening(2) - HOUR)
    choose(system, plant, "100")
    priced(2, h12="90")
    step(clock, evening(2))
    assert called(plant, 2) == [12]


def test_the_smallest_price_takes_free_hours_and_its_own(clock: Clock) -> None:
    system, plant = site("least", "yekdem")
    clock(evening(2) - HOUR)
    choose(system, plant, "0.01")
    priced(2, h11="0", h12="0.01", h13="0.02")
    step(clock, evening(2))
    assert called(plant, 2) == [11, 12]


def test_the_firms_price_stays_when_fixed_pay_ends_and_begins(clock: Clock) -> None:
    fees()
    system, plant = site("changes", "yekdem")
    clock(evening(2) - HOUR)
    choose(system, plant, "100")
    for day in (2, 3, 4, 5):
        priced(day, h11="90", h12="200")
    step(clock, evening(2))
    pays(system, plant, "market")
    step(clock, evening(3))
    pays(system, plant, "yekdem")
    step(clock, evening(4))
    assert [called(plant, day) for day in (2, 3, 4)] == [[11]] * 3

    pays(system, plant, "market")
    clock(evening(5))
    choose(system, plant, None)
    step(clock, evening(5))
    assert called(plant, 5) == [11, 12]
    assert reason(plant)["basis"] == "grid fee"


@pytest.mark.parametrize("scheme", ["yekdem", "market"])
def test_taken_back_the_stops_to_come_go_at_once(clock: Clock, scheme: str) -> None:
    fees()
    system, plant = site("takes-back", scheme)
    clock(evening(2) - HOUR)
    choose(system, plant, "100")
    priced(2, h12="0")
    step(clock, evening(2))
    assert called(plant, 2) == [12]
    day = evening(3)
    clock(day)
    priced(3, h12="0")
    step(clock, day)
    choose(system, plant, None, automatic=False)
    # What was told of the day that has begun stays.
    assert (called(plant, 2), called(plant, 3)) == ([12], [])
    step(clock, day + HOUR)
    assert called(plant, 3) == []

    # Only a plant that the market pays can switch the system's own stops off.
    setting = PriceStopSetting.objects.filter(plant=plant).latest("pk")
    fixed = scheme == "yekdem"
    assert (setting.automatic, setting.own_limit) == (fixed, None)
    pays(system, plant, "market")
    step(clock, day + 2 * HOUR)
    assert called(plant, 3) == ([12] if fixed else [])


def test_the_price_of_the_next_day_is_awaited_under_fixed_pay_too(clock: Clock) -> None:
    system, plant = site("awaits", "yekdem")
    day = (NEW_YEAR + 2 * DAY).date()
    noon = NEW_YEAR + DAY + 12 * HOUR
    clock(noon)
    assert not price_awaited(plant.pk, day, noon)
    choose(system, plant, "100")
    assert price_awaited(plant.pk, day, noon)
    assert not price_awaited(plant.pk, day + DAY, noon)
    step(clock, noon + HOUR)
    assert called(plant, 2) == []
    priced(2, h12="80")
    step(clock, noon + 3 * HOUR)
    assert called(plant, 2) == [12]
    assert not price_awaited(plant.pk, day, noon + 3 * HOUR)
    choose(system, plant, None, automatic=False)
    MarketPrice.objects.all().delete()
    assert not price_awaited(plant.pk, day, noon + 3 * HOUR)


def test_past_days_take_the_price_from_the_day_after_its_entry_on(clock: Clock) -> None:
    system, plant = site("past", "yekdem")
    for day in range(1, 7):
        priced(day, h11="0", h12="200")
    clock(NEW_YEAR + 3 * DAY + 10 * HOUR)
    upload(system, plant, [meter(FIRST, "5")])
    choose(system, plant, "100")
    step(clock, evening(4))
    assert called(plant, 4) == [11]
    # No forecast was issued live: the past is told as the rule would have.
    night(clock, NEW_YEAR + 6 * DAY + 4 * HOUR)
    assert [called(plant, day) for day in range(1, 6)] == [[], [], [], [11], [11]]

    # A later price moves no day that has passed: each keeps the one that held then.
    clock(NEW_YEAR + 6 * DAY + 10 * HOUR)
    choose(system, plant, "300")
    night(clock, NEW_YEAR + 7 * DAY + 4 * HOUR)
    assert [called(plant, day) for day in range(1, 7)] == [[], [], [], [11], [11], [11]]
    stops = select_incidents(plant.pk, NEW_YEAR, NEW_YEAR + 7 * DAY, timezone.now(), learning=True)
    assert [(row.revision, row.learnt_from, row.read_by_learning) for row in stops] == [
        (1, None, False)
    ] * 3


def test_a_lower_price_adds_no_stop_to_a_day_that_is_over(clock: Clock) -> None:
    fees()
    system, plant = site("lowers")
    for day in (4, 5, 7):
        priced(day, h11="50", h12="200")
    clock(NEW_YEAR + 3 * DAY + 10 * HOUR)
    upload(system, plant, [meter(FIRST, "5")])
    choose(system, plant, "100")
    step(clock, evening(4))
    night(clock, NEW_YEAR + 6 * DAY + 4 * HOUR)
    clock(NEW_YEAR + 6 * DAY + 10 * HOUR)
    choose(system, plant, "40")
    night(clock, NEW_YEAR + 8 * DAY + 4 * HOUR)
    # The grid fee lies above all of these prices, the firm's own word goes before it.
    assert [called(plant, day) for day in (4, 5, 7)] == [[11], [11], []]


@pytest.mark.parametrize(
    ("entered", "told"), [(time(13), time(14)), (time(15), time(15)), (time(19), None)]
)
def test_a_past_stop_is_told_no_earlier_than_the_firms_price(
    clock: Clock, entered: time, told: time | None
) -> None:
    system, plant = site("late")
    priced(4, h11="300")
    clock(datetime.combine((NEW_YEAR + 3 * DAY).date(), entered, TIMEZONE))
    choose(system, plant, "350")
    clock(NEW_YEAR + 5 * DAY)
    upload(system, plant, [meter(FIRST, "5"), meter(FIRST + 4, "0", 11)])
    night(clock, NEW_YEAR + 5 * DAY + 4 * HOUR)
    stop = PlantIncident.objects.get(plant=plant, starts_at=NEW_YEAR + 4 * DAY + 11 * HOUR)
    # Entered after the plan was filed it tells nothing; that the plant stood is the firm's word.
    assert stop.planned is (told is not None)
    if told is not None:
        stated = datetime.fromisoformat(
            IncidentRevision.objects.get(incident=stop).snapshot["stated_at"]
        )
        assert stated == datetime.combine((NEW_YEAR + 3 * DAY).date(), told, TIMEZONE)


@pytest.mark.parametrize(("limit", "hours"), [("40", [12]), (None, []), ("200", [11, 12])])
def test_a_past_day_gets_no_stop_that_the_firm_took_back_before_it_began(
    clock: Clock, limit: str | None, hours: list[int]
) -> None:
    system, plant = site("evening", "yekdem")
    priced(4, h11="50", h12="30", h13="150")
    clock(NEW_YEAR + 3 * DAY + 10 * HOUR)
    upload(system, plant, [meter(FIRST, "5")])
    choose(system, plant, "100")
    clock(evening(4))
    choose(system, plant, limit)
    night(clock, NEW_YEAR + 5 * DAY + 4 * HOUR)
    assert called(plant, 4) == hours


def test_a_past_day_under_fixed_pay_gets_its_first_stop(clock: Clock) -> None:
    system, plant = site("first", "yekdem")
    priced(4, h11="50")
    clock(NEW_YEAR + 3 * DAY + 10 * HOUR)
    upload(system, plant, [meter(FIRST, "5")])
    choose(system, plant, "100")
    night(clock, NEW_YEAR + 5 * DAY + 4 * HOUR)
    assert called(plant, 4) == [11]


def test_earlier_stops_teach_nothing_while_the_firms_price_outlives_the_market_pay(
    clock: Clock,
) -> None:
    fees()
    system, plant = site("outlives")
    for day in (1, 2):
        priced(day, h11="50")
    clock(NEW_YEAR + 14 * HOUR)
    upload(system, plant, [meter(FIRST, "5")])
    step(clock, evening(1))
    step(clock, evening(2))

    def learnt_from(day: int, hour: int = 4) -> set[datetime | None]:
        night(clock, NEW_YEAR + day * DAY + hour * HOUR)
        rows = select_incidents(plant.pk, NEW_YEAR, timezone.now(), timezone.now(), learning=True)
        assert len(rows) == 2
        return {row.learnt_from for row in rows}

    clock(NEW_YEAR + 3 * DAY + 10 * HOUR)
    choose(system, plant, "100")
    pays(system, plant, "yekdem", (NEW_YEAR + 4 * DAY).date())
    assert learnt_from(5) == {None}
    clock(NEW_YEAR + 6 * DAY + 10 * HOUR)
    choose(system, plant, None, automatic=False)
    # Without a zero for the hours to come they teach again, and not once a price is back.
    assert learnt_from(6, 11) == learnt_from(8) == {NEW_YEAR + 7 * DAY}
    clock(NEW_YEAR + 8 * DAY + 10 * HOUR)
    choose(system, plant, "60")
    assert learnt_from(8, 11) == {None}


def test_stops_teach_from_the_first_day_of_a_support_that_ends_one_day(clock: Clock) -> None:
    fees()
    system, plant = site("supported")
    priced(2, h11="50")
    clock(NEW_YEAR + DAY + 10 * HOUR)
    upload(system, plant, [meter(FIRST, "5")])
    step(clock, evening(2))
    first = NEW_YEAR + 4 * DAY
    pays(system, plant, "yekdem", first.date(), ends_on=date(2036, 12, 31))
    night(clock, first + DAY + 4 * HOUR)
    (stop,) = select_incidents(plant.pk, NEW_YEAR, first, timezone.now(), learning=True)
    assert stop.learnt_from == first


def test_past_days_with_the_stops_switched_off_stay_without_them(clock: Clock) -> None:
    fees()
    system, plant = site("pauses")
    for day in (2, 3, 5):
        priced(day, h11="50")
    clock(NEW_YEAR + 1 * DAY + 10 * HOUR)
    upload(system, plant, [meter(FIRST, "5")])
    clock(NEW_YEAR + 2 * DAY + 10 * HOUR)
    choose(system, plant, None, automatic=False)
    night(clock, NEW_YEAR + 4 * DAY + 4 * HOUR)
    assert not PlantIncident.objects.exists()
    clock(NEW_YEAR + 4 * DAY + 10 * HOUR)
    choose(system, plant, None)
    night(clock, NEW_YEAR + 6 * DAY + 4 * HOUR)
    assert [called(plant, day) for day in (2, 3, 5)] == [[11], [], [11]]


def test_the_learning_leaves_out_the_stops_on_every_day_with_the_firms_price(
    clock: Clock,
) -> None:
    system, plant = site("learns", "yekdem")
    entered = NEW_YEAR + 3 * DAY
    days = [(entered + offset * DAY).date() for offset in (-1, 0, 1)]
    clock(entered + 10 * HOUR)

    def limited(as_of: datetime) -> list[bool]:
        found = days_with_limit(plant, days, as_of=as_of)
        return [day in found for day in days]

    assert limited(timezone.now()) == [False] * 3
    choose(system, plant, "100")
    # Readings end hours before a forecast is made, so their cutoff may lie before the entry.
    assert limited(entered) == limited(timezone.now()) == [False, False, True]
    pays(system, plant, "market")
    assert limited(timezone.now()) == [True] * 3
    choose(system, plant, None, automatic=False)
    pays(system, plant, "yekdem")
    assert limited(timezone.now()) == [False] * 3


def test_the_earlier_stops_are_hidden_again_once_the_firm_names_a_price(clock: Clock) -> None:
    system, plant = site("hides")
    clock(evening(2) - HOUR)
    choose(system, plant, "100")
    priced(2, h12="0")
    step(clock, evening(2))

    def read() -> bool:
        return PlantIncident.objects.get(plant=plant).read_by_learning

    later = NEW_YEAR + 3 * DAY
    clock(later)
    choose(system, plant, None, automatic=False)
    step(clock, later)
    assert read()
    choose(system, plant, "50")
    step(clock, later + HOUR)
    assert not read()


def test_a_changed_price_decides_the_next_day_again(clock: Clock) -> None:
    system, plant = site("moves", "yekdem")
    clock(evening(2) - HOUR)
    priced(2, h11="0", h12="80")
    found = []
    for minutes, limit in enumerate(["100", "50", "80"]):
        clock(evening(2) + minutes * MINUTE)
        choose(system, plant, limit)
        step(clock, evening(2) + minutes * MINUTE)
        found.append(called(plant, 2))
    assert found == [[11, 12], [11], [11, 12]]


def test_of_two_people_who_save_at_once_the_later_one_holds(
    clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    fees()
    system, plant = site("both")
    clock(evening(2) - HOUR)
    choose(system, plant, "100")
    priced(2, h12="0")
    step(clock, evening(2))
    # The first one switches the stops off and holds the plant while the second enters a price.
    paused_in(
        monkeypatch,
        operations,
        "settle_price_calls",
        lambda: choose(system, plant, None, automatic=False),
        lambda: choose(system, plant, "250"),
        require_blocking=True,
    )
    choices = PriceStopSetting.objects.order_by("pk").values_list("automatic", "own_limit")
    assert list(choices) == [(True, 100), (False, None), (True, 250)]
    step(clock, evening(2) + MINUTE)
    assert called(plant, 2) == [12]


@pytest.mark.parametrize(("automatic", "limit"), [(False, "100"), (True, "0")])
def test_no_writer_can_store_a_price_that_calls_nothing(
    clock: Clock, automatic: bool, limit: str
) -> None:
    system, plant = site("refuses")
    with pytest.raises(IntegrityError, match="pricestopsetting_own_limit_chk"):
        PriceStopSetting.objects.create(
            plant=plant,
            automatic=automatic,
            own_limit=Decimal(limit),
            changed_at=timezone.now(),
            changed_by=system.member,
        )


def zero_hours(file: Worksheet) -> list[int]:
    """The hours of its first day whose forecast is zero, of the rows with a start and an end."""
    return [
        start.hour
        for start, end, forecast, *_ in file.iter_rows(values_only=True)
        if isinstance(start, datetime) and isinstance(end, datetime) and forecast == 0
    ]


def test_page_mail_and_file_are_zero_in_the_same_hours_under_fixed_pay(
    morning: Morning, monkeypatch: pytest.MonkeyPatch
) -> None:
    m = morning
    monkeypatch.setattr(price_stop_runtime, "_tried", {})
    monkeypatch.setattr(price_stop_runtime, "_failed", Deferrals(BACK_OFF))
    plant = Plant.objects.get(pk=m.facts.plant_id)
    m.at(SLOT - HOUR)
    pays(m.system, plant, "yekdem")
    issued = publish_forecast(m, SLOT - HOUR)
    m.sent()
    m.at(at("13:00"))
    choose(m.system, plant, "100")
    cheap = {9: "0", 10: "99.99", 11: "100", 12: "100.01"}
    MarketPrice.objects.bulk_create(
        MarketPrice(
            series=PriceSeries.DAY_AHEAD,
            starts_at=MIDNIGHT + hour * HOUR,
            publication=1,
            price=Decimal(cheap.get(hour, "2000")),
            first_seen_at=at("14:00"),
        )
        for hour in range(24)
    )
    m.at(at("14:05"))
    enter_price_stops(at("14:05"))

    m.at(at("14:20"))
    assert [process_notification(pk, at("14:20")) for pk in enqueue_due(at("14:20"))].count(
        True
    ) == 1
    body = str(mail.outbox[-1].body)
    note = "The plant is expected to stand in the low-price hours; the forecast is zero then."
    assert (note in body, "400.00 MWh" in body) == (True, True)

    client = client_for(m.system.member)
    region = f"/api/tenants/{m.system.tenant.pk}/regions/{m.system.region.pk}"
    url, day = f"{region}/plants/{plant.pk}/forecast/", {"date": TOMORROW.isoformat()}
    page = client.get(url, day).json()
    (stop,) = page["day_outages"]
    assert (stop["starts_at"], stop["ends_at"], stop["low_price"]) == (
        (MIDNIGHT + 9 * HOUR).isoformat(),
        (MIDNIGHT + 12 * HOUR).isoformat(),
        True,
    )
    assert page["outage_scenario"]["result"]["energy_mwh"] == 400
    exported = load_workbook(BytesIO(client.get(f"{url}export/", day).getvalue())).worksheets[0]
    assert zero_hours(exported) == zero_hours(attached_sheet(mail.outbox[-1])) == [9, 10, 11]

    # The stop lies over the forecast; what was issued keeps its figures.
    kept = MethodIssue.objects.get()
    assert (kept.pk, kept.payloads, kept.steps) == (issued.pk, issued.payloads, issued.steps)
