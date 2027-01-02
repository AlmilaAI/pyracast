import json
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from pathlib import Path
from threading import Event
from typing import Any
from uuid import uuid4

import httpx
import pytest
from django.db import connections, transaction
from django.utils import timezone

from pyracast.accounts.models import ServiceCursor, Tenant
from pyracast.epias import (
    AUTH_URL,
    BALANCING_URL,
    DAY_AHEAD_URL,
    TIMEZONE,
    EpiasClient,
    EpiasError,
)
from pyracast.metering import market_prices, official_schedules, period_store
from pyracast.metering.balancing_history import window
from pyracast.metering.directory_models import DirectoryRefresh
from pyracast.metering.market_admission import grant, reserve
from pyracast.metering.market_coverage import market_coverage
from pyracast.metering.market_prices import (
    PriceBatch,
    _store,
    collect_market_price,
    day_ahead_prices,
    system_directions,
    system_marginal_prices,
    watch_market_prices,
)
from pyracast.metering.market_priority import (
    DIRECTORY,
    METER,
    PLAN,
    PRICE,
    due_requirements,
    leading,
)
from pyracast.metering.models import (
    MarketAccount,
    MarketPrice,
    MarketPriceFeed,
    OfficialScheduleJob,
    OfficialScheduleSnapshot,
    PriceSeries,
    SystemDirection,
)
from pyracast.plants.models import PlantConfiguration
from tests.support.delivery_health import health_count
from tests.support.epias import PASSWORD, TICKET, USERNAME
from tests.support.immutable_rows import replace_rows
from tests.support.market_prices import (
    DIRECTIONS,
    direction_row,
    direction_rows,
    marginal_price_row,
    marginal_price_rows,
    price_row,
    price_rows,
    seed_balancing_history,
)
from tests.support.meter_acquisition import install_store
from tests.support.metering import connected, disconnect
from tests.support.official_schedule_jobs import JobProvider, manual_mapping
from tests.support.series_reads import SeriesReads
from tests.support.series_reads import series_reads_fixture as series_reads_fixture

YESTERDAY = date(2026, 11, 8)
TODAY = date(2026, 11, 9)
TOMORROW = date(2026, 11, 10)
PRODUCTION_START = date(2025, 10, 23)


def at(clock: str, day: date = TODAY) -> datetime:
    return datetime.combine(day, time.fromisoformat(clock), TIMEZONE)


class Market:
    """The transparency service, holding day-ahead prices, SMF and system directions."""

    def __init__(self, published_through: date, *, balancing_through: date | None = None) -> None:
        self.sign_in_headers: dict[str, str] = {}
        self.published_through = published_through
        self.balancing_through = balancing_through
        self.prices: dict[tuple[date, int], object] = {}
        self.marginal_prices: dict[tuple[date, int], object] = {}
        self.directions: dict[tuple[date, int], tuple[object, object]] = {}
        self.refusal: httpx.Response | None = None
        self.marginal_refusal: httpx.Response | None = None
        self.direction_refusal: httpx.Response | None = None
        self.edit: Callable[[list[dict[str, object]]], None] = lambda rows: None
        self.marginal_edit: Callable[[list[dict[str, object]]], None] = lambda rows: None
        self.direction_edit: Callable[[list[dict[str, object]]], None] = lambda rows: None
        self.asked: list[tuple[date, date]] = []
        self.marginal_asked: list[tuple[date, date]] = []
        self.direction_asked: list[tuple[date, date]] = []

    def _balancing_limit(self) -> date:
        return (
            self.balancing_through if self.balancing_through is not None else self.published_through
        )

    def answer(self, request: httpx.Request) -> httpx.Response:
        if str(request.url) == AUTH_URL:
            return httpx.Response(201, text=TICKET, headers=self.sign_in_headers)
        if request.headers.get("TGT") != TICKET:
            return httpx.Response(401)
        body = json.loads(request.content)
        first, last = (datetime.fromisoformat(body[key]) for key in ("startDate", "endDate"))
        assert (first.time(), last.time()) == (time(0), time(0))
        if first.date() > last.date():
            return httpx.Response(400)
        url = str(request.url)
        if url == f"{DAY_AHEAD_URL}/mcp":
            self.asked.append((first.date(), last.date()))
            if self.refusal is not None:
                return self.refusal
            rows = price_rows(
                body,
                published_through=self.published_through,
                price=lambda day, hour: self.prices.get((day, hour), 2500.5 + hour),
            )
            self.edit(rows)
            return httpx.Response(200, json={"items": rows, "statistic": {"priceAvg": 1}})
        if url == f"{BALANCING_URL}/system-marginal-price":
            self.marginal_asked.append((first.date(), last.date()))
            if (refusal := self.marginal_refusal or self.refusal) is not None:
                return refusal
            rows = marginal_price_rows(
                body,
                published_through=self._balancing_limit(),
                price=lambda day, hour: self.marginal_prices.get((day, hour), 2800.25 + hour),
            )
            self.marginal_edit(rows)
            return httpx.Response(
                200, json={"items": rows, "page": None, "statistics": {"smpAvg": 1}}
            )
        if url == f"{BALANCING_URL}/system-direction":
            self.direction_asked.append((first.date(), last.date()))
            if (refusal := self.direction_refusal or self.refusal) is not None:
                return refusal
            rows = direction_rows(
                body,
                published_through=self._balancing_limit(),
                direction=lambda day, hour: self.directions.get(
                    (day, hour), DIRECTIONS[("short", "balanced", "surplus")[hour % 3]]
                ),
            )
            self.direction_edit(rows)
            return httpx.Response(200, json={"items": rows, "page": None})
        return httpx.Response(404)

    def client(self) -> EpiasClient:
        return EpiasClient(
            httpx.Client(transport=httpx.MockTransport(self.answer)),
            username=USERNAME,
            password=PASSWORD,
        )

    def visit(self, moment: datetime) -> bool | None:
        """One dispatch and its run; None when the account gave no turn to prices."""
        watch_market_prices(moment)
        work = reserve(moment)
        if work is None or work[0] != PRICE:
            return None
        return collect_market_price(work[1], now=moment, client=self.client())

    def visit_all(self, moment: datetime) -> list[bool]:
        """Run every due price turn at `moment`."""
        outcomes: list[bool] = []
        while (outcome := self.visit(moment)) is not None:
            outcomes.append(outcome)
            if not outcome:
                break
        return outcomes


@pytest.fixture
def balancing_held() -> None:
    seed_balancing_history(YESTERDAY - timedelta(days=2))


@pytest.fixture
def plant_connected(monkeypatch: pytest.MonkeyPatch) -> None:
    connected(monkeypatch)
    # No meter reads wait for the account.
    monkeypatch.setattr(period_store, "store", None)


def values(day: date, known_at: datetime | None = None) -> list[Decimal]:
    return [row.price for row in day_ahead_prices(day, known_at=known_at)]


def smf_values(day: date, known_at: datetime | None = None) -> list[Decimal]:
    return [row.price for row in system_marginal_prices(day, known_at=known_at)]


def direction_values(day: date, known_at: datetime | None = None) -> list[str]:
    return [row.direction for row in system_directions(day, known_at=known_at)]


def missing_prices(moment: datetime) -> int:
    return health_count("missing_market_prices", moment, timedelta(minutes=5))


@pytest.mark.django_db(transaction=True)
@pytest.mark.usefixtures("balancing_held", "plant_connected")
def test_tomorrow_is_collected_once_the_provisional_prices_are_final() -> None:
    market = Market(published_through=TODAY)
    market.prices[TOMORROW, 12] = 0

    assert market.visit(at("14:02")) is True
    assert market.asked == [(TODAY, TOMORROW)]
    assert len(values(TODAY)) == 24
    assert day_ahead_prices(TOMORROW) == ()
    # SMF takes the next turn without affecting day-ahead retry cadence.
    assert market.visit(at("14:03")) is True
    assert market.visit(at("14:06")) is None
    market.published_through = TOMORROW
    assert market.visit(at("14:08")) is True

    rows = day_ahead_prices(TOMORROW)
    assert [row.starts_at for row in rows] == [
        datetime(2026, 11, 9, 21, tzinfo=UTC) + timedelta(hours=hour) for hour in range(24)
    ]
    assert [row.price for row in rows] == [
        Decimal(0) if hour == 12 else Decimal("2500.5") + hour for hour in range(24)
    ]
    assert {row.publication for row in rows} == {1}


@pytest.mark.django_db(transaction=True)
@pytest.mark.usefixtures("balancing_held", "plant_connected")
def test_a_late_day_waits_from_the_evening_until_the_morning_collection_has_ended() -> None:
    replace_rows(PlantConfiguration.objects, production_start=TODAY)
    market = Market(published_through=TODAY, balancing_through=YESTERDAY)
    assert market.visit_all(at("13:00")) == [True, True]
    assert market.visit(at("19:59")) is True
    market.published_through = TOMORROW

    assert market.visit(at("20:05")) is None
    assert market.visit(at("08:59", TOMORROW)) is None
    assert market.visit(at("09:15", TOMORROW)) is None
    assert market.visit(at("09:21", TOMORROW)) is True
    assert len(values(TOMORROW)) == 24


@pytest.mark.django_db(transaction=True)
@pytest.mark.usefixtures("plant_connected")
def test_a_corrected_price_keeps_what_was_seen_before() -> None:
    market = Market(published_through=TOMORROW)
    assert market.visit(at("14:02")) is True
    first = values(TOMORROW)

    market.published_through = TOMORROW + timedelta(days=1)
    market.prices[TOMORROW, 5] = 1999.99
    assert market.visit(at("14:02", TOMORROW)) is True

    corrected = values(TOMORROW)
    assert corrected[5] == Decimal("1999.99")
    assert corrected[:5] + corrected[6:] == first[:5] + first[6:]
    assert values(TOMORROW, known_at=at("14:01", TOMORROW)) == first
    assert values(TOMORROW, known_at=at("14:01")) == []
    assert MarketPrice.objects.filter(publication=2).count() == 1


def without_an_hour(rows: list[dict[str, object]]) -> None:
    rows.pop()


