import json
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, date, datetime, time, timedelta
from threading import Event
from types import SimpleNamespace
from unittest.mock import MagicMock

import httpx
import pytest
from allauth.account.models import EmailAddress
from django.contrib.auth.models import User
from django.db import connections
from django.utils import timezone

from pyracast.accounts.models import (
    Membership,
    OutboundMail,
    OutboundMailKind,
    Tenant,
)
from pyracast.epias import (
    AUTH_URL,
    BALANCING_URL,
    DAY_AHEAD_URL,
    TIMEZONE,
    EpiasClient,
    EpiasError,
)
from pyracast.metering import acquisition, market_admission, market_prices, official_schedules
from pyracast.metering.collection_models import CheckReason, EpiasSourceKind
from pyracast.metering.market_admission import manual_request, reserve
from pyracast.metering.market_calendar import (
    completed_months,
    newest_balancing_day,
    recent_balancing_start,
)
from pyracast.metering.market_prices import (
    collect_market_price,
    day_ahead_prices,
    system_directions,
    system_marginal_prices,
    watch_market_prices,
)
from pyracast.metering.market_priority import METER, PRICE, due_price_feeds, leading
from pyracast.metering.models import (
    EpiasCollectionJob,
    EpiasConnection,
    MarketAccount,
    MarketPrice,
    MarketPriceFeed,
    MeterCollection,
    MeterPeriod,
    MeterRequirement,
    MeterSubscription,
    OfficialScheduleJob,
    OfficialScheduleSnapshot,
    PriceSeries,
    SystemDirection,
)
from pyracast.method_forecasts.background_admission import BackgroundKind
from pyracast.method_forecasts.models import MethodSlotJob
from pyracast.method_forecasts.retrospective import start_retrospective
from pyracast.method_forecasts.retrospective_throttle import live_work_open
from pyracast.orchestration.background import dispatch_background
from pyracast.orchestration.dispatcher import (
    MarketTurns,
    _publish_between_cycles,
    _publish_market_turn,
)
from pyracast.orchestration.kinds import _worker_turn_waiting
from pyracast.plants.models import ForecastUpdateLane, ForecastUpdateState, Plant
from pyracast.regions.customer_order import CustomerRank
from pyracast.regions.models import Region
from tests.support.budgets import captured_statements
from tests.support.customer_ranks import mail_to
from tests.support.epias import PASSWORD, TICKET, USERNAME
from tests.support.immutable_rows import replace_rows
from tests.support.market_prices import (
    direction_rows,
    marginal_price_rows,
    price_rows,
    seed_balancing_history,
)
from tests.support.meter_acquisition import install_store
from tests.support.metering import connected
from tests.support.method_issues import capacity_of, enroll
from tests.support.official_schedule_jobs import JobProvider, manual_mapping
from tests.support.plant_operations import make_plant

pytestmark = pytest.mark.django_db(transaction=True)

MIDNIGHT = datetime(2026, 12, 27, 21, 0, tzinfo=UTC)  # 2026-12-28 00:00 +03
NIGHT_DAY = date(2026, 12, 28)
YESTERDAY = date(2026, 12, 27)
HOUR = timedelta(hours=1)
DAY = timedelta(days=1)
STATED_ALLOWANCE = {
    "RateLimit-Limit": "60;w=60",
    "RateLimit-Remaining": "50",
    "RateLimit-Reset": "50",
}


def _ist(day: date, clock: str) -> datetime:
    return datetime.combine(day, time.fromisoformat(clock), TIMEZONE)


class _SimClock:
    def __init__(self, start: datetime) -> None:
        self.now = start
        self.mono = 1000.0

    def advance(self, seconds: float) -> None:
        self.now += timedelta(seconds=seconds)
        self.mono += seconds


def _install_clock(monkeypatch: pytest.MonkeyPatch, clock: _SimClock) -> None:
    monkeypatch.setattr(timezone, "now", lambda: clock.now)
    monkeypatch.setattr("pyracast.background.clock.time.monotonic", lambda: clock.mono)


def _meter_rows(
    body: dict[str, object], *, hours_limit: int | None = None
) -> list[dict[str, object]]:
    start = datetime.fromisoformat(str(body["startDate"]))
    end = datetime.fromisoformat(str(body["endDate"]))
    count = ((end.date() - start.date()).days + 1) * 24
    if hours_limit is not None:
        count = min(count, hours_limit)
    settlement = "powerplantId" in body
    stamps = [(start + n * HOUR).astimezone(TIMEZONE) for n in range(count)]
    return [
        {
            "date": stamp.isoformat(),
            "hour": stamp.hour if settlement else f"{stamp.hour:02}:00",
            "total": 1.5,
        }
        for stamp in stamps
    ]


def _seed_night_fleet(
    *,
    plants: int,
    history_count: int,
    at: datetime = MIDNIGHT,
    rank_of: Callable[[int], CustomerRank] | None = None,
) -> tuple[list[int], list[int]]:
    """Seed `plants` feeds with 9 night checks each plus `history_count` history pieces."""
    today = at.astimezone(TIMEZONE).date()
    yesterday = today - DAY
    retry_until = _ist(today, "08:55")
    settled_months = completed_months(today, 2)
    night_ids: list[int] = []
    history_ids: list[int] = []
    tenants_by_rank: dict[CustomerRank, Tenant] = {}

    def _tenant_for(rank: CustomerRank) -> Tenant:
        if rank in tenants_by_rank:
            return tenants_by_rank[rank]
        tenant = Tenant.objects.create(name=f"Tenant {rank.name}")
        if rank == CustomerRank.VISIBLE:
            user = User.objects.create(
                username=f"viewer_{rank.name}",
                email=f"viewer_{rank.name}@example.com",
                last_login=at - DAY,
            )
            EmailAddress.objects.create(user=user, email=user.email, verified=True, primary=True)
            Membership.objects.create(tenant=tenant, user=user)
        tenants_by_rank[rank] = tenant
        return tenant

    for index in range(1, plants + 1):
        rank = rank_of(index) if rank_of else CustomerRank.SILENT
        eic = f"40W{index:012d}A"
        rt_feed = MeterCollection.objects.create(
            source_kind=EpiasSourceKind.REALTIME_GENERATION,
            eic=eic,
            provider_plant_id=index,
            opened_at=at - 90 * DAY,
        )
        st_feed = MeterCollection.objects.create(
            source_kind=EpiasSourceKind.SETTLEMENT_INJECTION,
            eic=eic,
            provider_plant_id=10_000 + index,
            opened_at=at - 90 * DAY,
        )
        if rank_of is not None:
            tenant = _tenant_for(rank)
            region = Region.objects.create(
                tenant=tenant,
                name=f"Region {index}",
                latitude=38.0 + index * 0.01,
                longitude=32.0 + index * 0.01,
                status="approved",
                revision=1,
                approved_revision=1,
                approved_at=at,
            )
            plant = Plant.objects.create(region=region, name=f"Plant {index}")
            if rank == CustomerRank.MAILED:
                mail_to(plant, effective_from=at - DAY)
            conn = EpiasConnection.objects.create(
                plant=plant,
                eic=eic,
                provider_plant_id=index,
                settlement_plant_id=10_000 + index,
                enabled=True,
            )
            MeterSubscription.objects.create(
                collection=rt_feed,
                plant=plant,
                connection=conn,
                source_kind=EpiasSourceKind.REALTIME_GENERATION,
                active=True,
                meter_period_start=1,
                entry_market_day=today,
                entry_floor_day=today - 90 * DAY,
                entered_at=at,
            )
            MeterSubscription.objects.create(
                collection=st_feed,
                plant=plant,
                connection=conn,
                source_kind=EpiasSourceKind.SETTLEMENT_INJECTION,
                active=True,
                meter_period_start=1,
                entry_market_day=today,
                entry_floor_day=today - 366 * DAY,
                entered_at=at,
            )

        for offset in range(1, 8):
            day = today - offset * DAY
            period = MeterPeriod.objects.create(
                collection=rt_feed, period_start=day, period_end=day
            )
            req = MeterRequirement.objects.create(
                period=period,
                check_key=f"nightly:{today.isoformat()}",
                reason=CheckReason.NIGHTLY,
                background=False,
                scheduled_for=at,
                available_at=at,
                retry_until=retry_until if day == yesterday else None,
            )
            night_ids.append(req.pk)

        for first, last in settled_months:
            period = MeterPeriod.objects.create(
                collection=st_feed, period_start=first, period_end=last
            )
            req = MeterRequirement.objects.create(
                period=period,
                check_key=f"nightly:{today.isoformat()}",
                reason=CheckReason.NIGHTLY,
                background=False,
                scheduled_for=at,
                available_at=at,
            )
            night_ids.append(req.pk)

        per_plant = history_count // plants + (1 if index <= history_count % plants else 0)
        for age in range(per_plant):
            day = today - (10 + age) * DAY
            period = MeterPeriod.objects.create(
                collection=rt_feed, period_start=day, period_end=day
            )
            req = MeterRequirement.objects.create(
                period=period,
                check_key="initial",
                reason=CheckReason.INITIAL,
                background=True,
                scheduled_for=at - DAY,
                available_at=at - DAY,
            )
            history_ids.append(req.pk)

    return night_ids, history_ids