def without_a_price(rows: list[dict[str, object]]) -> None:
    rows[-1]["price"] = None


def with_a_doubled_hour(rows: list[dict[str, object]]) -> None:
    rows[-1] = rows[-2]


@pytest.mark.django_db(transaction=True)
@pytest.mark.usefixtures("plant_connected")
@pytest.mark.parametrize("edit", [without_an_hour, without_a_price, with_a_doubled_hour])
def test_a_day_with_a_missing_or_doubled_hour_is_refused_and_read_again(
    edit: Callable[[list[dict[str, object]]], None],
) -> None:
    market = Market(published_through=TOMORROW)
    market.edit = edit
    market.visit(at("14:02"))
    assert values(TOMORROW) == []

    market.edit = lambda rows: None
    assert market.visit(at("14:08")) is True
    assert len(values(TOMORROW)) == 24


@pytest.mark.django_db(transaction=True)
@pytest.mark.usefixtures("plant_connected")
def test_a_pause_of_the_shared_account_holds_the_prices() -> None:
    market = Market(published_through=TOMORROW)
    market.refusal = httpx.Response(429, headers={"Retry-After": "1200"})
    assert market.visit(at("14:02")) is False
    account = MarketAccount.objects.get()
    assert (account.last_call, account.last_call_status) == ("day_ahead_price", "429")

    market.refusal = None
    assert market.visit(at("14:20")) is None
    assert market.visit(at("14:23")) is True
    assert len(values(TOMORROW)) == 24


@pytest.mark.django_db(transaction=True)
@pytest.mark.usefixtures("plant_connected")
def test_a_refused_request_is_asked_again_only_after_an_hour() -> None:
    market = Market(published_through=TOMORROW)
    market.refusal = httpx.Response(400)
    assert market.visit(at("14:02")) is False
    assert market.visit(at("14:02")) is False

    market.refusal = None
    assert market.visit(at("15:01")) is None
    assert market.visit(at("15:03")) is True
    assert len(values(TOMORROW)) == 24


@pytest.mark.django_db(transaction=True)
@pytest.mark.usefixtures("plant_connected")
def test_a_refused_request_does_not_delay_the_next_final_prices() -> None:
    market = Market(published_through=TOMORROW)
    market.refusal = httpx.Response(400)
    assert market.visit(at("13:30")) is False

    market.refusal = None
    assert market.visit(at("14:02")) is True
    assert len(values(TOMORROW)) == 24


@pytest.mark.django_db(transaction=True)
@pytest.mark.usefixtures("plant_connected")
def test_a_repeated_message_sends_nothing() -> None:
    market = Market(published_through=TOMORROW)
    assert market.visit(at("14:02")) is True
    feed = MarketPriceFeed.objects.get(series=PriceSeries.DAY_AHEAD)
    assert not collect_market_price(feed.pk, now=at("14:03"), client=market.client())
    assert len(market.asked) == 1


@pytest.mark.django_db(transaction=True)
@pytest.mark.usefixtures("plant_connected")
def test_a_turn_reached_after_the_evening_close_is_given_back() -> None:
    replace_rows(PlantConfiguration.objects, production_start=TODAY)
    market = Market(published_through=TODAY, balancing_through=YESTERDAY)
    assert market.visit_all(at("13:00")) == [True, True]
    market.asked.clear()
    market.published_through = TOMORROW
    work = reserve(at("19:59"))
    assert work is not None
    assert not collect_market_price(work[1], now=at("20:01"), client=market.client())
    assert market.asked == []
    account = MarketAccount.objects.get()
    assert (account.kind, account.lease_token) == ("", None)


@pytest.mark.django_db(transaction=True)
@pytest.mark.usefixtures("plant_connected")
def test_an_answer_after_the_turn_was_lost_is_not_stored() -> None:
    market = Market(published_through=TOMORROW)

    def lose_the_turn(_rows: list[dict[str, object]]) -> None:
        grant(PRICE, 1, uuid4(), at("14:10"))

    market.edit = lose_the_turn
    assert market.visit(at("14:02")) is False
    assert not MarketPrice.objects.exists()

    market.edit = lambda rows: None
    assert market.visit(at("14:11")) is True


@pytest.mark.django_db(transaction=True)
@pytest.mark.usefixtures("plant_connected")
def test_an_unexpected_failure_is_raised_and_frees_the_account() -> None:
    market = Market(published_through=TOMORROW)

    def fail(_rows: list[dict[str, object]]) -> None:
        raise RuntimeError("unexpected")

    market.edit = fail
    with pytest.raises(RuntimeError, match="unexpected"):
        market.visit(at("14:02"))

    market.edit = lambda rows: None
    assert market.visit(at("14:08")) is True


@pytest.mark.django_db(transaction=True)
@pytest.mark.usefixtures("balancing_held", "plant_connected")
def test_history_reaches_the_first_production_day_and_then_rests() -> None:
    market = Market(published_through=TOMORROW)
    moment = at("14:02")
    while market.visit(moment):
        moment += timedelta(minutes=1)

    assert market.asked[:3] == [
        (TODAY, TOMORROW),
        (date(2026, 10, 9), date(2026, 11, 8)),
        (date(2026, 9, 8), date(2026, 10, 8)),
    ]
    assert market.asked[-1][0] == PRODUCTION_START
    days = (TOMORROW - PRODUCTION_START).days + 1
    assert MarketPrice.objects.filter(series=PriceSeries.DAY_AHEAD).count() == days * 24
    assert market.visit(at("19:00")) is None
    market.published_through += timedelta(days=1)
    assert market.visit(at("14:02", TOMORROW)) is True


@pytest.mark.django_db(transaction=True)
@pytest.mark.usefixtures("balancing_held", "plant_connected")
def test_a_failed_history_read_waits_an_hour() -> None:
    market = Market(published_through=TOMORROW)
    assert market.visit(at("14:02")) is True
    assert market.visit(at("14:02")) is True
    market.refusal = httpx.Response(500)
    assert market.visit(at("14:03")) is False

    market.refusal = None
    assert market.visit(at("15:02")) is None
    assert market.visit(at("15:04")) is True


@pytest.mark.django_db(transaction=True)
@pytest.mark.usefixtures("plant_connected")
def test_a_failed_history_read_does_not_delay_the_next_final_prices() -> None:
    market = Market(published_through=TODAY)
    assert market.visit(at("13:29")) is True
    assert market.visit(at("13:29")) is True
    market.refusal = httpx.Response(500)
    assert market.visit(at("13:30")) is False

    market.refusal = None
    market.published_through = TOMORROW
    assert market.visit(at("14:02")) is True
    assert market.asked[-1] == (TODAY, TOMORROW)


@pytest.mark.django_db(transaction=True)
@pytest.mark.usefixtures("balancing_held", "plant_connected")
def test_a_day_the_provider_leaves_out_does_not_hold_back_earlier_history() -> None:
    absent = date(2026, 10, 20)

    def without_the_absent_day(rows: list[dict[str, object]]) -> None:
        rows[:] = [row for row in rows if not str(row["date"]).startswith(str(absent))]

    market = Market(published_through=TOMORROW)
    market.edit = without_the_absent_day
    moment = at("14:02")
    while market.visit(moment):
        moment += timedelta(minutes=1)

    assert len(values(PRODUCTION_START)) == 24
    assert missing_prices(moment) == 1
    asked = len(market.asked)
    assert market.visit(moment + timedelta(minutes=30)) is None

    market.edit = lambda rows: None
    assert market.visit(moment + timedelta(minutes=60)) is True
    assert len(market.asked) == asked + 1
    assert missing_prices(moment + timedelta(minutes=61)) == 0


@pytest.mark.django_db(transaction=True)
@pytest.mark.usefixtures("balancing_held", "plant_connected")
def test_history_does_not_ask_for_days_before_the_market_opened() -> None:
    replace_rows(PlantConfiguration.objects, production_start=date(1990, 1, 1))
    market = Market(published_through=TOMORROW)
    assert market.visit(at("14:02")) is True
    assert market.visit(at("14:02")) is True
    MarketPrice.objects.create(
        series=PriceSeries.DAY_AHEAD,
        starts_at=datetime(2011, 12, 20, tzinfo=TIMEZONE),
        publication=1,
        price=0,
        first_seen_at=at("14:02"),
    )

    assert market.visit(at("14:03")) is True
    assert market.asked[-1] == (date(2011, 12, 1), date(2011, 12, 19))