def test_fifty_one_plants_night_checks_finish_within_eleven_minutes_and_history_starts_at_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    install_store(monkeypatch)
    clock = _SimClock(MIDNIGHT)
    _install_clock(monkeypatch, clock)

    def rank_of(index: int) -> CustomerRank:
        if index <= 10:
            return CustomerRank.MAILED
        if index <= 25:
            return CustomerRank.VISIBLE
        return CustomerRank.SILENT

    night_ids, history_ids = _seed_night_fleet(
        plants=51, history_count=800, at=MIDNIGHT, rank_of=rank_of
    )
    assert (len(night_ids), len(history_ids)) == (459, 800)
    night_set = set(night_ids)
    history_set = set(history_ids)

    used_in_minute: dict[int, int] = {}
    calls = 0
    refusals = 0
    call_order: list[tuple[int, bool, date, int]] = []
    last_night_at: datetime | None = None
    first_hist_at: datetime | None = None

    def answer(request: httpx.Request) -> httpx.Response:
        nonlocal calls, refusals
        if str(request.url) == AUTH_URL:
            return httpx.Response(201, text=TICKET)
        clock.advance(1.0)
        calls += 1
        minute = int(clock.now.timestamp()) // 60
        used_in_minute[minute] = used_in_minute.get(minute, 0) + 1
        remaining = 60 - used_in_minute[minute]
        reset = max(1, 60 - int(clock.now.timestamp()) % 60)
        if remaining < 0:
            refusals += 1
            return httpx.Response(429, headers={"Retry-After": str(reset)})
        body = json.loads(request.content)
        rows = _meter_rows(body)
        return httpx.Response(
            200,
            json={
                "items": rows,
                "page": {"number": 1, "size": body["page"]["size"], "total": len(rows)},
            },
            headers={
                "RateLimit-Limit": "60;w=60",
                "RateLimit-Remaining": str(remaining),
                "RateLimit-Reset": str(reset),
            },
        )

    client = EpiasClient(
        httpx.Client(transport=httpx.MockTransport(answer)),
        username=USERNAME,
        password=PASSWORD,
    )
    monkeypatch.setattr(acquisition, "get_epias_client", lambda: client)

    original_acquire = acquisition.acquire_meter_period

    def track_acquire(requirement_id: int, **kwargs: object) -> bool:
        nonlocal last_night_at, first_hist_at
        req = MeterRequirement.objects.select_related("period__collection").get(pk=requirement_id)
        ok = original_acquire(requirement_id, **kwargs)  # type: ignore[arg-type]
        if ok:
            call_order.append(
                (
                    req.pk,
                    req.background,
                    req.period.period_start,
                    req.period.collection.provider_plant_id,
                )
            )
            if req.pk in night_set:
                last_night_at = clock.now
            elif req.pk in history_set and first_hist_at is None:
                first_hist_at = clock.now
        return ok

    monkeypatch.setattr(acquisition, "acquire_meter_period", track_acquire)

    while first_hist_at is None and (clock.now - MIDNIGHT) < timedelta(minutes=20):
        chosen = reserve(clock.now)
        if chosen is not None and chosen[0] == METER:
            acquisition.deliver_meter_period(chosen[1])
        else:
            clock.advance(2.0)

    assert last_night_at is not None
    assert first_hist_at is not None
    night_minutes = (last_night_at - MIDNIGHT).total_seconds() / 60.0
    assert night_minutes <= 10.0, f"Night checks took {night_minutes:.2f} min"
    # 459 = 9 * 51 hits remaining=9 on call 459; history starts as soon as the minute resets.
    assert (first_hist_at - last_night_at).total_seconds() <= 12.0
    assert refusals == 0
    assert MeterRequirement.objects.filter(pk__in=night_ids, status="completed").count() == 459

    # Order: yesterday first, then MAILED newest days, VISIBLE newest days, SILENT, then history.
    night_calls = [item for item in call_order if not item[1]]
    assert all(day == YESTERDAY for _, _, day, _ in night_calls[:51])
    mailed_rest = night_calls[51 : 51 + 10 * 8]
    assert all((pid if pid <= 51 else pid - 10_000) <= 10 for _, _, _, pid in mailed_rest)
    assert [day for _, _, day, _ in mailed_rest] == sorted(
        (day for _, _, day, _ in mailed_rest), reverse=True
    )
    visible_rest = night_calls[51 + 10 * 8 : 51 + 25 * 8]
    assert all(11 <= (pid if pid <= 51 else pid - 10_000) <= 25 for _, _, _, pid in visible_rest)
    first_history_index = next(i for i, item in enumerate(call_order) if item[1])
    assert first_history_index == 459