@pytest.mark.django_db(transaction=True)
@pytest.mark.usefixtures("balancing_held")
def test_waiting_meter_reads_give_way_to_tomorrow_but_not_to_history(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    install_store(monkeypatch)
    connected(monkeypatch)
    moment = at("16:00")
    watch_market_prices(moment)
    day_ahead_feed = MarketPriceFeed.objects.get(series=PriceSeries.DAY_AHEAD)
    smf_feed = MarketPriceFeed.objects.get(series=PriceSeries.SYSTEM_MARGINAL)
    assert reserve(moment) == (PRICE, day_ahead_feed.pk)
    market = Market(published_through=TOMORROW)
    assert collect_market_price(
        day_ahead_feed.pk,
        now=moment,
        client=market.client(),
    )

    later = moment + timedelta(minutes=1)
    assert due_requirements(later).filter(background=True).exists()
    # Recent SMF precedes meter history, then unserved meter history takes the next turn.
    assert reserve(later) == (PRICE, smf_feed.pk)
    assert collect_market_price(smf_feed.pk, now=later, client=market.client())
    next_work = reserve(later + timedelta(minutes=1))
    assert next_work is not None
    assert next_work[0] == METER


@pytest.mark.django_db(transaction=True)
@pytest.mark.usefixtures("balancing_held")
def test_history_waits_for_customers_but_not_for_an_internal_workspace(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant, _ = connected(monkeypatch)
    monkeypatch.setattr(period_store, "store", None)
    monkeypatch.setattr(official_schedules, "get_epias_client", JobProvider)
    market = Market(published_through=TOMORROW)
    assert market.visit(at("14:02")) is True
    assert market.visit(at("14:02")) is True
    OfficialScheduleJob.objects.create(
        mapping=manual_mapping(system, plant),
        target_date=TODAY - timedelta(days=1),
        available_at=at("14:02"),
    )
    assert (reserve(at("14:03")) or ("",))[0] == PLAN

    Tenant.objects.update(is_internal=True)
    assert market.visit(at("14:20")) is True


@pytest.mark.django_db(transaction=True)
@pytest.mark.usefixtures("plant_connected")
@pytest.mark.parametrize(
    ("clock", "deadline"), [("14:02", "15:30"), ("15:29", "15:30"), ("15:30", "20:00")]
)
def test_a_late_price_no_longer_outranks_reads_about_to_expire(clock: str, deadline: str) -> None:
    watch_market_prices(at(clock))
    candidate = leading(at(clock))
    assert candidate is not None
    assert (candidate.priority, candidate.due_at) == (0, at(deadline))


@pytest.mark.django_db(transaction=True)
def test_nothing_is_collected_without_a_connected_plant(monkeypatch: pytest.MonkeyPatch) -> None:
    system, plant, _ = connected(monkeypatch)
    monkeypatch.setattr(period_store, "store", None)
    market = Market(published_through=TODAY)
    assert market.visit(at("14:02")) is True
    disconnect(plant, system.admin)

    assert market.visit(at("14:30")) is None
    assert missing_prices(at("15:00")) == 0


@pytest.mark.django_db(transaction=True)
@pytest.mark.usefixtures("balancing_held", "plant_connected")
def test_the_operator_sees_a_missing_day_from_15_00_until_it_is_collected() -> None:
    market = Market(published_through=TODAY)
    assert market.visit_all(at("14:02")) == [True, True]
    assert missing_prices(at("14:59")) == 0
    assert missing_prices(at("15:00")) == 1

    # The day after is complete, yet the gap before it stays visible.
    def without_tomorrow(rows: list[dict[str, object]]) -> None:
        rows[:] = [row for row in rows if not str(row["date"]).startswith(str(TOMORROW))]

    market.published_through = TOMORROW + timedelta(days=1)
    market.edit = without_tomorrow
    assert market.visit_all(at("14:02", TOMORROW)) == [True, True]
    assert missing_prices(at("15:00", TOMORROW)) == 1

    market.edit = lambda rows: None
    assert market.visit(at("15:03", TOMORROW)) is True
    assert missing_prices(at("15:04", TOMORROW)) == 0


@pytest.mark.django_db(transaction=True)
@pytest.mark.usefixtures("plant_connected")
def test_a_first_day_whose_prices_never_arrive_is_reported_before_plans_close() -> None:
    watch_market_prices(at("14:58"))
    assert missing_prices(at("15:00")) == 0
    assert missing_prices(at("15:04")) == len(PriceSeries)


def regular_reads(market: Market, first: str, last: str) -> None:
    """One read in the first cycle after each wait of five minutes."""
    moment = at(first)
    while moment <= at(last):
        assert market.visit_all(moment)
        moment += timedelta(minutes=5, seconds=30)


@pytest.mark.django_db(transaction=True)
@pytest.mark.usefixtures("plant_connected")
def test_prices_the_market_publishes_late_raise_no_alarm_while_reads_are_answered() -> None:
    market = Market(published_through=TODAY)
    regular_reads(market, "14:02", "14:57")
    assert missing_prices(at("15:00")) == 0
    regular_reads(market, "15:02:30", "15:41")
    # The market may publish until 15:45, so one more read decides.
    assert missing_prices(at("15:46")) == 0
    assert market.visit(at("15:46:30")) is True
    assert missing_prices(at("15:48")) == 1

    market.published_through = TOMORROW
    assert market.visit(at("15:52")) is True
    assert missing_prices(at("15:53")) == 0


@pytest.mark.django_db(transaction=True)
@pytest.mark.usefixtures("plant_connected")
def test_a_late_publication_never_hides_a_missing_day_before_it() -> None:
    market = Market(published_through=TODAY)
    regular_reads(market, "14:02", "14:57")
    MarketPrice.objects.filter(starts_at__gte=at("00:00")).delete()

    assert missing_prices(at("15:00")) == 1


@pytest.mark.django_db(transaction=True)
@pytest.mark.usefixtures("plant_connected")
@pytest.mark.parametrize(
    "refusal",
    [
        httpx.Response(400),
        httpx.Response(429, headers={"Retry-After": "120"}),
        httpx.Response(503, headers={"Retry-After": "120"}),
        httpx.Response(200, text="maintenance"),
        httpx.Response(200, json={"rows": []}),
    ],
    ids=["refused", "rate limited", "unavailable", "no JSON", "changed form"],
)
def test_missing_prices_are_reported_at_15_00_when_the_last_read_failed(
    refusal: httpx.Response,
) -> None:
    market = Market(published_through=TODAY)
    regular_reads(market, "14:02", "14:51:30")
    market.refusal = refusal
    assert market.visit(at("14:57")) is False
    assert missing_prices(at("15:00")) == 1

    market.refusal = None
    market.published_through = TOMORROW
    assert market.visit(at("15:58")) is True
    assert missing_prices(at("15:59")) == 0


@pytest.mark.django_db(transaction=True)
@pytest.mark.usefixtures("plant_connected")
def test_missing_prices_are_reported_when_answered_reads_stop() -> None:
    market = Market(published_through=TODAY)
    regular_reads(market, "14:02", "15:08")
    assert missing_prices(at("15:10")) == 0
    assert missing_prices(at("15:19")) == 1


def read(
    payload: dict[str, Any],
    first: date = TODAY,
    last: date = TODAY,
    bodies: list[dict[str, Any]] | None = None,
) -> dict[date, Any]:
    def answer(request: httpx.Request) -> httpx.Response:
        if str(request.url) == AUTH_URL:
            return httpx.Response(201, text=TICKET)
        if bodies is not None:
            bodies.append(json.loads(request.content))
        return httpx.Response(200, json=payload)

    with httpx.Client(transport=httpx.MockTransport(answer)) as http:
        client = EpiasClient(http, username=USERNAME, password=PASSWORD)
        return client.day_ahead_prices(first, last)


def test_the_request_names_whole_days() -> None:
    bodies: list[dict[str, Any]] = []
    read({"items": []}, TODAY, TOMORROW, bodies)
    assert bodies == [
        {"startDate": "2026-11-09T00:00:00+03:00", "endDate": "2026-11-10T00:00:00+03:00"}
    ]


def test_a_recorded_day_is_read_as_24_prices() -> None:
    day = date(2026, 5, 30)
    recorded = Path(__file__).parent / "fixtures" / "epias_day_ahead_prices.json"
    prices = read(json.loads(recorded.read_text()), day, day)[day]
    assert [price.starts_at for price in prices] == [
        datetime(2026, 5, 29, 21, tzinfo=UTC) + timedelta(hours=hour) for hour in range(24)
    ]
    assert [price.price for price in prices[:2]] == [Decimal(171), Decimal(165)]


@pytest.mark.parametrize(
    ("payload", "code"),
    [
        ({"items": None}, "invalid_epias_schema"),
        (
            {"items": [price_row(TODAY, 0, 1)], "page": {"number": 1, "size": 1, "total": 24}},
            "invalid_epias_pagination",
        ),
        ({"items": [price_row(TOMORROW, 0, 1)]}, "invalid_epias_interval"),
        ({"items": [{**price_row(TODAY, 0, 1), "hour": "01:00"}]}, "invalid_epias_interval"),
        ({"items": [{**price_row(TODAY, 0, 1), "date": "2026-11-09"}]}, "invalid_epias_interval"),
        ({"items": [{**price_row(TODAY, 0, 1), "date": "soon"}]}, "invalid_epias_interval"),
        ({"items": [price_row(TODAY, 0, "2500")]}, "invalid_epias_price"),
        ({"items": [price_row(TODAY, 0, 1e9)]}, "invalid_epias_price"),
        (
            {"items": [{"date": f"{TODAY}T00:00:00+03:00", "hour": "00:00"}]},
            "epias_response_changed",
        ),
    ],
)
def test_an_answer_outside_the_documented_shape_is_refused(
    payload: dict[str, Any], code: str
) -> None:
    with pytest.raises(EpiasError, match=code) as error:
        read(payload)
    assert error.value.received
    assert error.value.call == "day_ahead_price"


def read_smf(
    payload: dict[str, Any],
    first: date = YESTERDAY,
    last: date = YESTERDAY,
    bodies: list[dict[str, Any]] | None = None,
) -> dict[date, Any]:
    def answer(request: httpx.Request) -> httpx.Response:
        if str(request.url) == AUTH_URL:
            return httpx.Response(201, text=TICKET)
        assert str(request.url) == f"{BALANCING_URL}/system-marginal-price"
        if bodies is not None:
            bodies.append(json.loads(request.content))
        return httpx.Response(200, json=payload)

    with httpx.Client(transport=httpx.MockTransport(answer)) as http:
        client = EpiasClient(http, username=USERNAME, password=PASSWORD)
        return client.system_marginal_prices(first, last)


def read_direction(
    payload: dict[str, Any],
    first: date = YESTERDAY,
    last: date = YESTERDAY,
    bodies: list[dict[str, Any]] | None = None,
) -> dict[date, Any]:
    def answer(request: httpx.Request) -> httpx.Response:
        if str(request.url) == AUTH_URL:
            return httpx.Response(201, text=TICKET)
        assert str(request.url) == f"{BALANCING_URL}/system-direction"
        if bodies is not None:
            bodies.append(json.loads(request.content))
        return httpx.Response(200, json=payload)

    with httpx.Client(transport=httpx.MockTransport(answer)) as http:
        client = EpiasClient(http, username=USERNAME, password=PASSWORD)
        return client.system_directions(first, last)


def test_smf_and_direction_parsers_read_their_documented_shapes() -> None:
    smf_bodies: list[dict[str, Any]] = []
    smf_payload = {
        "items": [marginal_price_row(YESTERDAY, hour, 2400 + hour / 4) for hour in range(24)],
        "page": None,
        "statistics": {"smpAvg": 2402.875},
    }
    prices = read_smf(smf_payload, YESTERDAY, YESTERDAY, smf_bodies)[YESTERDAY]
    assert smf_bodies == [
        {"startDate": "2026-11-08T00:00:00+03:00", "endDate": "2026-11-08T00:00:00+03:00"}
    ]
    assert [row.starts_at for row in prices] == [
        datetime(2026, 11, 7, 21, tzinfo=UTC) + timedelta(hours=hour) for hour in range(24)
    ]
    assert prices[0].price == Decimal(2400)
    assert prices[1].price == Decimal("2400.25")

    dir_bodies: list[dict[str, Any]] = []
    expected_dirs = ["short", "balanced", "surplus"] * 8
    dir_payload = {
        "items": [
            direction_row(YESTERDAY, hour, *DIRECTIONS[name])
            for hour, name in enumerate(expected_dirs)
        ],
        "page": None,
    }
    directions = read_direction(dir_payload, YESTERDAY, YESTERDAY, dir_bodies)[YESTERDAY]
    assert dir_bodies == smf_bodies
    assert [row.direction for row in directions] == expected_dirs


@pytest.mark.parametrize(
    ("payload", "code"),
    [
        ({"items": None, "page": None}, "invalid_epias_schema"),
        (
            {
                "items": [marginal_price_row(YESTERDAY, 0, 1)],
                "page": {"number": 1, "size": 1, "total": 24},
            },
            "invalid_epias_pagination",
        ),
        (
            {
                "items": [marginal_price_row(YESTERDAY, 0, 1)],
                "page": {"number": 1, "size": 1, "total": True},
            },
            "invalid_epias_pagination",
        ),
        (
            {"items": [{**marginal_price_row(YESTERDAY, 0, 1), "hour": "00:00"}], "page": None},
            "invalid_epias_interval",
        ),
        (
            {
                "items": [
                    {
                        **marginal_price_row(YESTERDAY, 0, 1),
                        "hour": f"{YESTERDAY}T01:00:00+03:00",
                    }
                ],
                "page": None,
            },
            "invalid_epias_interval",
        ),
        ({"items": [marginal_price_row(TODAY, 0, 1)], "page": None}, "invalid_epias_interval"),
        (
            {"items": [marginal_price_row(YESTERDAY, 0, "2500")], "page": None},
            "invalid_epias_price",
        ),
        ({"items": [marginal_price_row(YESTERDAY, 0, 1e9)], "page": None}, "invalid_epias_price"),
        (
            {
                "items": [
                    {"date": f"{YESTERDAY}T00:00:00+03:00", "hour": f"{YESTERDAY}T00:00:00+03:00"}
                ],
                "page": None,
            },
            "epias_response_changed",
        ),
    ],
)
def test_an_smf_answer_outside_the_documented_shape_is_refused(
    payload: dict[str, Any], code: str
) -> None:
    with pytest.raises(EpiasError, match=code) as error:
        read_smf(payload)
    assert error.value.received
    assert error.value.call == "system_marginal"


@pytest.mark.parametrize(
    ("payload", "code"),
    [
        ({"items": None, "page": None}, "invalid_epias_schema"),
        (
            {
                "items": [direction_row(YESTERDAY, 0, *DIRECTIONS["short"])],
                "page": {"number": 1, "size": 1, "total": 24},
            },
            "invalid_epias_pagination",
        ),
        (
            {"items": [direction_row(YESTERDAY, 0, "Bilinmiyor", 1)], "page": None},
            "invalid_epias_direction",
        ),
        (
            {"items": [direction_row(YESTERDAY, 0, "Enerji Aç\u0131ğ\u0131", 4)], "page": None},
            "invalid_epias_direction",
        ),
        (
            {"items": [direction_row(YESTERDAY, 0, "Enerji Aç\u0131ğ\u0131", 3)], "page": None},
            "invalid_epias_direction",
        ),
        (
            {"items": [direction_row(YESTERDAY, 0, "Enerji Aç\u0131ğ\u0131", True)], "page": None},
            "invalid_epias_direction",
        ),
        (
            {"items": [direction_row(YESTERDAY, 0, None, 1)], "page": None},
            "invalid_epias_direction",
        ),
        (
            {"items": [direction_row(YESTERDAY, 0, "Dengede", None)], "page": None},
            "invalid_epias_direction",
        ),
        (
            {
                "items": [{**direction_row(YESTERDAY, 0, *DIRECTIONS["short"]), "hour": "01:00"}],
                "page": None,
            },
            "invalid_epias_interval",
        ),
        (
            {
                "items": [
                    {"date": f"{YESTERDAY}T00:00:00+03:00", "hour": "00:00", "smpDirectionId": 1}
                ],
                "page": None,
            },
            "epias_response_changed",
        ),
        (
            {
                "items": [
                    {
                        "date": f"{YESTERDAY}T00:00:00+03:00",
                        "hour": "00:00",
                        "systemDirection": "Enerji Aç\u0131ğ\u0131",
                    }
                ],
                "page": None,
            },
            "epias_response_changed",
        ),
    ],
)
def test_a_direction_answer_outside_the_documented_shape_is_refused(
    payload: dict[str, Any], code: str
) -> None:
    with pytest.raises(EpiasError, match=code) as error:
        read_direction(payload)
    assert error.value.received
    assert error.value.call == "system_direction"


def _without_smf_price(rows: list[dict[str, object]]) -> None:
    rows[-1]["systemMarginalPrice"] = None


def _without_direction(rows: list[dict[str, object]]) -> None:
    rows[-1]["systemDirection"] = None
    rows[-1]["smpDirectionId"] = None


@pytest.mark.django_db(transaction=True)
@pytest.mark.usefixtures("plant_connected")
@pytest.mark.parametrize(
    ("target", "edit"),
    [
        ("marginal", without_an_hour),
        ("marginal", _without_smf_price),
        ("direction", without_an_hour),
        ("direction", _without_direction),
    ],
)
def test_a_day_missing_an_hour_in_either_smf_or_direction_is_not_stored(
    target: str, edit: Callable[[list[dict[str, object]]], None]
) -> None:
    market = Market(published_through=TODAY, balancing_through=YESTERDAY)
    if target == "marginal":
        market.marginal_edit = edit
    else:
        market.direction_edit = edit
    # Morning protection (08:30-09:20) holds both price feeds until 09:20 has passed.
    assert market.visit_all(at("09:00")) == []
    assert market.visit_all(at("09:20")) == []
    assert market.visit_all(at("09:21")) == [True, True]
    assert smf_values(YESTERDAY) == []
    assert direction_values(YESTERDAY) == []
    assert len(smf_values(YESTERDAY - timedelta(days=1))) == 24
    assert len(direction_values(YESTERDAY - timedelta(days=1))) == 24

    market.marginal_edit = lambda rows: None
    market.direction_edit = lambda rows: None
    assert market.visit(at("09:27")) is True
    assert len(smf_values(YESTERDAY)) == 24
    assert len(direction_values(YESTERDAY)) == 24


@pytest.mark.django_db(transaction=True)
@pytest.mark.usefixtures("plant_connected")
def test_a_direction_failure_stores_no_smf_and_records_the_call() -> None:
    market = Market(published_through=TODAY, balancing_through=YESTERDAY)
    market.direction_refusal = httpx.Response(503, headers={"Retry-After": "120"})
    assert market.visit_all(at("09:21")) == [True, False]
    assert not MarketPrice.objects.filter(series=PriceSeries.SYSTEM_MARGINAL).exists()
    assert not SystemDirection.objects.exists()
    account = MarketAccount.objects.get()
    assert (account.last_call, account.last_call_status) == ("system_direction", "503")


@pytest.mark.django_db(transaction=True)
@pytest.mark.usefixtures("plant_connected")
def test_a_corrected_smf_or_direction_adds_a_publication_and_keeps_the_old_one() -> None:
    market = Market(published_through=TOMORROW, balancing_through=YESTERDAY)
    assert market.visit_all(at("09:21")) == [True, True]
    first_smf = smf_values(YESTERDAY)
    first_dir = direction_values(YESTERDAY)

    market.balancing_through = TODAY
    market.marginal_prices[YESTERDAY, 4] = 3111.5
    market.directions[YESTERDAY, 7] = DIRECTIONS["surplus"]
    assert market.visit_all(at("09:21", TOMORROW)) == [True, True]

    corrected_smf = smf_values(YESTERDAY)
    corrected_dir = direction_values(YESTERDAY)
    assert corrected_smf[4] == Decimal("3111.5")
    assert corrected_smf[:4] + corrected_smf[5:] == first_smf[:4] + first_smf[5:]
    assert corrected_dir[7] == "surplus"
    assert corrected_dir[:7] + corrected_dir[8:] == first_dir[:7] + first_dir[8:]
    assert smf_values(YESTERDAY, known_at=at("09:10", TOMORROW)) == first_smf
    assert direction_values(YESTERDAY, known_at=at("09:10", TOMORROW)) == first_dir
    assert (
        MarketPrice.objects.filter(series=PriceSeries.SYSTEM_MARGINAL, publication=2).count() == 1
    )
    assert SystemDirection.objects.filter(publication=2).count() == 1


@pytest.mark.django_db(transaction=True)
@pytest.mark.usefixtures("balancing_held")
def test_day_ahead_is_claimed_before_smf_and_smf_daily_ranks_below_directory_and_above_past_plans(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant, _ = connected(monkeypatch)
    monkeypatch.setattr(period_store, "store", None)
    monkeypatch.setattr(official_schedules, "get_epias_client", JobProvider)
    moment = at("14:02")
    watch_market_prices(moment)
    day_ahead_feed = MarketPriceFeed.objects.get(series=PriceSeries.DAY_AHEAD)
    smf_feed = MarketPriceFeed.objects.get(series=PriceSeries.SYSTEM_MARGINAL)

    # Both due: day-ahead (priority 0) always wins over SMF (priority 4).
    first = leading(moment)
    assert first is not None
    assert (first.kind, first.work_id) == (PRICE, day_ahead_feed.pk)
    market = Market(published_through=TOMORROW, balancing_through=YESTERDAY)
    assert market.visit(moment) is True
    assert market.asked == [(TODAY, TOMORROW)]
    assert market.marginal_asked == []

    # Directory refresh (priority 3) outranks daily SMF (priority 4).
    refresh = DirectoryRefresh.objects.create(
        scope="realtime", requested_at=moment, available_at=moment
    )
    next_up = leading(moment)
    assert next_up is not None
    assert (next_up.kind, next_up.work_id) == (DIRECTORY, refresh.pk)
    refresh.delete()

    # Live work / morning window holds daily SMF back.
    assert reserve(moment, extra_live_due=lambda _a, _b: True) is None

    # Past plan (priority 4) waits for daily SMF (priority 4) so daily SMF does not starve.
    OfficialScheduleJob.objects.create(
        mapping=manual_mapping(system, plant),
        target_date=YESTERDAY,
        available_at=moment,
    )
    assert reserve(moment) == (PRICE, smf_feed.pk)
    # If live work becomes due before claim, daily SMF yields its reservation.
    assert not collect_market_price(
        smf_feed.pk, now=moment, client=market.client(), extra_live_due=lambda _a, _b: True
    )
    assert reserve(moment) == (PRICE, smf_feed.pk)
    assert collect_market_price(smf_feed.pk, now=moment, client=market.client())
    # Once daily SMF is stored, SMF drops to history (priority 5) behind past plans.
    assert (reserve(moment + timedelta(minutes=1)) or ("",))[0] == PLAN


def _plan_snapshot(system: Any, plant: Any, target_date: date, *, revoked: bool = False) -> None:
    mapping = plant.officialschedulemapping_set.filter(
        revoked_at__isnull=not revoked
    ).first() or manual_mapping(system, plant)
    if revoked and mapping.revoked_at is None:
        mapping.revoked_at = at("08:00")
        mapping.save(update_fields=("revoked_at",))
    OfficialScheduleSnapshot.objects.create(
        mapping=mapping,
        target_date=target_date,
        retrieved_at=at("08:00"),
        content_sha256="a" * 64,
    )


MARCH = date(2025, 3, 3)
JANUARY = (date(2025, 1, 1), date(2025, 1, 31))


def test_history_window_includes_the_repeated_istanbul_hour_in_its_budget() -> None:
    first, last = window(date(2014, 10, 1), date(2014, 10, 31))
    assert (first, last) == (date(2014, 10, 2), date(2014, 10, 31))


def _drain(market: Market, moment: datetime) -> list[bool]:
    outcomes = []
    while (answer := market.visit(moment)) is not None:
        outcomes.append(answer)
        moment += timedelta(seconds=10)
    return outcomes


def _march_market() -> Market:
    market = Market(published_through=date(2025, 3, 6))
    assert market.visit_all(at("09:21", MARCH)) == [True, True]
    assert market.visit(at("09:22", MARCH)) is True
    assert market.marginal_asked == [
        (date(2025, 3, 1), date(2025, 3, 2)),
        (date(2025, 2, 1), date(2025, 2, 28)),
    ]
    return market


@pytest.mark.django_db(transaction=True)
def test_smf_history_reaches_january_then_follows_only_earlier_active_plans(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant, _ = connected(monkeypatch)
    monkeypatch.setattr(period_store, "store", None)
    monkeypatch.setattr(official_schedules, "get_epias_client", JobProvider)
    market = _march_market()
    market.marginal_prices[JANUARY[0], 1] = 0
    assert _drain(market, at("09:23", MARCH)) == [True]
    assert market.marginal_asked[-1] == JANUARY
    assert smf_values(JANUARY[0])[1] == 0
    assert direction_values(JANUARY[0])[1] == "balanced"
    feed = MarketPriceFeed.objects.get(series=PriceSeries.SYSTEM_MARGINAL)
    assert feed.available_at == at("09:00", date(2025, 3, 4))
    assert not collect_market_price(feed.pk, now=at("11:00", MARCH), client=market.client())

    _plan_snapshot(system, plant, date(2024, 7, 1), revoked=True)
    _plan_snapshot(system, plant, date(2024, 12, 15))
    _drain(market, at("09:21", date(2025, 3, 4)))
    _plan_snapshot(system, plant, date(2024, 11, 14))
    _drain(market, at("09:21", date(2025, 3, 5)))
    assert market.marginal_asked[3:] == [
        (date(2025, 3, 2), MARCH),
        (date(2024, 12, 15), date(2024, 12, 31)),
        (MARCH, date(2025, 3, 4)),
        (date(2024, 11, 14), date(2024, 12, 14)),
    ]
    assert market.direction_asked == market.marginal_asked
    hours = (date(2025, 3, 5) - date(2024, 11, 14)).days * 24
    assert MarketPrice.objects.filter(series=PriceSeries.SYSTEM_MARGINAL).count() == hours
    assert SystemDirection.objects.count() == hours


@pytest.mark.django_db(transaction=True)
@pytest.mark.usefixtures("plant_connected")
def test_sparse_history_and_incomplete_hours_stay_named_without_retries(
    caplog: pytest.LogCaptureFixture,
) -> None:
    replace_rows(PlantConfiguration.objects, production_start=JANUARY[0])
    market = Market(published_through=MARCH)
    isolated = date(2025, 1, 9)
    client = market.client()
    _store(
        PriceSeries.SYSTEM_MARGINAL,
        PriceBatch(
            client.system_marginal_prices(isolated, isolated),
            client.system_directions(isolated, isolated),
        ),
        at("08:00", MARCH),
    )

    def omit_hours(rows: list[dict[str, object]]) -> None:
        rows[:] = [
            row
            for row in rows
            if row["date"] not in ("2025-01-01T23:00:00+03:00", "2025-01-31T00:00:00+03:00")
        ]

    market.direction_edit = omit_hours
    with caplog.at_level("INFO", logger="pyracast.metering.balancing_history"):
        _drain(market, at("09:21", MARCH))
    assert market.direction_asked[-1] == JANUARY
    assert "smf_days=31 direction_days=29" in caplog.text
    assert "omitted=2025-01-01,2025-01-31" in caplog.text
    [report] = market_coverage(JANUARY[0], JANUARY[0], today=MARCH)
    assert report.missing_days == ["2025-01-01", "2025-01-31"]
    assert report.smf_hours == report.direction_hours == report.complete_hours == 29 * 24
    assert missing_prices(at("11:00", MARCH)) == 0
    assert market.visit(at("11:00", MARCH)) is None


@pytest.mark.django_db(transaction=True)
@pytest.mark.usefixtures("plant_connected")
@pytest.mark.parametrize("recovered", [True, False])
def test_first_unpaired_window_waits_for_one_daily_confirmation(recovered: bool) -> None:
    market = _march_market()
    market.direction_edit = list.clear
    assert market.visit(at("09:23", MARCH)) is True
    assert market.visit(at("11:00", MARCH)) is None
    assert not smf_values(JANUARY[0])
    market.direction_edit = lambda rows: None
    tomorrow = at("09:21", date(2025, 3, 4))
    assert market.visit_all(tomorrow) == [True, True]
    assert market.marginal_asked[-1] == (date(2025, 3, 2), MARCH)
    retry = tomorrow + timedelta(minutes=1)
    if not recovered:

        def timeout(_rows: list[dict[str, object]]) -> None:
            raise httpx.ReadTimeout("direction timeout")

        market.direction_edit = timeout
        assert market.visit(retry) is False
        assert market.visit(retry + timedelta(minutes=30)) is None
        retry += timedelta(minutes=61)
        market.direction_edit = lambda rows: None
        market.marginal_edit = list.clear
    assert _drain(market, retry) == [True]
    assert len(direction_values(JANUARY[0])) == (24 if recovered else 0)
    market.marginal_edit = lambda rows: None
    _drain(market, at("09:21", date(2025, 3, 5)))
    attempts = 2 if recovered else 3
    assert market.direction_asked.count(JANUARY) == market.marginal_asked.count(JANUARY) == attempts
    assert missing_prices(at("11:00", date(2025, 3, 5))) == 0


@pytest.mark.django_db(transaction=True)
@pytest.mark.usefixtures("plant_connected")
@pytest.mark.parametrize("status", [400, 422, 200])
def test_history_block_keeps_daily_collection_running(
    status: int, caplog: pytest.LogCaptureFixture
) -> None:
    market = _march_market()
    market.direction_refusal = httpx.Response(status, json={"rows": []})
    assert market.visit(at("09:23", MARCH)) is False
    assert "market_history_blocked" in caplog.text
    assert "endpoint=system_direction" in caplog.text
    assert "first=2025-01-01 last=2025-01-31" in caplog.text
    market.direction_refusal = None
    assert market.visit(at("11:00", MARCH)) is None
    _drain(market, at("09:21", date(2025, 3, 4)))
    assert len(smf_values(MARCH)) == 24
    assert market.marginal_asked.count(JANUARY) == 1
    assert not smf_values(JANUARY[0])


@pytest.mark.django_db(transaction=True)
@pytest.mark.usefixtures("plant_connected")
def test_history_error_body_defers_the_same_window_without_using_confirmation() -> None:
    market = _march_market()
    market.direction_refusal = httpx.Response(200, json={"errors": ["unavailable"]})
    assert market.visit(at("09:23", MARCH)) is False
    assert market.visit(at("11:00", MARCH)) is None
    market.direction_refusal = None

    def empty_history(rows: list[dict[str, object]]) -> None:
        if len(rows) == 744:
            rows.clear()

    market.direction_edit = empty_history
    _drain(market, at("09:21", date(2025, 3, 4)))
    market.direction_edit = lambda rows: None
    _drain(market, at("09:21", date(2025, 3, 5)))
    assert market.marginal_asked.count(JANUARY) == 3
    assert len(smf_values(JANUARY[0])) == 24


@pytest.mark.django_db(transaction=True)
@pytest.mark.usefixtures("plant_connected")
def test_history_yields_on_sign_in_allowance_then_between_endpoints_and_lost_permit() -> None:
    market = _march_market()
    market.sign_in_headers = {
        "RateLimit-Limit": "60;w=60",
        "RateLimit-Remaining": "0",
        "RateLimit-Reset": "30",
    }
    assert market.visit(at("09:23", MARCH)) is False
    assert JANUARY not in market.marginal_asked
    market.sign_in_headers = {}
    day_ahead = MarketPriceFeed.objects.get(series=PriceSeries.DAY_AHEAD)

    def publish(_rows: list[dict[str, object]]) -> None:
        MarketPriceFeed.objects.filter(pk=day_ahead.pk).update(available_at=at("09:29", MARCH))
        MarketPrice.objects.filter(
            series=PriceSeries.DAY_AHEAD, starts_at__gte=at("00:00", MARCH)
        ).delete()

    market.marginal_edit = publish
    assert market.visit(at("09:29", MARCH)) is False
    assert market.marginal_asked[-1] == JANUARY
    assert JANUARY not in market.direction_asked
    market.marginal_edit = lambda rows: None
    assert market.visit(at("09:30", MARCH)) is True
    market.direction_edit = lambda rows: grant(PRICE, day_ahead.pk, uuid4(), at("09:40", MARCH))
    assert market.visit(at("09:35", MARCH)) is False
    assert not smf_values(JANUARY[0])
    market.direction_edit = lambda rows: None
    assert market.visit(at("09:41", MARCH)) is True
    assert market.direction_asked[-2:] == [JANUARY, JANUARY]
    assert len(smf_values(JANUARY[0])) == 24


@pytest.mark.django_db(transaction=True)
@pytest.mark.usefixtures("plant_connected")
def test_rolled_back_and_concurrent_replies_cannot_consume_history(
    caplog: pytest.LogCaptureFixture,
) -> None:
    market = _march_market()
    caplog.set_level("INFO", logger="pyracast.metering.balancing_history")
    with transaction.atomic():
        assert market.visit(at("09:23", MARCH))
        assert len(smf_values(JANUARY[0])) == 24
        transaction.set_rollback(True)
    assert not smf_values(JANUARY[0])
    assert not direction_values(JANUARY[0])
    assert "market_history_range" not in caplog.text

    sent, release = Event(), Event()

    def wait_for_winner(rows: list[dict[str, object]]) -> None:
        sent.set()
        assert release.wait(20)
        rows.clear()

    def delayed_read() -> bool | None:
        try:
            return market.visit(at("09:24", MARCH))
        finally:
            connections.close_all()

    market.direction_edit = wait_for_winner
    winner = Market(published_through=MARCH)
    with ThreadPoolExecutor(max_workers=1) as pool:
        delayed = pool.submit(delayed_read)
        try:
            assert sent.wait(20)
            assert winner.visit(at("09:24", MARCH)) is None
            assert winner.visit(at("11:00", MARCH)) is True
        finally:
            release.set()
        assert delayed.result(timeout=20) is False
    assert market.direction_asked[-2:] == [JANUARY, JANUARY]
    assert winner.direction_asked == [JANUARY]
    assert len(direction_values(JANUARY[0])) == 24
    assert caplog.text.count("market_history_range") == 1
    assert winner.visit(at("12:01", MARCH)) is None


@pytest.mark.django_db(transaction=True)
@pytest.mark.usefixtures("plant_connected")
def test_first_operational_gap_stays_due_after_ageing_while_history_runs_in_background() -> None:
    market = Market(published_through=date(2025, 5, 5))
    missed = date(2025, 2, 1)

    def omit_first(rows: list[dict[str, object]]) -> None:
        rows[:] = [row for row in rows if row["date"] != "2025-02-01T01:00:00+03:00"]

    market.direction_edit = omit_first
    moment = at("09:21", MARCH)
    for _ in range(3):
        assert market.visit(moment)
        moment += timedelta(seconds=10)
    turn = leading(moment)
    assert turn is not None
    assert turn.priority == 5
    assert market.visit(moment)
    assert market.direction_asked[-1] == JANUARY
    assert missing_prices(at("10:00", MARCH)) == 1
    assert market.visit(at("10:00", MARCH)) is None
    assert market.visit(at("10:22", MARCH))
    assert market.direction_asked[-1] == (missed, missed)
    may = date(2025, 5, 4)
    replace_rows(PlantConfiguration.objects, production_start=MARCH)
    _drain(market, at("09:21", may))
    assert missing_prices(at("10:00", may)) == 1
    market.direction_edit = lambda rows: None
    _drain(market, at("10:25", may))
    assert len(direction_values(missed)) == 24
    assert missing_prices(at("10:30", may)) == 0
    assert market.marginal_asked.count(JANUARY) == 1


@pytest.mark.django_db(transaction=True)
@pytest.mark.usefixtures("plant_connected")
def test_deferred_recent_repair_leaves_turns_for_other_recent_and_older_gaps() -> None:
    watch_market_prices(at("09:21", MARCH))
    today = date(2025, 5, 31)
    market = Market(published_through=today)

    def omit(rows: list[dict[str, object]]) -> None:
        rows[:] = [row for row in rows if row["date"] != "2025-05-28T01:00:00+03:00"]

    market.direction_edit = omit
    _drain(market, at("09:21", today))
    assert len(direction_values(date(2025, 4, 2))) == 24
    assert len(direction_values(date(2025, 3, 1))) == 24
    assert market.marginal_asked.count((date(2025, 4, 28), date(2025, 5, 28))) == 1
    assert missing_prices(at("10:00", today)) == 1
    market.direction_edit = lambda rows: None
    assert market.visit(at("10:25", today))
    assert missing_prices(at("10:30", today)) == 0


@pytest.mark.django_db(transaction=True)
def test_revoked_extension_preserves_hourly_repair_wakeup(monkeypatch: pytest.MonkeyPatch) -> None:
    system, plant, _ = connected(monkeypatch)
    monkeypatch.setattr(period_store, "store", None)
    monkeypatch.setattr(official_schedules, "get_epias_client", JobProvider)
    market = _march_market()
    assert market.visit(at("09:23", MARCH))
    _plan_snapshot(system, plant, date(2024, 12, 1))
    today = date(2025, 3, 10)
    market.published_through = today

    def omit(rows: list[dict[str, object]]) -> None:
        rows[:] = [row for row in rows if row["date"] != "2025-03-07T01:00:00+03:00"]

    market.direction_edit = omit
    assert market.visit_all(at("09:21", today)) == [True, True]
    assert market.visit(at("09:22", today))
    plant.officialschedulemapping_set.update(revoked_at=at("09:23", today))
    assert market.visit(at("09:24", today)) is False
    market.direction_edit = lambda rows: None
    assert market.visit(at("10:00", today)) is None
    assert market.visit(at("10:25", today))
    assert len(smf_values(date(2025, 3, 7))) == 24
    assert market.marginal_asked.count(JANUARY) == 1


@pytest.mark.django_db(transaction=True)
@pytest.mark.usefixtures("plant_connected")
def test_caught_up_balancing_delivery_fixes_the_boundary_without_a_request(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seed_balancing_history(MARCH - timedelta(days=1))
    market = Market(published_through=MARCH)
    assert market.visit(at("09:21", MARCH))
    moment = at("09:22", MARCH)
    feed = MarketPriceFeed.objects.get(series=PriceSeries.SYSTEM_MARGINAL)
    assert reserve(moment) == (PRICE, feed.pk)
    monkeypatch.setattr(timezone, "now", lambda: moment)
    monkeypatch.setattr(market_prices, "get_epias_client", market.client)

    market_prices.deliver_market_price(feed.pk)

    feed.refresh_from_db()
    assert feed.available_at == at("09:00", MARCH + timedelta(days=1))
    assert feed.answered_at is None
    assert market.marginal_asked == market.direction_asked == []
    for name in ("operational", "before"):
        cursor = ServiceCursor.objects.get(workspace_id=0, scope=f"smf:{feed.pk}:{name}")
        assert date.fromordinal(cursor.last_item_id) == JANUARY[0]


@pytest.mark.django_db(transaction=True)
@pytest.mark.usefixtures("plant_connected")
def test_preheld_live_pair_does_not_commit_a_boundary_on_a_lost_lease() -> None:
    market = Market(published_through=MARCH)
    assert market.visit(at("09:21", MARCH))
    days = date(2025, 3, 1), date(2025, 3, 2)
    client = market.client()
    _store(
        PriceSeries.SYSTEM_MARGINAL,
        PriceBatch(client.system_marginal_prices(*days), client.system_directions(*days)),
        at("09:21", MARCH),
    )
    feed = MarketPriceFeed.objects.get(series=PriceSeries.SYSTEM_MARGINAL)
    cursors = ServiceCursor.objects.filter(scope__startswith=f"smf:{feed.pk}:", workspace_id=0)
    market.direction_edit = lambda rows: grant(PRICE, feed.pk, uuid4(), at("09:30", MARCH))
    assert market.visit(at("09:22", MARCH)) is False
    assert not cursors.exists()
    market.direction_edit = lambda rows: None
    assert market.visit(at("09:31", MARCH))
    assert (
        cursors.get(scope=f"smf:{feed.pk}:operational").last_item_id == date(2025, 2, 1).toordinal()
    )


@pytest.mark.django_db(transaction=True)
@pytest.mark.usefixtures("plant_connected")
def test_missed_first_live_read_is_not_history_after_an_outage() -> None:
    watch_market_prices(at("09:21", MARCH))
    market = Market(published_through=date(2025, 5, 4))
    may = date(2025, 5, 4)
    missed = date(2025, 3, 1)

    def omit_first(rows: list[dict[str, object]]) -> None:
        rows[:] = [row for row in rows if row["date"] != "2025-03-01T01:00:00+03:00"]

    market.direction_edit = omit_first
    _drain(market, at("09:21", may))
    assert market.marginal_asked == [
        (date(2025, 5, 2), date(2025, 5, 3)),
        (date(2025, 4, 1), date(2025, 5, 1)),
        (date(2025, 1, 29), date(2025, 2, 28)),
        (date(2025, 1, 1), date(2025, 1, 28)),
        (missed, date(2025, 3, 31)),
    ]
    feed = MarketPriceFeed.objects.get(series=PriceSeries.SYSTEM_MARGINAL)
    assert feed.settled_month == missed
    assert missing_prices(at("10:00", may)) == 1
    market.direction_edit = lambda rows: None
    assert market.visit(at("10:25", may))
    assert market.direction_asked[-1] == (missed, missed)
    assert len(direction_values(missed)) == 24
    assert missing_prices(at("10:30", may)) == 0


@pytest.mark.django_db(transaction=True)
@pytest.mark.usefixtures("balancing_held", "plant_connected")
def test_smf_raises_no_false_alarm_in_the_morning_or_before_15_00() -> None:
    market = Market(published_through=TOMORROW, balancing_through=YESTERDAY - timedelta(days=1))
    assert market.visit_all(at("09:21")) == [True, True]
    assert len(smf_values(YESTERDAY - timedelta(days=1))) == 24
    assert smf_values(YESTERDAY) == []

    # Before 15:00, day before yesterday is what SMF expects: no false alarm.
    assert missing_prices(at("09:27")) == 0
    assert missing_prices(at("13:59")) == 0
    # Collect tomorrow's day-ahead prices at 14:02 so only SMF yesterday stays missing at 15:00.
    assert market.visit(at("14:02")) is True
    assert missing_prices(at("14:59")) == 0

    # At 15:00 (PRICE_ALARM), yesterday is expected and alarms until collected.
    assert missing_prices(at("15:00")) == 1
    market.balancing_through = YESTERDAY
    assert market.visit(at("15:05")) is True
    assert missing_prices(at("15:06")) == 0


@pytest.mark.django_db(transaction=True)
def test_smf_re_reads_the_previous_month_once_after_the_shifted_final_notification(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant, _ = connected(monkeypatch)
    monkeypatch.setattr(period_store, "store", None)
    monkeypatch.setattr(official_schedules, "get_epias_client", JobProvider)
    _plan_snapshot(system, plant, date(2026, 10, 5))

    nov_15 = date(2026, 11, 15)
    nov_16 = date(2026, 11, 16)
    nov_17 = date(2026, 11, 17)
    dec_16 = date(2026, 12, 16)

    market = Market(published_through=nov_15, balancing_through=nov_15 - timedelta(days=1))
    moment = at("09:21", nov_15)
    while market.visit(moment):
        moment += timedelta(minutes=1)
    smf_feed = MarketPriceFeed.objects.get(series=PriceSeries.SYSTEM_MARGINAL)
    assert smf_feed.settled_month == date(2026, 9, 1)
    assert (date(2026, 10, 1), date(2026, 10, 31)) not in market.marginal_asked

    # Final notification on Monday leaves October pending until Tuesday.
    oct_12 = date(2026, 10, 12)
    market.published_through = nov_16
    market.balancing_through = nov_15
    market.marginal_prices[oct_12, 10] = 3333.25
    market.directions[oct_12, 11] = DIRECTIONS["balanced"]
    market.marginal_asked.clear()
    market.direction_asked.clear()
    moment = at("09:21", nov_16)
    while market.visit(moment):
        moment += timedelta(minutes=1)

    assert market.marginal_asked == [(date(2026, 11, 14), nov_15)]
    smf_feed.refresh_from_db()
    assert smf_feed.settled_month == date(2026, 9, 1)
    market.published_through = nov_17
    market.balancing_through = nov_16
    market.marginal_asked.clear()
    market.direction_asked.clear()
    moment = at("09:21", nov_17)
    while market.visit(moment):
        moment += timedelta(minutes=1)
    assert market.marginal_asked == [
        (nov_15, nov_16),
        (date(2026, 10, 1), date(2026, 10, 31)),
    ]
    assert market.direction_asked == market.marginal_asked
    smf_feed.refresh_from_db()
    assert smf_feed.settled_month == date(2026, 10, 1)
    assert smf_values(oct_12)[10] == Decimal("3333.25")
    assert direction_values(oct_12)[11] == "balanced"
    assert (
        MarketPrice.objects.filter(series=PriceSeries.SYSTEM_MARGINAL, publication=2).count() == 1
    )
    assert SystemDirection.objects.filter(publication=2).count() == 1

    nov_18 = date(2026, 11, 18)
    market.published_through = nov_18
    market.balancing_through = nov_17
    market.marginal_asked.clear()
    moment = at("09:21", nov_18)
    while market.visit(moment):
        moment += timedelta(minutes=1)
    assert market.marginal_asked == [(nov_16, nov_17)]

    # On December 16th, November is re-read once and replaces settled_month.
    market.published_through = dec_16
    market.balancing_through = dec_16 - timedelta(days=1)
    market.marginal_asked.clear()
    moment = at("09:21", dec_16)
    while market.visit(moment):
        moment += timedelta(minutes=1)
    assert (date(2026, 11, 1), date(2026, 11, 30)) in market.marginal_asked
    smf_feed.refresh_from_db()
    assert smf_feed.settled_month == date(2026, 11, 1)


@pytest.mark.django_db(transaction=True)
def test_an_incomplete_settlement_re_read_does_not_mark_the_month_done(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant, _ = connected(monkeypatch)
    monkeypatch.setattr(period_store, "store", None)
    monkeypatch.setattr(official_schedules, "get_epias_client", JobProvider)
    _plan_snapshot(system, plant, date(2026, 10, 1))
    nov_16 = date(2026, 11, 16)
    nov_17 = date(2026, 11, 17)
    market = Market(published_through=nov_16, balancing_through=nov_16 - timedelta(days=1))
    moment = at("09:21", nov_16)
    while market.visit(moment):
        moment += timedelta(minutes=1)

    market.published_through = nov_17
    market.balancing_through = nov_16

    def drop_one_oct_hour(rows: list[dict[str, object]]) -> None:
        rows[:] = [row for row in rows if row["date"] != "2026-10-20T23:00:00+03:00"]

    market.direction_edit = drop_one_oct_hour
    moment = at("09:21", nov_17)
    while market.visit(moment):
        moment += timedelta(minutes=1)

    smf_feed = MarketPriceFeed.objects.get(series=PriceSeries.SYSTEM_MARGINAL)
    assert smf_feed.settled_month == date(2026, 9, 1)
    assert market.visit(moment + timedelta(minutes=30)) is None

    market.direction_edit = lambda rows: None
    assert market.visit(moment + timedelta(minutes=61)) is True
    smf_feed.refresh_from_db()
    assert smf_feed.settled_month == date(2026, 10, 1)


@pytest.mark.django_db(transaction=True)
@pytest.mark.usefixtures("plant_connected")
@pytest.mark.parametrize("error_body", [False, True], ids=["missing-hour", "error-body"])
def test_incomplete_settlement_leaves_turns_for_repairs_and_history_until_verified(
    error_body: bool,
) -> None:
    replace_rows(PlantConfiguration.objects, production_start=date(2025, 3, 1))
    market = _march_market()
    today = date(2025, 5, 19)
    market.published_through = today
    february = date(2025, 2, 1), date(2025, 2, 28)
    corrected = date(2025, 2, 20)
    market.marginal_prices[corrected, 4] = 3111.5

    def omit(rows: list[dict[str, object]]) -> None:
        rows[:] = [row for row in rows if row["date"] != "2025-02-20T23:00:00+03:00"]

    def fail_review(_rows: list[dict[str, object]]) -> None:
        market.direction_refusal = (
            httpx.Response(200, json={"errors": ["unavailable"]})
            if market.marginal_asked[-1] == february
            else None
        )

    if error_body:
        market.marginal_edit = fail_review
    else:
        market.direction_edit = omit
    market.marginal_asked.clear()
    market.direction_asked.clear()
    _drain(market, at("09:21", today))
    assert market.marginal_asked[:2] == [(date(2025, 5, 17), date(2025, 5, 18)), february]
    assert market.marginal_asked.count(february) == 1
    assert market.marginal_asked.count(JANUARY) == 1
    for day in (JANUARY[0], date(2025, 3, 31), date(2025, 4, 30)):
        assert len(direction_values(day)) == 24
    assert market.visit(at("10:00", today)) is None
    assert missing_prices(at("10:00", today)) == 1
    assert market.visit(at("10:25", today)) is (not error_body)
    assert market.marginal_asked[-1] == february
    assert market.direction_asked == market.marginal_asked
    feed = MarketPriceFeed.objects.get(series=PriceSeries.SYSTEM_MARGINAL)
    assert feed.settled_month == JANUARY[0]
    assert (feed.answered_at is None) == error_body
    assert smf_values(corrected)[4] == Decimal("2804.25")
    assert missing_prices(at("11:00", today)) == 1

    market.direction_refusal = None
    market.marginal_edit = lambda rows: None
    market.direction_edit = lambda rows: None
    assert market.visit(at("11:30", today))
    feed.refresh_from_db()
    assert feed.settled_month == february[0]
    assert smf_values(corrected)[4] == Decimal("3111.5")
    _drain(market, at("11:31", today))
    assert missing_prices(at("11:40", today)) == 0
    assert market.marginal_asked.count(JANUARY) == 1


@pytest.mark.django_db(transaction=True)
@pytest.mark.usefixtures("plant_connected")
def test_settlement_failure_respects_account_cooldown_before_repairs_resume() -> None:
    market = _march_market()
    today = date(2025, 3, 20)
    market.published_through = today
    assert market.visit_all(at("09:21", today)) == [True, True]
    market.marginal_refusal = httpx.Response(429, headers={"Retry-After": "1200"})
    assert market.visit(at("09:22", today)) is False
    assert market.marginal_asked[-1] == (date(2025, 2, 1), date(2025, 2, 28))
    market.marginal_refusal = None
    assert market.visit(at("09:41", today)) is None
    assert market.visit(at("09:43", today))
    assert market.marginal_asked[-1][1] == date(2025, 3, 17)
    assert market.visit(at("10:23", today))
    assert market.marginal_asked[-1] == (date(2025, 2, 1), date(2025, 2, 28))


@pytest.mark.django_db(transaction=True)
@pytest.mark.usefixtures("plant_connected")
def test_settlement_yield_keeps_the_review_first_after_the_short_retry() -> None:
    market = _march_market()
    today = date(2025, 3, 20)
    market.published_through = today
    assert market.visit_all(at("09:21", today)) == [True, True]

    market.sign_in_headers = {
        "RateLimit-Limit": "60;w=60",
        "RateLimit-Remaining": "0",
        "RateLimit-Reset": "30",
    }
    market.direction_asked.clear()
    assert market.visit(at("09:22", today)) is False
    assert market.marginal_asked[-1] == (date(2025, 2, 1), date(2025, 2, 28))
    assert not market.direction_asked
    market.sign_in_headers = {}
    assert market.visit(at("09:25", today)) is None
    assert market.visit(at("09:28", today))
    assert market.direction_asked == [(date(2025, 2, 1), date(2025, 2, 28))]


@pytest.mark.django_db(transaction=True)
def test_a_month_left_unsettled_at_the_month_end_is_read_again_and_alarms_until_then(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant, _ = connected(monkeypatch)
    monkeypatch.setattr(period_store, "store", None)
    monkeypatch.setattr(official_schedules, "get_epias_client", JobProvider)
    _plan_snapshot(system, plant, date(2026, 10, 1))
    corrected = date(2026, 10, 20)
    market = Market(published_through=date(2027, 1, 1))

    def run_day(day: date) -> None:
        market.balancing_through = day - timedelta(days=1)
        moment = at("14:02", day)
        while market.visit(moment) is not None:
            moment += timedelta(minutes=1)

    def without_the_corrected_day(rows: list[dict[str, object]]) -> None:
        rows[:] = [row for row in rows if not str(row["date"]).startswith("2026-10-20T23")]

    run_day(date(2026, 11, 15))
    market.marginal_prices[corrected, 4] = 3111.5
    market.direction_edit = without_the_corrected_day
    run_day(date(2026, 11, 16))
    assert missing_prices(at("15:00", date(2026, 11, 16))) == 0
    run_day(date(2026, 11, 17))
    assert smf_values(corrected)[4] == Decimal("2804.25")
    assert missing_prices(at("15:00", date(2026, 11, 17))) == 0
    run_day(date(2026, 11, 18))
    assert missing_prices(at("15:00", date(2026, 11, 18))) == 1

    market.direction_edit = lambda rows: None
    run_day(date(2026, 12, 1))
    assert smf_values(corrected)[4] == Decimal("3111.5")
    assert missing_prices(at("15:00", date(2026, 12, 1))) == 0


@pytest.mark.django_db(transaction=True)
@pytest.mark.usefixtures("plant_connected")
def test_day_ahead_due_after_the_smf_answer_takes_the_turn_before_the_direction() -> None:
    market = Market(published_through=TOMORROW, balancing_through=YESTERDAY)
    before_final = at("14:01")
    watch_market_prices(before_final)
    day_ahead = MarketPriceFeed.objects.get(series=PriceSeries.DAY_AHEAD)
    MarketPriceFeed.objects.filter(pk=day_ahead.pk).update(available_at=at("14:02"))

    def day_ahead_falls_due(_rows: list[dict[str, object]]) -> None:
        MarketPriceFeed.objects.filter(pk=day_ahead.pk).update(available_at=before_final)

    market.marginal_edit = day_ahead_falls_due
    assert market.visit(before_final) is False
    assert market.direction_asked == []
    assert not MarketPrice.objects.filter(series=PriceSeries.SYSTEM_MARGINAL).exists()

    market.marginal_edit = lambda rows: None
    assert market.visit(at("14:02")) is True
    assert len(values(TOMORROW)) == 24
    market.visit_all(at("14:07"))
    assert len(direction_values(YESTERDAY)) == 24


@pytest.mark.django_db(transaction=True)
@pytest.mark.usefixtures("plant_connected")
def test_the_review_day_does_not_re_read_an_unheld_previous_month() -> None:
    nov_17 = date(2026, 11, 17)
    market = Market(
        published_through=nov_17 + timedelta(days=1),
        balancing_through=nov_17 - timedelta(days=1),
    )
    moment = at("14:02", nov_17)
    while market.visit(moment):
        moment += timedelta(minutes=1)

    # October is collected for the first time, without a second settlement read.
    requested = [
        first + timedelta(days=offset)
        for first, last in market.marginal_asked
        for offset in range((last - first).days + 1)
    ]
    assert sorted(requested) == [
        JANUARY[0] + timedelta(days=i) for i in range((nov_17 - JANUARY[0]).days)
    ]
    assert market.direction_asked == market.marginal_asked
    smf_feed = MarketPriceFeed.objects.get(series=PriceSeries.SYSTEM_MARGINAL)
    assert smf_feed.settled_month == date(2026, 10, 1)
    assert missing_prices(at("15:00", nov_17)) == 0


@pytest.mark.django_db(transaction=True)
@pytest.mark.usefixtures("balancing_held", "plant_connected")
def test_day_ahead_rereads_during_price_hours_and_skips_reserved_future_feed() -> None:
    replace_rows(PlantConfiguration.objects, production_start=TODAY)
    market = Market(published_through=TOMORROW, balancing_through=YESTERDAY)
    assert market.visit_all(at("14:02")) == [True, True]
    feed = MarketPriceFeed.objects.get(series=PriceSeries.DAY_AHEAD)
    MarketPriceFeed.objects.filter(pk=feed.pk).update(available_at=at("14:05"))
    market.asked.clear()
    # During PRICE_HOURS when TOMORROW is already held, a due feed still re-reads (TODAY, TOMORROW).
    assert market.visit(at("14:05")) is True
    assert market.asked == [(TODAY, TOMORROW)]

    # A stale reservation on a feed whose available_at is in the future claims nothing.
    MarketPriceFeed.objects.filter(pk=feed.pk).update(available_at=at("14:30"))
    MarketAccount.objects.update_or_create(
        pk=1, defaults={"kind": PRICE, "work_id": feed.pk, "reserved_until": at("14:20")}
    )
    assert collect_market_price(feed.pk, now=at("14:10"), client=market.client()) is False


@pytest.mark.django_db(transaction=True)
def test_january_delivery_revisions_reach_the_cost_screen_and_numeric_sheet(
    series_reads: SeriesReads, monkeypatch: pytest.MonkeyPatch
) -> None:
    from io import BytesIO

    from django.test import Client
    from openpyxl import load_workbook

    from pyracast.plants.models import MeasurementBasis
    from tests.support.domain import make_system
    from tests.support.production_changes import provider
    from tests.support.series_reads import local_day, official_day, official_mapping

    provider(series_reads.system, series_reads.plant)
    day = date(2027, 1, 1)
    tomorrow = day + timedelta(days=1)
    market = Market(published_through=day, balancing_through=day - timedelta(days=2))
    assert market.visit(at("14:02", day - timedelta(days=1)))
    assert values(day)[12] == Decimal("2512.5")
    market.published_through = tomorrow
    market.balancing_through = day
    for hour in range(24):
        market.directions[day, hour] = DIRECTIONS["surplus" if 12 <= hour <= 14 else "short"]
    for hour in [12, 13]:
        market.prices[day, hour] = 7500
        market.marginal_prices[day, hour] = 6000
    market.prices[day, 14] = 7500.01
    assert market.visit_all(at("14:02", day))
    assert market.visit_all(at("09:21", tomorrow))
    assert len(values(day)) == len(smf_values(day)) == len(direction_values(day)) == 24
    assert values(day)[12:15] == [7500, 7500, Decimal("7500.01")]
    assert smf_values(day)[12:14] == [6000, 6000]
    assert values(day, known_at=at("14:01", day))[12] == Decimal("2512.5")
    read = series_reads
    monkeypatch.setattr(timezone, "now", lambda: at("11:00", tomorrow))
    offset = (day - local_day(0)).days
    mapping = official_mapping(read, MeasurementBasis.NET_EXPORT)
    official_day(read, mapping, offset, energy=dict.fromkeys(range(24), 10))
    read.meter(offset, energy_mwh=9, by_hour={13: 11})
    slot = at("08:40", day - timedelta(days=1))
    read.issue(offset, slot_at=slot, issued_at=slot, power_mw=8)
    month = {"month": "2027-01"}
    body = read.read("error-cost", **month)
    hours = body["days"][0]["hours"]
    rows = {datetime.fromisoformat(h["start"]).astimezone(TIMEZONE).hour: h for h in hours}
    assert rows[12]["reason"] is None
    assert rows[12]["imbalance_open"] is True
    assert rows[13]["imbalance_open"] is False
    assert rows[12]["plan_imbalance_tl"] == "611.25"
    assert rows[12]["forecast_imbalance_tl"] == "1860.00"
    assert rows[12]["plan_kupst_tl"] == "75.00"
    assert rows[12]["forecast_kupst_tl"] == "135.00"
    assert rows[13]["plan_imbalance_tl"] == "1860.00"
    assert rows[14]["reason"] == "price_out_of_range"
    assert rows[14]["ptf"] == "7500.01"
    assert body["compared_hours"] == len(hours) - 1
    # A day total says it is open only for the side that holds an open hour.
    opened = (body["compared_plan_imbalance_open"], body["compared_forecast_imbalance_open"])
    assert opened == (True, False)
    limits = {row["code"]: row["decision_title"] for row in body["rates_used"]}
    assert limits["market.priceCeiling"].startswith("15201 ")
    assert limits["market.balancingPriceCeiling"] == limits["market.priceCeiling"]
    for hour in [12, 13]:
        assert (rows[hour]["ptf"], rows[hour]["smf"]) == ("7500.00", "6000.00")
    response = read.client.get(read.path("error-cost/export"), month)
    assert response.status_code == 200
    sheet = load_workbook(BytesIO(response.content), data_only=True)["Hours"]
    values_by_hour = sheet.values
    headings = next(values_by_hour)
    records = (dict(zip(headings, row, strict=True)) for row in values_by_hour)
    noon, afternoon = [
        row for row in records if (row["PTF (TL/MWh)"], row["SMF (TL/MWh)"]) == (7500, 6000)
    ]
    assert (noon["Reason"], noon["Imbalance"]) == (None, "Not final")
    assert (noon["KGÜP imbalance (TL)"], noon["KGÜP KÜPST (TL)"]) == (611.25, 75)
    assert afternoon["Imbalance"] is None
    assert afternoon["KGÜP imbalance (TL)"] == 1860
    other = Client()
    other.force_login(make_system(label="another").member)
    for route in ("error-cost", "error-cost/export"):
        assert other.get(read.path(route), month).status_code == 403