def test_past_day_recalculation_runs_while_night_checks_and_foreground_projections_wait(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    install_store(monkeypatch)
    system, plant, linked = connected(monkeypatch)
    facts = enroll(system, plant, monkeypatch, at=MIDNIGHT - DAY, with_feed=False)
    past = start_retrospective(
        system.admin,
        plant.region_id,
        YESTERDAY,
        YESTERDAY,
        ("08:40",),
        expected_facts=facts.pk,
        expected_capacity=capacity_of(plant).pk,
        now=MIDNIGHT,
    ).units.get()

    feed, _ = MeterCollection.objects.get_or_create(
        source_kind=EpiasSourceKind.REALTIME_GENERATION,
        eic=linked.eic,
        provider_plant_id=linked.provider_plant_id,
        defaults={"opened_at": MIDNIGHT - 90 * DAY},
    )
    period, _ = MeterPeriod.objects.get_or_create(
        collection=feed, period_start=YESTERDAY, period_end=YESTERDAY
    )
    MeterRequirement.objects.create(
        period=period,
        check_key=f"nightly:{NIGHT_DAY.isoformat()}",
        reason=CheckReason.NIGHTLY,
        background=False,
        scheduled_for=MIDNIGHT,
        available_at=MIDNIGHT,
        retry_until=_ist(NIGHT_DAY, "08:55"),
    )
    # A pending foreground projection (as produced by yesterday's night check) waits on epias.
    assert plant.current_configuration is not None
    EpiasCollectionJob.objects.create(
        plant=plant,
        connection=linked,
        connection_revision=linked.revision,
        configuration=plant.current_configuration,
        source_kind=EpiasSourceKind.REALTIME_GENERATION,
        target_date=YESTERDAY,
        period_end_day=YESTERDAY,
        background=False,
        scheduled_for=MIDNIGHT,
        available_at=MIDNIGHT,
        retry_until=_ist(NIGHT_DAY, "08:55"),
        provider_plant={"eic": linked.eic, "id": linked.provider_plant_id},
    )

    assert live_work_open(MIDNIGHT, market=True) is True
    assert live_work_open(MIDNIGHT, market=False) is False

    actors = {kind: MagicMock() for kind in BackgroundKind}
    assert dispatch_background(actors, now=MIDNIGHT) == 1
    actors[BackgroundKind.PAST_DAY].send.assert_called_once_with(past.pk)


def test_refusal_and_low_allowance_pause_night_checks_and_history_while_console_keeps_access(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    install_store(monkeypatch)
    operator = User.objects.create(username="night_ops", is_staff=True, is_superuser=True)
    clock = _SimClock(MIDNIGHT)
    _install_clock(monkeypatch, clock)

    feed = MeterCollection.objects.create(
        source_kind=EpiasSourceKind.REALTIME_GENERATION,
        eic="40W000000000099A",
        provider_plant_id=99,
        opened_at=MIDNIGHT - 90 * DAY,
    )
    night_1, night_2, night_3 = [
        MeterRequirement.objects.create(
            period=MeterPeriod.objects.create(
                collection=feed,
                period_start=YESTERDAY - offset * DAY,
                period_end=YESTERDAY - offset * DAY,
            ),
            check_key=f"nightly:{NIGHT_DAY.isoformat()}",
            reason=CheckReason.NIGHTLY,
            background=False,
            scheduled_for=MIDNIGHT,
            available_at=MIDNIGHT,
        )
        for offset in range(3)
    ]
    history = MeterRequirement.objects.create(
        period=MeterPeriod.objects.create(
            collection=feed, period_start=YESTERDAY - 20 * DAY, period_end=YESTERDAY - 20 * DAY
        ),
        check_key="initial",
        reason=CheckReason.INITIAL,
        background=True,
        scheduled_for=MIDNIGHT - DAY,
        available_at=MIDNIGHT - DAY,
    )

    mode = "low_allowance"

    def answer(request: httpx.Request) -> httpx.Response:
        if str(request.url) == AUTH_URL:
            return httpx.Response(201, text=TICKET)
        if mode == "refuse":
            return httpx.Response(429, headers={"Retry-After": "120"})
        body = json.loads(request.content)
        rows = _meter_rows(body)
        return httpx.Response(
            200,
            json={
                "items": rows,
                "page": {"number": 1, "size": body["page"]["size"], "total": len(rows)},
            },
            headers={
                "RateLimit-Limit": "60;w=60",
                "RateLimit-Remaining": "9",
                "RateLimit-Reset": "45",
            },
        )

    client = EpiasClient(
        httpx.Client(transport=httpx.MockTransport(answer)),
        username=USERNAME,
        password=PASSWORD,
    )
    monkeypatch.setattr(acquisition, "get_epias_client", lambda: client)

    # Low allowance (< 10) stops batch after piece 1 and pauses both night checks and history.
    assert reserve(clock.now) == (METER, night_1.pk)
    acquisition.deliver_meter_period(night_1.pk)
    night_1.refresh_from_db()
    night_2.refresh_from_db()
    history.refresh_from_db()
    assert (night_1.status, night_2.status, history.status) == ("completed", "pending", "pending")
    assert reserve(clock.now + timedelta(seconds=10)) is None

    # Console still gets the reserved last calls during low-allowance pause.
    with manual_request(operator.pk) as (token, _):
        assert MarketAccount.objects.get().lease_token == token

    # After reset, a 429 refusal stops the batch and pauses everybody including console.
    clock.advance(50.0)
    mode = "refuse"
    assert reserve(clock.now) == (METER, night_2.pk)
    acquisition.deliver_meter_period(night_2.pk)
    night_2.refresh_from_db()
    night_3.refresh_from_db()
    assert (night_2.status, night_3.status) == ("pending", "pending")
    assert reserve(clock.now + timedelta(seconds=30)) is None
    with (
        pytest.raises(EpiasError, match="market_account_unavailable"),
        manual_request(operator.pk),
    ):
        pytest.fail("Provider refusal pauses console too.")


def test_running_batch_yields_between_pieces_to_waiting_console_operator(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    install_store(monkeypatch)
    operator = User.objects.create(username="console_ops", is_staff=True, is_superuser=True)
    feed = MeterCollection.objects.create(
        source_kind=EpiasSourceKind.REALTIME_GENERATION,
        eic="40W000000000098A",
        provider_plant_id=98,
        opened_at=MIDNIGHT - 90 * DAY,
    )
    now = timezone.now()
    pieces = [
        MeterRequirement.objects.create(
            period=MeterPeriod.objects.create(
                collection=feed,
                period_start=YESTERDAY - offset * DAY,
                period_end=YESTERDAY - offset * DAY,
            ),
            check_key=f"nightly:{NIGHT_DAY.isoformat()}",
            reason=CheckReason.NIGHTLY,
            background=False,
            scheduled_for=now,
            available_at=now,
        )
        for offset in range(4)
    ]

    in_first = Event()
    console_entered = Event()

    def answer(request: httpx.Request) -> httpx.Response:
        if str(request.url) == AUTH_URL:
            return httpx.Response(201, text=TICKET)
        in_first.set()
        assert console_entered.wait(timeout=5)
        body = json.loads(request.content)
        rows = _meter_rows(body)
        return httpx.Response(
            200,
            json={
                "items": rows,
                "page": {"number": 1, "size": body["page"]["size"], "total": len(rows)},
            },
            headers=STATED_ALLOWANCE,
        )

    client = EpiasClient(
        httpx.Client(transport=httpx.MockTransport(answer)),
        username=USERNAME,
        password=PASSWORD,
    )
    monkeypatch.setattr(acquisition, "get_epias_client", lambda: client)

    def run_batch() -> None:
        try:
            acquisition.deliver_meter_period(pieces[0].pk)
        finally:
            connections.close_all()

    def run_console() -> None:
        try:
            assert in_first.wait(timeout=5)
            # Small head start so _waiting_for_console acquires its shared lock while piece 0 runs.
            with manual_request(operator.pk) as (token, _):
                assert MarketAccount.objects.get().lease_token == token
        finally:
            connections.close_all()

    original_waiting = market_admission._waiting_for_console

    from collections.abc import Iterator
    from contextlib import contextmanager

    @contextmanager
    def notify_waiting() -> Iterator[None]:
        with original_waiting():
            console_entered.set()
            yield

    monkeypatch.setattr(market_admission, "_waiting_for_console", notify_waiting)

    assert reserve(now) == (METER, pieces[0].pk)
    with ThreadPoolExecutor(2) as pool:
        batch_future = pool.submit(run_batch)
        console_future = pool.submit(run_console)
        console_future.result(timeout=10)
        batch_future.result(timeout=10)

    statuses = [MeterRequirement.objects.get(pk=p.pk).status for p in pieces]
    assert statuses[0] == "completed"
    assert statuses[1:] == ["pending", "pending", "pending"]


def test_half_published_yesterday_neither_blocks_while_waiting_nor_is_forgotten_when_due(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    install_store(monkeypatch)
    clock = _SimClock(MIDNIGHT)
    _install_clock(monkeypatch, clock)

    feed = MeterCollection.objects.create(
        source_kind=EpiasSourceKind.REALTIME_GENERATION,
        eic="40W000000000097A",
        provider_plant_id=97,
        opened_at=MIDNIGHT - 90 * DAY,
    )
    yesterday_req = MeterRequirement.objects.create(
        period=MeterPeriod.objects.create(
            collection=feed, period_start=YESTERDAY, period_end=YESTERDAY
        ),
        check_key=f"nightly:{NIGHT_DAY.isoformat()}",
        reason=CheckReason.NIGHTLY,
        background=False,
        scheduled_for=MIDNIGHT,
        available_at=MIDNIGHT,
        retry_until=_ist(NIGHT_DAY, "08:55"),
    )
    hist = [
        MeterRequirement.objects.create(
            period=MeterPeriod.objects.create(
                collection=feed,
                period_start=YESTERDAY - (10 + i) * DAY,
                period_end=YESTERDAY - (10 + i) * DAY,
            ),
            check_key="initial",
            reason=CheckReason.INITIAL,
            background=True,
            scheduled_for=MIDNIGHT - DAY,
            available_at=MIDNIGHT - DAY,
        )
        for i in range(4)
    ]

    yesterday_complete = False
    seen_days: list[date] = []

    def answer(request: httpx.Request) -> httpx.Response:
        if str(request.url) == AUTH_URL:
            return httpx.Response(201, text=TICKET)
        body = json.loads(request.content)
        day = datetime.fromisoformat(body["startDate"]).astimezone(TIMEZONE).date()
        seen_days.append(day)
        limit = 18 if day == YESTERDAY and not yesterday_complete else None
        rows = _meter_rows(body, hours_limit=limit)
        return httpx.Response(
            200,
            json={
                "items": rows,
                "page": {"number": 1, "size": body["page"]["size"], "total": len(rows)},
            },
            headers=STATED_ALLOWANCE,
        )

    client = EpiasClient(
        httpx.Client(transport=httpx.MockTransport(answer)),
        username=USERNAME,
        password=PASSWORD,
    )
    monkeypatch.setattr(acquisition, "get_epias_client", lambda: client)

    # First run: yesterday returns partial (18h -> publication recheck in +30 min), not blocking!
    assert reserve(clock.now) == (METER, yesterday_req.pk)
    assert acquisition.acquire_meter_period(yesterday_req.pk, now=clock.now) is True
    yesterday_req.refresh_from_db()
    assert yesterday_req.status == "completed_partial"
    recheck = MeterRequirement.objects.get(
        period=yesterday_req.period, reason=CheckReason.PUBLICATION
    )
    assert recheck.status == "pending"
    assert recheck.available_at > clock.now
    assert live_work_open(clock.now, market=True) is False

    # While yesterday's recheck waits, history runs uninterrupted!
    assert reserve(clock.now) == (METER, hist[0].pk)
    assert acquisition.acquire_meter_period(hist[0].pk, now=clock.now) is True
    hist[0].refresh_from_db()
    assert hist[0].status == "completed"

    # When yesterday becomes due again, it immediately preempts history and completes!
    yesterday_complete = True
    clock.now = recheck.available_at
    assert reserve(clock.now) == (METER, recheck.pk)
    acquisition.deliver_meter_period(recheck.pk)
    recheck.refresh_from_db()
    assert recheck.status == "completed"
    assert all(MeterRequirement.objects.get(pk=h.pk).status == "completed" for h in hist)


def test_two_workers_never_read_the_same_piece_twice(monkeypatch: pytest.MonkeyPatch) -> None:
    install_store(monkeypatch)
    now = _ist(NIGHT_DAY, "08:40")
    clock = _SimClock(now)
    _install_clock(monkeypatch, clock)
    feed = MeterCollection.objects.create(
        source_kind=EpiasSourceKind.REALTIME_GENERATION,
        eic="40W000000000096A",
        provider_plant_id=96,
        opened_at=MIDNIGHT - 90 * DAY,
    )
    days = [YESTERDAY - offset * DAY for offset in (0, 1, 2, 3, 10, 11, 12, 13)]
    pieces = [
        MeterRequirement.objects.create(
            period=MeterPeriod.objects.create(
                collection=feed,
                period_start=day,
                period_end=day,
            ),
            check_key=f"nightly:{NIGHT_DAY.isoformat()}" if offset < 4 else "initial",
            reason=CheckReason.NIGHTLY if offset < 4 else CheckReason.INITIAL,
            background=offset >= 4,
            scheduled_for=MIDNIGHT,
            available_at=MIDNIGHT,
            retry_until=_ist(NIGHT_DAY, "09:00") if offset < 4 else None,
        )
        for offset, day in enumerate(days)
    ]

    first_read = Event()
    finish_first_read = Event()
    fetched: list[date] = []

    def answer(request: httpx.Request) -> httpx.Response:
        if str(request.url) == AUTH_URL:
            return httpx.Response(201, text=TICKET)
        body = json.loads(request.content)
        fetched.append(datetime.fromisoformat(body["startDate"]).astimezone(TIMEZONE).date())
        if not first_read.is_set():
            first_read.set()
            assert finish_first_read.wait(timeout=5)
        rows = _meter_rows(body)
        return httpx.Response(
            200,
            json={
                "items": rows,
                "page": {"number": 1, "size": body["page"]["size"], "total": len(rows)},
            },
            headers=STATED_ALLOWANCE,
        )

    def make_client() -> EpiasClient:
        return EpiasClient(
            httpx.Client(transport=httpx.MockTransport(answer)),
            username=USERNAME,
            password=PASSWORD,
        )

    monkeypatch.setattr(acquisition, "get_epias_client", make_client)

    def worker(start_id: int) -> None:
        try:
            acquisition.deliver_meter_period(start_id)
        finally:
            connections.close_all()

    assert reserve(now) == (METER, pieces[0].pk)
    with ThreadPoolExecutor(1) as pool:
        first = pool.submit(worker, pieces[0].pk)
        try:
            assert first_read.wait(timeout=5)
            acquisition.deliver_meter_period(pieces[0].pk)
            assert fetched == days[:1]
        finally:
            finish_first_read.set()
        first.result(timeout=15)

    statuses = MeterRequirement.objects.filter(pk__in=[p.pk for p in pieces]).order_by("pk")
    assert fetched == days[:4]
    assert list(statuses.values_list("status", flat=True)) == ["completed"] * 4 + ["pending"] * 4

    meter_actor = MagicMock()
    actors = {"collect_epias": MagicMock(), METER: meter_actor}
    clock.advance((_ist(NIGHT_DAY, "09:09:59") - now).total_seconds())
    _publish_market_turn(actors)
    meter_actor.send.assert_not_called()

    clock.advance(2)
    _publish_market_turn(actors)
    meter_actor.send.assert_called_once_with(pieces[4].pk)
    acquisition.deliver_meter_period(pieces[4].pk)

    assert sorted(fetched, reverse=True) == days
    assert list(statuses.values_list("status", flat=True)) == ["completed"] * 8


def test_mail_and_outage_at_01_00_are_not_delayed_by_a_running_meter_batch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    install_store(monkeypatch)
    at_0100 = _ist(NIGHT_DAY, "01:00")
    _, plant = make_plant(monkeypatch)
    clock = _SimClock(at_0100)
    _install_clock(monkeypatch, clock)

    feed = MeterCollection.objects.create(
        source_kind=EpiasSourceKind.REALTIME_GENERATION,
        eic="40W000000000095A",
        provider_plant_id=95,
        opened_at=at_0100 - 90 * DAY,
    )
    pieces = [
        MeterRequirement.objects.create(
            period=MeterPeriod.objects.create(
                collection=feed,
                period_start=YESTERDAY - offset * DAY,
                period_end=YESTERDAY - offset * DAY,
            ),
            check_key=f"nightly:{NIGHT_DAY.isoformat()}",
            reason=CheckReason.NIGHTLY,
            background=False,
            scheduled_for=at_0100,
            available_at=at_0100,
        )
        for offset in range(5)
    ]

    # During piece 0's HTTP fetch, an outage queues a due FORWARD update at 01:00.
    def answer(request: httpx.Request) -> httpx.Response:
        if str(request.url) == AUTH_URL:
            return httpx.Response(201, text=TICKET)
        if not ForecastUpdateState.objects.exists():
            ForecastUpdateState.objects.create(
                plant=plant,
                reference_at=at_0100,
                slot_at=at_0100,
                call_scope="ahead",
                target_call_fingerprint="1" * 64,
                lane=ForecastUpdateLane.FORWARD,
                priority_band=0,
                focus_date=NIGHT_DAY,
                due_since=at_0100,
                available_at=at_0100,
            )
        body = json.loads(request.content)
        rows = _meter_rows(body)
        return httpx.Response(
            200,
            json={
                "items": rows,
                "page": {"number": 1, "size": body["page"]["size"], "total": len(rows)},
            },
            headers=STATED_ALLOWANCE,
        )

    client = EpiasClient(
        httpx.Client(transport=httpx.MockTransport(answer)),
        username=USERNAME,
        password=PASSWORD,
    )
    monkeypatch.setattr(acquisition, "get_epias_client", lambda: client)

    assert reserve(at_0100) == (METER, pieces[0].pk)
    acquisition.deliver_meter_period(pieces[0].pk, yield_turn=_worker_turn_waiting)
    statuses = [MeterRequirement.objects.get(pk=p.pk).status for p in pieces]
    assert statuses == ["completed", "pending", "pending", "pending", "pending"]

    # A due MethodSlotJob also yields after the current piece.
    ForecastUpdateState.objects.all().delete()
    MethodSlotJob.objects.create(plant=plant, slot_at=at_0100, available_at=at_0100)
    assert _worker_turn_waiting(at_0100) is True
    MethodSlotJob.objects.all().delete()
    assert _worker_turn_waiting(at_0100) is False

    # Outbound mail at 01:00 publishes immediately between cycles even while night checks wait.
    monkeypatch.setattr(
        "pyracast.notifications.runtime.datetime",
        SimpleNamespace(now=lambda _: clock.now.astimezone(UTC)),
    )
    mail = OutboundMail.objects.create(
        kind=OutboundMailKind.PASSWORD_CHANGED,
        recipient="owner@example.test",
        language="en",
        created_at=at_0100,
        available_at=at_0100,
        expires_at=at_0100 + DAY,
        context={},
    )
    actors = {
        name: MagicMock()
        for name in (
            "send_outbound_mail",
            "send_outreach_mail",
            "update_forecast_forward",
            "collect_epias",
            METER,
        )
    }
    _publish_between_cycles(actors, MagicMock(), MarketTurns(actors, failed=False))
    actors["send_outbound_mail"].send.assert_called_once_with(mail.pk)


def test_balancing_prices_at_02_00_fill_two_months_ahead_of_thousand_meter_pieces(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    install_store(monkeypatch)
    at_0200 = _ist(NIGHT_DAY, "02:00")
    clock = _SimClock(at_0200)
    _install_clock(monkeypatch, clock)

    system, plant, _ = connected(monkeypatch)
    monkeypatch.setattr(official_schedules, "get_epias_client", JobProvider)
    # 13 months of held plans, 0 system prices, 0 system directions, and 1,000 meter history pieces!
    mapping = manual_mapping(system, plant)
    first_plan = date(2025, 11, 15)
    OfficialScheduleSnapshot.objects.create(
        mapping=mapping,
        target_date=first_plan,
        retrieved_at=at_0200 - DAY,
        content_sha256="b" * 64,
    )
    EpiasCollectionJob.objects.all().delete()
    MeterRequirement.objects.all().delete()
    _seed_night_fleet(plants=51, history_count=1000, at=at_0200)
    # Remove the night checks so 1,000 history pieces wait at 02:00.
    MeterRequirement.objects.filter(background=False).delete()
    assert MeterRequirement.objects.filter(background=True).count() == 1000
    assert not MarketPrice.objects.filter(series=PriceSeries.SYSTEM_MARGINAL).exists()
    assert not SystemDirection.objects.exists()

    newest_bal = newest_balancing_day(at_0200)
    two_month_start = recent_balancing_start(at_0200)
    expected_two_month_days = (newest_bal - two_month_start).days + 1
    assert expected_two_month_days == 56  # Nov 1 .. Dec 26

    published_through = NIGHT_DAY

    def answer(request: httpx.Request) -> httpx.Response:
        if str(request.url) == AUTH_URL:
            return httpx.Response(201, text=TICKET)
        clock.advance(1.0)
        body = json.loads(request.content)
        url = str(request.url)
        if url == f"{DAY_AHEAD_URL}/mcp":
            rows = price_rows(body, published_through=published_through)
            return httpx.Response(200, json={"items": rows, "statistic": {"priceAvg": 1}})
        if url == f"{BALANCING_URL}/system-marginal-price":
            rows = marginal_price_rows(body, published_through=newest_bal)
            return httpx.Response(
                200, json={"items": rows, "page": None, "statistics": {"smpAvg": 1}}
            )
        if url == f"{BALANCING_URL}/system-direction":
            rows = direction_rows(body, published_through=newest_bal)
            return httpx.Response(200, json={"items": rows, "page": None})
        rows = _meter_rows(body)
        return httpx.Response(
            200,
            json={
                "items": rows,
                "page": {"number": 1, "size": body["page"]["size"], "total": len(rows)},
            },
            headers=STATED_ALLOWANCE,
        )

    client = EpiasClient(
        httpx.Client(transport=httpx.MockTransport(answer)),
        username=USERNAME,
        password=PASSWORD,
    )
    monkeypatch.setattr(acquisition, "get_epias_client", lambda: client)
    monkeypatch.setattr(market_prices, "get_epias_client", lambda: client)

    # watch_market_prices opens feeds at 02:00 (outside PRICE_HOURS).
    watch_market_prices(clock.now)
    smf_feed = MarketPriceFeed.objects.get(series=PriceSeries.SYSTEM_MARGINAL)
    da_feed = MarketPriceFeed.objects.get(series=PriceSeries.DAY_AHEAD)

    def two_months_held() -> bool:
        starts = [
            _ist(two_month_start + offset * DAY, "00:00")
            for offset in range(expected_two_month_days)
        ]
        smf_days = MarketPrice.objects.filter(
            series=PriceSeries.SYSTEM_MARGINAL, publication=1, starts_at__in=starts
        ).count()
        dir_days = SystemDirection.objects.filter(publication=1, starts_at__in=starts).count()
        return smf_days == expected_two_month_days and dir_days == expected_two_month_days

    # Simulate 10-second dispatch cycles until the last two months of SMF + direction are held.
    while not two_months_held() and (clock.now - at_0200) < timedelta(minutes=3):
        chosen = reserve(clock.now)
        assert chosen is not None
        if chosen[0] == PRICE:
            assert collect_market_price(chosen[1], now=clock.now, client=client) is True
        else:
            assert acquisition.acquire_meter_period(chosen[1], now=clock.now) is True
        clock.advance(10.0)

    elapsed = (clock.now - at_0200).total_seconds()
    assert two_months_held(), f"Last two months not complete within 3 min ({elapsed:.1f}s)"
    assert elapsed <= 180.0
    assert len(system_marginal_prices(newest_bal)) == 24
    assert len(system_directions(newest_bal)) == 24
    assert len(system_marginal_prices(two_month_start)) == 24

    # Afterwards, older balancing months alternate 1-for-1 with meter history across 51 fresh feeds.
    seen_kinds: list[str] = []
    for _ in range(12):
        chosen = reserve(clock.now)
        assert chosen is not None
        seen_kinds.append(chosen[0])
        if chosen[0] == PRICE:
            assert collect_market_price(chosen[1], now=clock.now, client=client) is True
        else:
            assert acquisition.acquire_meter_period(chosen[1], now=clock.now) is True
        clock.advance(1.0)
    assert seen_kinds[:10] == [METER, PRICE] * 5

    # Morning protection (08:30-09:20) still holds price reads.
    clock.now = _ist(NIGHT_DAY, "08:45")
    assert not due_price_feeds(clock.now).exists()
    assert leading(clock.now) is None
    clock.now = _ist(NIGHT_DAY, "09:15")
    assert not due_price_feeds(clock.now).exists()
    leader_0915 = leading(clock.now)
    assert leader_0915 is None or leader_0915.kind != PRICE

    # Yesterday night checks, daily plans, and 14:02 day-ahead of tomorrow stay ahead of SMF.
    at_1402 = _ist(NIGHT_DAY, "14:02")
    clock.now = at_1402
    published_through = NIGHT_DAY + DAY
    MarketPriceFeed.objects.filter(pk=da_feed.pk).update(available_at=at_1402)
    MarketPriceFeed.objects.filter(pk=smf_feed.pk).update(available_at=at_1402)
    assert reserve(at_1402) == (PRICE, da_feed.pk)
    assert collect_market_price(da_feed.pk, now=at_1402, client=client) is True
    assert len(day_ahead_prices(NIGHT_DAY + DAY)) == 24

    # Daily plan also precedes balancing prices.
    daily_plan = OfficialScheduleJob.objects.create(
        mapping=mapping,
        target_date=NIGHT_DAY,
        available_at=at_1402,
        retry_until=at_1402 + timedelta(hours=1),
    )
    leader = leading(at_1402 + timedelta(minutes=1))
    assert leader is not None
    assert leader.work_id == daily_plan.pk


@pytest.mark.django_db(transaction=True, databases=["default", "auth_cache"])
def test_leading_and_yield_queries_stay_bounded_at_ten_times_scale(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    install_store(monkeypatch)
    _seed_night_fleet(plants=51, history_count=100, at=MIDNIGHT)
    with captured_statements() as small_leading:
        assert leading(MIDNIGHT) is not None
    with captured_statements() as small_yield:
        assert _worker_turn_waiting(MIDNIGHT) is False

    # Add 10x more waiting requirements (5,000+ rows) across 510 feeds.
    MeterRequirement.objects.all().delete()
    MeterPeriod.objects.all().delete()
    MeterCollection.objects.all().delete()
    feeds = MeterCollection.objects.bulk_create(
        [
            MeterCollection(
                source_kind=EpiasSourceKind.REALTIME_GENERATION,
                eic=f"40W{i:012d}B",
                provider_plant_id=50_000 + i,
                opened_at=MIDNIGHT - 90 * DAY,
            )
            for i in range(1, 511)
        ]
    )
    periods = MeterPeriod.objects.bulk_create(
        [
            MeterPeriod(
                collection=feed,
                period_start=YESTERDAY - offset * DAY,
                period_end=YESTERDAY - offset * DAY,
            )
            for feed in feeds
            for offset in range(10)
        ]
    )
    MeterRequirement.objects.bulk_create(
        [
            MeterRequirement(
                period=period,
                check_key="nightly" if idx % 10 < 7 else "initial",
                reason=CheckReason.NIGHTLY if idx % 10 < 7 else CheckReason.INITIAL,
                background=idx % 10 >= 7,
                scheduled_for=MIDNIGHT,
                available_at=MIDNIGHT,
                retry_until=_ist(NIGHT_DAY, "08:55") if idx % 10 == 0 else None,
            )
            for idx, period in enumerate(periods)
        ]
    )
    assert MeterRequirement.objects.count() == 5100

    with captured_statements() as large_leading:
        assert leading(MIDNIGHT) is not None
    with captured_statements() as large_yield:
        assert _worker_turn_waiting(MIDNIGHT) is False

    assert len(large_leading) == len(small_leading)
    assert len(large_yield) == len(small_yield) == 1


def test_price_and_batch_edge_cases_never_spin_or_cross_morning_protection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pyracast.metering import period_store
    from pyracast.metering.market_priority import candidate_for
    from pyracast.method_forecasts.background_admission import CycleAdmission
    from pyracast.plants.models import PlantConfiguration

    seed_balancing_history(YESTERDAY - DAY)
    # deliver_meter_period is a no-op without a meter store.
    monkeypatch.setattr(period_store, "store", None)
    acquisition.deliver_meter_period(1, now=MIDNIGHT)

    install_store(monkeypatch)
    connected(monkeypatch)
    replace_rows(PlantConfiguration.objects, production_start=YESTERDAY)

    # Low-allowance pause pauses leading() directly as well as reserve().
    MarketAccount.objects.update_or_create(
        pk=1, defaults={"history_paused_until": MIDNIGHT + timedelta(seconds=30)}
    )
    assert leading(MIDNIGHT) is None
    MarketAccount.objects.filter(pk=1).update(history_paused_until=None)

    # CycleAdmission caches live_work_open=False so market=False reuses it.
    admission = CycleAdmission(MIDNIGHT)
    assert admission.live_work_open(MIDNIGHT) is False
    assert admission.live_priority(MIDNIGHT, market=False) is False

    # Missing today day-ahead after 20:00 gets a future deadline (not past 20:00).
    at_2030 = _ist(NIGHT_DAY, "20:30")
    _install_clock(monkeypatch, _SimClock(at_2030))
    watch_market_prices(at_2030)
    da_feed = MarketPriceFeed.objects.get(series=PriceSeries.DAY_AHEAD)
    smf_feed = MarketPriceFeed.objects.get(series=PriceSeries.SYSTEM_MARGINAL)
    da_cand = candidate_for(PRICE, da_feed.pk, at_2030)
    assert da_cand is not None
    assert da_cand.due_at > at_2030

    # A price reserved before 08:25 yields when claimed during 08:30-09:20 morning protection.
    assert candidate_for(PRICE, da_feed.pk, _ist(NIGHT_DAY, "08:45")) is None

    # Earlier day-ahead history finishing after 20:00 while tomorrow is unpublished wakes at 00:00.
    def answer(request: httpx.Request) -> httpx.Response:
        if str(request.url) == AUTH_URL:
            return httpx.Response(201, text=TICKET)
        body = json.loads(request.content)
        url = str(request.url)
        if url == f"{DAY_AHEAD_URL}/mcp":
            rows = price_rows(body, published_through=NIGHT_DAY)
            return httpx.Response(200, json={"items": rows, "statistic": {"priceAvg": 1}})
        if url == f"{BALANCING_URL}/system-marginal-price":
            rows = marginal_price_rows(body, published_through=YESTERDAY)
            return httpx.Response(
                200, json={"items": rows, "page": None, "statistics": {"smpAvg": 1}}
            )
        rows = direction_rows(body, published_through=YESTERDAY)
        return httpx.Response(200, json={"items": rows, "page": None})

    client = EpiasClient(
        httpx.Client(transport=httpx.MockTransport(answer)),
        username=USERNAME,
        password=PASSWORD,
    )
    assert reserve(at_2030) == (PRICE, da_feed.pk)
    assert collect_market_price(da_feed.pk, now=at_2030, client=client) is True
    da_feed.refresh_from_db()
    assert da_feed.available_at == _ist(NIGHT_DAY + DAY, "00:00")

    # Caught-up SMF whose available_at <= now outside PRICE_HOURS (e.g. crash before _finish)
    # advances available_at to the next publication instead of spinning and starving meter history.
    assert reserve(at_2030) == (PRICE, smf_feed.pk)
    assert collect_market_price(smf_feed.pk, now=at_2030, client=client) is True
    MeterCollection.objects.update(last_served_at=at_2030 + timedelta(seconds=1))
    MarketPriceFeed.objects.filter(pk=smf_feed.pk).update(available_at=at_2030)
    assert reserve(at_2030) == (PRICE, smf_feed.pk)
    assert collect_market_price(smf_feed.pk, now=at_2030, client=client) is False
    smf_feed.refresh_from_db()
    assert smf_feed.available_at > at_2030
    next_turn = reserve(at_2030)
    assert next_turn is not None
    assert next_turn[0] == METER


def test_paginated_settlement_gets_fresh_budget_and_unsent_deadline_releases_immediately(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    install_store(monkeypatch)
    clock = _SimClock(MIDNIGHT)
    _install_clock(monkeypatch, clock)

    rt_feed = MeterCollection.objects.create(
        source_kind=EpiasSourceKind.REALTIME_GENERATION,
        eic="40W000000000091A",
        provider_plant_id=91,
        opened_at=MIDNIGHT - 90 * DAY,
    )
    st_feed = MeterCollection.objects.create(
        source_kind=EpiasSourceKind.SETTLEMENT_INJECTION,
        eic="40W000000000091A",
        provider_plant_id=10_091,
        opened_at=MIDNIGHT - 90 * DAY,
    )
    first_piece = MeterRequirement.objects.create(
        period=MeterPeriod.objects.create(
            collection=rt_feed, period_start=YESTERDAY, period_end=YESTERDAY
        ),
        check_key=f"nightly:{NIGHT_DAY.isoformat()}",
        reason=CheckReason.NIGHTLY,
        background=False,
        scheduled_for=MIDNIGHT,
        available_at=MIDNIGHT,
        retry_until=_ist(NIGHT_DAY, "08:55"),
    )
    repair = MeterRequirement.objects.create(
        period=MeterPeriod.objects.create(
            collection=st_feed,
            period_start=date(2026, 10, 1),
            period_end=date(2026, 10, 31),
        ),
        check_key="repair:2026-10",
        reason=CheckReason.REPAIR,
        background=False,
        scheduled_for=MIDNIGHT,
        available_at=MIDNIGHT,
    )

    page_calls: list[int] = []

    def answer(request: httpx.Request) -> httpx.Response:
        if str(request.url) == AUTH_URL:
            return httpx.Response(201, text=TICKET)
        body = json.loads(request.content)
        if "powerplantId" in body:
            clock.advance(10.0)
            number = body["page"]["number"]
            size = body["page"]["size"]
            page_calls.append(number)
            rows = _meter_rows(body)
            return httpx.Response(
                200,
                json={
                    "items": rows[(number - 1) * size : number * size],
                    "page": {"number": number, "size": size, "total": len(rows)},
                },
                headers=STATED_ALLOWANCE,
            )
        clock.advance(30.0)
        rows = _meter_rows(body)
        return httpx.Response(
            200,
            json={
                "items": rows,
                "page": {"number": 1, "size": body["page"]["size"], "total": len(rows)},
            },
            headers=STATED_ALLOWANCE,
        )

    client = EpiasClient(
        httpx.Client(transport=httpx.MockTransport(answer)),
        username=USERNAME,
        password=PASSWORD,
    )
    monkeypatch.setattr(acquisition, "get_epias_client", lambda: client)

    # Piece 1 uses 30 s; batch stops before claiming paginated repair so repair gets a fresh budget.
    assert reserve(clock.now) == (METER, first_piece.pk)
    acquisition.deliver_meter_period(first_piece.pk)
    first_piece.refresh_from_db()
    repair.refresh_from_db()
    assert (first_piece.status, repair.status, repair.attempts) == ("completed", "pending", 0)
    assert page_calls == []

    # Fresh actor budget completes all 8 ten-second pages (80 s < 100 s) in 1 attempt!
    assert reserve(clock.now) == (METER, repair.pk)
    acquisition.deliver_meter_period(repair.pk)
    repair.refresh_from_db()
    assert (repair.status, repair.attempts, len(page_calls)) == ("completed", 1, 8)

    # Four 26 s pieces reach 104 s >= LAST_REQUEST_START, so _next_meter_period stops before #5.
    slow_reqs = [
        MeterRequirement.objects.create(
            period=MeterPeriod.objects.create(
                collection=rt_feed,
                period_start=YESTERDAY - offset * DAY,
                period_end=YESTERDAY - offset * DAY,
            ),
            check_key=f"slow{offset}:{NIGHT_DAY.isoformat()}",
            reason=CheckReason.NIGHTLY,
            background=False,
            scheduled_for=MIDNIGHT,
            available_at=MIDNIGHT,
        )
        for offset in range(3, 8)
    ]
    started_at = clock.now

    def slow_answer(request: httpx.Request) -> httpx.Response:
        if str(request.url) == AUTH_URL:
            return httpx.Response(201, text=TICKET)
        clock.advance(26.0)
        body = json.loads(request.content)
        rows = _meter_rows(body)
        return httpx.Response(
            200,
            json={
                "items": rows,
                "page": {"number": 1, "size": body["page"]["size"], "total": len(rows)},
            },
            headers=STATED_ALLOWANCE,
        )

    slow_client = EpiasClient(
        httpx.Client(transport=httpx.MockTransport(slow_answer)),
        username=USERNAME,
        password=PASSWORD,
    )
    with monkeypatch.context() as slow_patch:
        slow_patch.setattr(acquisition, "get_epias_client", lambda: slow_client)
        assert reserve(clock.now) == (METER, slow_reqs[0].pk)
        acquisition.deliver_meter_period(slow_reqs[0].pk)
    statuses = [
        MeterRequirement.objects.values_list("status", flat=True).get(pk=r.pk) for r in slow_reqs
    ]
    assert statuses == ["completed", "completed", "completed", "completed", "pending"]
    assert (clock.now - started_at).total_seconds() >= 100.0
    slow_reqs[-1].delete()

    # At 08:55:40 with retry_until 09:00:00, a batch deadline crossed between claim and arm
    # releases unsent work immediately (pending, 0 attempts) instead of permanently failing it.
    at_085540 = _ist(NIGHT_DAY, "08:55:40")
    clock.now = at_085540
    nightly = MeterRequirement.objects.create(
        period=MeterPeriod.objects.create(
            collection=rt_feed,
            period_start=YESTERDAY - DAY,
            period_end=YESTERDAY - DAY,
        ),
        check_key=f"nightly:{NIGHT_DAY.isoformat()}",
        reason=CheckReason.NIGHTLY,
        background=False,
        scheduled_for=MIDNIGHT,
        available_at=MIDNIGHT,
        retry_until=_ist(NIGHT_DAY, "09:00:00"),
    )
    original_claim = acquisition.claim_requirement

    def expire_after_claim(*args: object, **kwargs: object) -> acquisition.Claim | None:
        claimed = original_claim(*args, **kwargs)  # type: ignore[arg-type]
        if claimed is not None:
            clock.advance(200.0)
        return claimed

    monkeypatch.setattr(acquisition, "claim_requirement", expire_after_claim)
    assert reserve(clock.now) == (METER, nightly.pk)
    assert acquisition.acquire_meter_period(nightly.pk, now=at_085540) is False
    nightly.refresh_from_db()
    assert (nightly.status, nightly.attempts) == ("pending", 0)
    assert nightly.retry_until is not None
    assert nightly.available_at < nightly.retry_until


def test_foreground_projection_precedes_history_in_queue_and_mid_batch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from dramatiq import Message
    from dramatiq.brokers.stub import StubBroker

    from pyracast.metering.models import EpiasCollectionJob
    from pyracast.metering.scheduler import enqueue_due_epias_jobs
    from pyracast.method_forecasts.retrospective_throttle import foreground_projection_ready
    from pyracast.orchestration.dispatcher import _publish_market
    from pyracast.orchestration.kinds import register_actors
    from tests.support.domain import NOW as DOMAIN_NOW

    install_store(monkeypatch)
    _, _, linked = connected(monkeypatch)
    next_night = datetime(2026, 11, 10, 0, 1, tzinfo=TIMEZONE)
    assert next_night > DOMAIN_NOW
    clock = _SimClock(next_night)
    _install_clock(monkeypatch, clock)

    enqueued = enqueue_due_epias_jobs(now=next_night)
    yesterday_job = EpiasCollectionJob.objects.get(
        pk__in=enqueued, connection=linked, target_date=date(2026, 11, 9)
    )
    assert yesterday_job.requirement_id is not None
    yesterday_req = MeterRequirement.objects.get(pk=yesterday_job.requirement_id)
    from tests.support.job_states import seed_completed_meter_history

    # Leave only yesterday's foreground requirement plus background history pending, and seed 20
    # completed background projections with prior snapshots so the >20 fast-path is also covered.
    seed_completed_meter_history(
        MeterRequirement.objects.filter(background=False).exclude(pk=yesterday_req.pk),
        now=next_night,
    )
    seeded_bg = list(
        MeterRequirement.objects.filter(background=True, status="pending").order_by("pk")[:20]
    )
    seed_completed_meter_history(seeded_bg, now=next_night)
    from pyracast.metering.models import EpiasSnapshot

    EpiasSnapshot.objects.bulk_create(
        [
            EpiasSnapshot(
                connection=linked,
                configuration=job.configuration,
                job=job,
                attempt=1,
                source_kind=job.source_kind,
                target_date=job.target_date,
                collected_at=next_night - DAY,
                available_at=next_night - DAY,
                complete=True,
                readings=[],
                raw_payload={},
            )
            for job in EpiasCollectionJob.objects.filter(
                connection=linked, requirement_id__in=[r.pk for r in seeded_bg]
            )
        ]
    )
    hist_1, hist_2 = list(
        MeterRequirement.objects.filter(background=True, status="pending").order_by("pk")[:2]
    )

    def answer(request: httpx.Request) -> httpx.Response:
        if str(request.url) == AUTH_URL:
            return httpx.Response(201, text=TICKET)
        body = json.loads(request.content)
        rows = _meter_rows(body)
        return httpx.Response(
            200,
            json={
                "items": rows,
                "page": {"number": 1, "size": body["page"]["size"], "total": len(rows)},
            },
            headers=STATED_ALLOWANCE,
        )

    client = EpiasClient(
        httpx.Client(transport=httpx.MockTransport(answer)),
        username=USERNAME,
        password=PASSWORD,
    )
    monkeypatch.setattr(acquisition, "get_epias_client", lambda: client)

    # Yesterday completes and publishes a ready foreground projection; batch yields before history!
    assert reserve(clock.now) == (METER, yesterday_req.pk)
    acquisition.deliver_meter_period(yesterday_req.pk, yield_history=foreground_projection_ready)
    yesterday_req.refresh_from_db()
    hist_1.refresh_from_db()
    assert yesterday_req.status == "completed"
    assert foreground_projection_ready(clock.now) is True
    assert hist_1.status == "pending"
    assert hist_2.status == "pending"

    # _publish_market queues collect_epias before acquire_meter_period so totals update first.
    broker = StubBroker()
    actors = register_actors(broker)
    assert _publish_market(actors, clock.now) >= 2
    queued = [Message.decode(raw).actor_name for raw in broker.queues["epias"].queue]
    assert queued[0] == "collect_epias"
    assert METER in queued[1:]


def test_dispatched_outage_judgement_yields_batch_until_delivered(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pyracast.method_forecasts.stop_judgement_runtime import (
        _claim as claim_stop_judgement,
    )
    from pyracast.method_forecasts.stop_judgement_runtime import dispatch_stop_judgements

    install_store(monkeypatch)
    at_0100 = _ist(NIGHT_DAY, "01:00")
    _, plant = make_plant(monkeypatch)
    clock = _SimClock(at_0100)
    _install_clock(monkeypatch, clock)

    feed = MeterCollection.objects.create(
        source_kind=EpiasSourceKind.REALTIME_GENERATION,
        eic="40W000000000092A",
        provider_plant_id=92,
        opened_at=at_0100 - 90 * DAY,
    )
    pieces = [
        MeterRequirement.objects.create(
            period=MeterPeriod.objects.create(
                collection=feed,
                period_start=YESTERDAY - offset * DAY,
                period_end=YESTERDAY - offset * DAY,
            ),
            check_key=f"nightly:{NIGHT_DAY.isoformat()}",
            reason=CheckReason.NIGHTLY,
            background=False,
            scheduled_for=at_0100,
            available_at=at_0100,
        )
        for offset in range(5)
    ]

    judge_actor = MagicMock()
    judge_actor.queue_name = "outages"
    judge_actor.broker.get_declared_queues.return_value = set()

    def answer(request: httpx.Request) -> httpx.Response:
        if str(request.url) == AUTH_URL:
            return httpx.Response(201, text=TICKET)
        if plant.stop_judgement_dispatched_at is None:
            Plant.objects.filter(pk=plant.pk).update(
                stops_unjudged_since=at_0100 - DAY,
                stop_judgement_due_at=at_0100,
            )
            monkeypatch.setattr(
                "pyracast.method_forecasts.stop_judgement_runtime.queue_full", lambda *_: False
            )
            assert dispatch_stop_judgements(judge_actor, now=clock.now) == 1
            plant.refresh_from_db()
            # Dispatcher moved stop_judgement_due_at 5 min forward, yet batch must still see it!
            assert plant.stop_judgement_due_at is not None
            assert plant.stop_judgement_due_at > clock.now
        clock.advance(5.0)
        body = json.loads(request.content)
        rows = _meter_rows(body)
        return httpx.Response(
            200,
            json={
                "items": rows,
                "page": {"number": 1, "size": body["page"]["size"], "total": len(rows)},
            },
            headers=STATED_ALLOWANCE,
        )

    client = EpiasClient(
        httpx.Client(transport=httpx.MockTransport(answer)),
        username=USERNAME,
        password=PASSWORD,
    )
    monkeypatch.setattr(acquisition, "get_epias_client", lambda: client)

    assert reserve(clock.now) == (METER, pieces[0].pk)
    acquisition.deliver_meter_period(pieces[0].pk, yield_turn=_worker_turn_waiting)
    statuses = [MeterRequirement.objects.get(pk=p.pk).status for p in pieces]
    assert statuses == ["completed", "pending", "pending", "pending", "pending"]
    assert _worker_turn_waiting(clock.now) is True

    # Once deliver_stop_judgement claims the plant, the dispatch mark clears and batch can resume.
    assert claim_stop_judgement(plant.pk, clock.now) is not None
    plant.refresh_from_db()
    assert plant.stop_judgement_dispatched_at is None
    assert _worker_turn_waiting(clock.now) is False


def test_missing_allowance_headers_fall_back_to_single_piece_and_pagination_stops_at_remaining_nine(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    install_store(monkeypatch)
    clock = _SimClock(MIDNIGHT)
    _install_clock(monkeypatch, clock)

    rt_feed = MeterCollection.objects.create(
        source_kind=EpiasSourceKind.REALTIME_GENERATION,
        eic="40W000000000093A",
        provider_plant_id=93,
        opened_at=MIDNIGHT - 90 * DAY,
    )
    st_feed = MeterCollection.objects.create(
        source_kind=EpiasSourceKind.SETTLEMENT_INJECTION,
        eic="40W000000000093A",
        provider_plant_id=10_093,
        opened_at=MIDNIGHT - 90 * DAY,
    )
    fast_pieces = [
        MeterRequirement.objects.create(
            period=MeterPeriod.objects.create(
                collection=rt_feed,
                period_start=YESTERDAY - offset * DAY,
                period_end=YESTERDAY - offset * DAY,
            ),
            check_key=f"nightly:{NIGHT_DAY.isoformat()}",
            reason=CheckReason.NIGHTLY,
            background=False,
            scheduled_for=MIDNIGHT,
            available_at=MIDNIGHT,
        )
        for offset in range(5)
    ]

    # Without usable RateLimit-* headers, deliver_meter_period stops after 1 piece (bounded ticks).
    def no_headers_answer(request: httpx.Request) -> httpx.Response:
        if str(request.url) == AUTH_URL:
            return httpx.Response(201, text=TICKET)
        clock.advance(0.5)
        body = json.loads(request.content)
        rows = _meter_rows(body)
        return httpx.Response(
            200,
            json={
                "items": rows,
                "page": {"number": 1, "size": body["page"]["size"], "total": len(rows)},
            },
        )

    client_no_hdr = EpiasClient(
        httpx.Client(transport=httpx.MockTransport(no_headers_answer)),
        username=USERNAME,
        password=PASSWORD,
    )
    monkeypatch.setattr(acquisition, "get_epias_client", lambda: client_no_hdr)
    assert reserve(clock.now) == (METER, fast_pieces[0].pk)
    acquisition.deliver_meter_period(fast_pieces[0].pk)
    assert [MeterRequirement.objects.get(pk=p.pk).status for p in fast_pieces] == [
        "completed",
        "pending",
        "pending",
        "pending",
        "pending",
    ]

    # Paginated settlement repair receiving remaining=9 on page 1 sends ZERO additional pages!
    MeterRequirement.objects.filter(pk__in=[p.pk for p in fast_pieces[1:]]).delete()
    repair = MeterRequirement.objects.create(
        period=MeterPeriod.objects.create(
            collection=st_feed,
            period_start=date(2026, 10, 1),
            period_end=date(2026, 10, 31),
        ),
        check_key="repair:2026-10",
        reason=CheckReason.REPAIR,
        background=False,
        scheduled_for=clock.now,
        available_at=clock.now,
    )
    pages_sent = 0

    def low_allowance_page(request: httpx.Request) -> httpx.Response:
        nonlocal pages_sent
        if str(request.url) == AUTH_URL:
            return httpx.Response(201, text=TICKET)
        pages_sent += 1
        body = json.loads(request.content)
        number = body["page"]["number"]
        size = body["page"]["size"]
        rows = _meter_rows(body)
        return httpx.Response(
            200,
            json={
                "items": rows[(number - 1) * size : number * size],
                "page": {"number": number, "size": size, "total": len(rows)},
            },
            headers={
                "RateLimit-Limit": "60;w=60",
                "RateLimit-Remaining": "9",
                "RateLimit-Reset": "45",
            },
        )

    client_low = EpiasClient(
        httpx.Client(transport=httpx.MockTransport(low_allowance_page)),
        username=USERNAME,
        password=PASSWORD,
    )
    monkeypatch.setattr(acquisition, "get_epias_client", lambda: client_low)
    assert reserve(clock.now) == (METER, repair.pk)
    assert acquisition.acquire_meter_period(repair.pk, now=clock.now) is False
    assert pages_sent == 1
    repair.refresh_from_db()
    assert repair.status == "pending"
    assert repair.attempts == 0
    assert repair.available_at == clock.now

    # Once the minute resets, the requirement resumes cleanly with full allowance.
    clock.advance(47.0)

    def full_allowance_page(request: httpx.Request) -> httpx.Response:
        if str(request.url) == AUTH_URL:
            return httpx.Response(201, text=TICKET)
        body = json.loads(request.content)
        number = body["page"]["number"]
        size = body["page"]["size"]
        rows = _meter_rows(body)
        return httpx.Response(
            200,
            json={
                "items": rows[(number - 1) * size : number * size],
                "page": {"number": number, "size": size, "total": len(rows)},
            },
            headers=STATED_ALLOWANCE,
        )

    client_full = EpiasClient(
        httpx.Client(transport=httpx.MockTransport(full_allowance_page)),
        username=USERNAME,
        password=PASSWORD,
    )
    monkeypatch.setattr(acquisition, "get_epias_client", lambda: client_full)
    assert reserve(clock.now) == (METER, repair.pk)
    assert acquisition.acquire_meter_period(repair.pk, now=clock.now) is True
    repair.refresh_from_db()
    assert repair.status == "completed"
    assert repair.attempts == 1


@pytest.mark.django_db(transaction=True, databases=["default", "auth_cache"])
def test_recovery_sweep_does_not_probe_each_empty_feed() -> None:
    from pyracast.metering.scheduler import enqueue_due_epias_jobs

    _seed_night_fleet(plants=100, history_count=0)
    enqueue_due_epias_jobs(now=MIDNIGHT)
    with captured_statements() as queries:
        assert enqueue_due_epias_jobs(now=MIDNIGHT + timedelta(minutes=1)) == []
    assert len(queries) <= 12
