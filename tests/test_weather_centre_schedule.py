"""PostgreSQL proofs for learnt weather-centre cadence, waits, concurrency and mail safety."""

import math
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, date, datetime, timedelta
from threading import Barrier, Event, Thread
from time import monotonic
from unittest.mock import MagicMock

import httpx
import numpy as np
import pytest
from django.conf import LazySettings
from django.db import close_old_connections, connections, transaction
from django.utils import timezone
from pytest_django import DjangoAssertNumQueries

from pyracast.accounts.models import Tenant
from pyracast.hosted_weather.contracts import CONTRACT_VERSION, contract_sha256
from pyracast.hosted_weather.models import (
    AttemptStatus,
    HostedRun,
    HostedRunAvailability,
    HostedRunEvidence,
    WeatherFeed,
    WeatherFeedStatus,
    WeatherHistoryStop,
    WeatherPointSpend,
    WeatherReceipt,
    WeatherService,
)
from pyracast.hosted_weather.points import coordinate_decimal
from pyracast.method_forecasts import weather_history_delivery
from pyracast.method_forecasts.weather_feeds import ensure_weather_feed
from pyracast.notifications.jobs import process_notification
from pyracast.notifications.models import NotificationDelivery
from pyracast.notifications.scheduler import enqueue_due
from pyracast.openmeteo.access import Mode
from pyracast.openmeteo.client import OpenMeteoError, open_client
from pyracast.openmeteo.public_store.child import NOT_READY, point_answer
from pyracast.openmeteo.public_store.objects import Limits, StoreObjects
from pyracast.weather_centres import collection, point_history, reads, schedule
from pyracast.weather_centres.models import CentreRun, CentreRunState, WeatherNextBox
from pyracast.weather_centres.reading import order, paid_clouds, roads, weathernext
from pyracast.weather_centres.reading.child import ReadRun
from pyracast.weather_centres.reading.weathernext_files import BAD_INIT_TIME
from pyracast.weather_centres.runs import (
    FIRST_WEATHERNEXT_DAY,
    HOSTED_MODELS,
    Road,
    Run,
    Source,
    aifs_runs,
    bid_run,
    cloud_run,
    ensemble_run,
    evening_run,
    gfs_evening_run,
    icon_run,
    ifs_runs,
    last_use,
    later_runs,
    morning_run,
    weathernext_runs,
)
from pyracast.weather_centres.state import claim_try, parse_road_waits
from pyracast.weather_centres.values import packed
from tests.support.centre_weather import keep
from tests.support.domain import make_system
from tests.support.notifications import confirmed_save
from tests.support.refused_tables import application_role as application_role
from tests.support.refused_tables import locked, revoked
from tests.support.shared_correction import SITE
from tests.support.weather_centres import (
    ENSEMBLE_RUN,
    CentreStores,
    deliver,
    live_plant,
    live_point_feed,
    opened,
)
from tests.support.weather_loads import weather_feed
from tests.support.weathernext import WeatherNextService, note_of, serve

pytestmark = pytest.mark.django_db(transaction=True)


@pytest.fixture(autouse=True)
def silent_weather_centres(monkeypatch: pytest.MonkeyPatch) -> None:
    """Override conftest's no-op dispatcher so this module exercises real dispatch; what Met Office
    says of the day before a run's own is asked in `test_weather_centre_collection.py`."""
    monkeypatch.setattr(collection, "_younger_light", lambda *_: [])


DAY = date(2026, 12, 25)
ONE_DAY = timedelta(days=1)
HOUR = timedelta(hours=1)
MINUTE = timedelta(minutes=1)
LAYOUT = {"shape": [1, 1, 2], "per_unit": 16}


def _answer(run: Run, *, published_at: datetime, seen_at: datetime) -> ReadRun:
    return ReadRun(
        published_at=published_at,
        first_seen_at=seen_at,
        downloaded_bytes=1_000_000,
        layout=LAYOUT,
        content=packed(np.array([100.0, 200.0], dtype=np.float64), 16),
    )


def _seed_arrivals(source: Source, days: list[date], delay: timedelta) -> None:
    for target in days:
        run = {
            Source.ENSEMBLE: ensemble_run(target),
            Source.MET_OFFICE: evening_run(target),
            Source.CLOUD_LAYERS: cloud_run(target),
            Source.ICON: icon_run(target),
            Source.WEATHERNEXT: weathernext_runs(target)[0],
        }[source]
        (row,) = keep(SITE, run)
        published = run.starts_at + delay
        CentreRun.objects.filter(pk=row.pk).update(
            published_at=published,
            first_seen_at=published + MINUTE,
            read_at=published + 2 * MINUTE,
        )


def _simulate_run(
    monkeypatch: pytest.MonkeyPatch,
    run: Run,
    *,
    published_at: datetime,
    end: datetime,
) -> tuple[datetime | None, int]:
    """Steps dispatcher + worker minute by minute for one target run and returns (held_at, asks)."""
    asks = 0
    clock = [run.starts_at + timedelta(hours=1, minutes=59)]
    monkeypatch.setattr(timezone, "now", lambda: clock[0])
    monkeypatch.setattr(collection, "_wanted", lambda *_: iter([run]))
    monkeypatch.setattr(point_history, "HISTORY_DAYS", 0)

    def read(
        asked_run: Run,
        road: Road,
        points: list[tuple[float, float]],
        *,
        seconds: float,
        wait: bool = False,
        day: date | None = None,
    ) -> ReadRun:
        nonlocal asks
        if road == Road.AZURE:
            asks += 1
        if clock[0] < published_at:
            raise OpenMeteoError(NOT_READY, retryable=True)
        return _answer(asked_run, published_at=published_at, seen_at=clock[0])

    monkeypatch.setattr(collection, "read_apart", read)
    actor = MagicMock()
    while clock[0] <= end:
        if collection.dispatch_centre_run(actor, now=clock[0]):
            deliver(Run.of_job(actor.send.call_args.args[0]))
            if CentreRun.objects.filter(source=run.source, starts_at=run.starts_at).exists():
                return clock[0], asks
        clock[0] += MINUTE
    return None, asks


def test_source_moving_two_hours_earlier_is_held_within_15_min_then_2_min(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    live_point_feed(38.81, 29.94, "Europe/Istanbul", datetime(2026, 12, 1, tzinfo=UTC))
    usual = timedelta(hours=7)
    earlier = timedelta(hours=5)
    _seed_arrivals(Source.ENSEMBLE, [DAY - back * ONE_DAY for back in range(1, 15)], usual)

    # Day 1 of the shift: arrives 2 hours earlier -> caught by the 15-minute pre-window poll.
    day1 = ensemble_run(DAY)
    pub1 = day1.starts_at + earlier
    held1, _ = _simulate_run(monkeypatch, day1, published_at=pub1, end=pub1 + HOUR)
    assert held1 is not None
    assert timedelta(0) <= held1 - pub1 <= timedelta(minutes=15)

    # Day 2 after the shift: habit learned the +5 h arrival -> held within 2 minutes.
    day2 = ensemble_run(DAY + ONE_DAY)
    pub2 = day2.starts_at + earlier
    held2, _ = _simulate_run(monkeypatch, day2, published_at=pub2, end=pub2 + HOUR)
    assert held2 is not None
    assert timedelta(0) <= held2 - pub2 <= timedelta(minutes=2)


def test_source_moving_two_and_a_half_hours_later_is_not_given_up(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    live_point_feed(38.81, 29.94, "Europe/Istanbul", datetime(2026, 12, 1, tzinfo=UTC))
    usual = timedelta(hours=7)
    _seed_arrivals(Source.ENSEMBLE, [DAY - back * ONE_DAY for back in range(1, 15)], usual)

    # +2.5 h later stays inside the 3-hour fast window -> held within 2 minutes.
    day1 = ensemble_run(DAY)
    pub1 = day1.starts_at + timedelta(hours=9, minutes=30)
    held1, _ = _simulate_run(monkeypatch, day1, published_at=pub1, end=pub1 + HOUR)
    assert held1 is not None
    assert timedelta(0) <= held1 - pub1 <= timedelta(minutes=2)

    # +3.5 h later passes the fast window into the 5-minute tail -> never given up, held <= 5 min.
    day2 = ensemble_run(DAY + ONE_DAY)
    pub2 = day2.starts_at + timedelta(hours=10, minutes=30)
    held2, _ = _simulate_run(monkeypatch, day2, published_at=pub2, end=pub2 + HOUR)
    assert held2 is not None
    assert timedelta(0) <= held2 - pub2 <= timedelta(minutes=5)


def test_broken_backoff_grows_across_restarts_and_never_holds_up_other_runs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    start = datetime(2026, 12, 24, 1, 0, tzinfo=UTC)
    clock = [start]
    monkeypatch.setattr(timezone, "now", lambda: clock[0])
    live_point_feed(38.81, 29.94, "Europe/Istanbul", start)
    broken_run = ensemble_run(DAY)
    healthy_run = evening_run(DAY)
    monkeypatch.setattr(collection, "_wanted", lambda *_: iter([broken_run, healthy_run]))
    monkeypatch.setattr(point_history, "HISTORY_DAYS", 0)

    def read(
        run: Run,
        road: Road,
        points: list[tuple[float, float]],
        *,
        seconds: float,
        wait: bool = False,
        day: date | None = None,
    ) -> ReadRun:
        if run == broken_run:
            raise OpenMeteoError("provider_request_failed", retryable=True)
        return _answer(run, published_at=clock[0] - MINUTE, seen_at=clock[0])

    monkeypatch.setattr(collection, "read_apart", read)
    expected_waits = [1, 2, 4, 8, 15, 15]
    for step, minutes in enumerate(expected_waits, 1):
        deliver(broken_run)
        # Simulate process restart by closing DB connections.
        close_old_connections()
        state = CentreRunState.objects.get(source=broken_run.source, starts_at=broken_run.starts_at)
        assert state.broken_answers == step
        assert state.next_ask_at == clock[0] + timedelta(minutes=minutes)
        if step == 1:
            # The broken run waits while the healthy run dispatches and completes immediately.
            actor = MagicMock()
            assert collection.dispatch_centre_run(actor, now=clock[0]) == 1
            assert Run.of_job(actor.send.call_args.args[0]) == healthy_run
            deliver(healthy_run)
            assert CentreRun.objects.filter(
                source=healthy_run.source, starts_at=healthy_run.starts_at
            ).exists()
        # Asking one second before backoff ends does nothing.
        clock[0] = state.next_ask_at - timedelta(seconds=1)
        assert collection.dispatch_centre_run(MagicMock(), now=clock[0]) == 0
        clock[0] = state.next_ask_at

    # A clean NOT_READY resets broken_answers to 0.
    monkeypatch.setattr(
        collection,
        "read_apart",
        MagicMock(side_effect=OpenMeteoError(NOT_READY, retryable=True)),
    )
    deliver(broken_run)
    state = CentreRunState.objects.get(source=broken_run.source, starts_at=broken_run.starts_at)
    assert state.broken_answers == 0


def test_worker_killed_twice_grows_wait_in_table_without_holding_up_others(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    start = datetime(2026, 12, 24, 1, 0, tzinfo=UTC)
    clock = [start]
    monkeypatch.setattr(timezone, "now", lambda: clock[0])
    live_point_feed(38.81, 29.94, "Europe/Istanbul", start)
    run = ensemble_run(DAY)
    monkeypatch.setattr(collection, "read_apart", MagicMock(side_effect=SystemExit))

    with pytest.raises(SystemExit):
        deliver(run)
    state1 = CentreRunState.objects.get(source=run.source, starts_at=run.starts_at)
    assert (state1.broken_answers, state1.next_ask_at) == (1, start + MINUTE)

    clock[0] = start + MINUTE
    with pytest.raises(SystemExit):
        deliver(run)
    state2 = CentreRunState.objects.get(source=run.source, starts_at=run.starts_at)
    assert (state2.broken_answers, state2.next_ask_at) == (2, start + 3 * MINUTE)


@pytest.mark.parametrize("status", [429, 503])
def test_http_429_and_503_retry_after_is_kept_by_run_and_road_across_restarts(
    monkeypatch: pytest.MonkeyPatch, status: int
) -> None:
    start = datetime(2026, 12, 24, 1, 0, tzinfo=UTC)
    clock = [start]
    monkeypatch.setattr(timezone, "now", lambda: clock[0])
    live_point_feed(38.81, 29.94, "Europe/Istanbul", start)
    run = ensemble_run(DAY)
    asked: list[tuple[datetime, Road]] = []

    def read(
        asked_run: Run,
        road: Road,
        points: list[tuple[float, float]],
        *,
        seconds: float,
        wait: bool = False,
        day: date | None = None,
    ) -> ReadRun:
        asked.append((clock[0], road))
        if road == Road.AZURE:
            raise OpenMeteoError(
                "provider_request_failed",
                retryable=True,
                status_code=status,
                retry_after_seconds=600,
            )
        raise OpenMeteoError(NOT_READY, retryable=True)

    monkeypatch.setattr(collection, "read_apart", read)
    deliver(run)
    close_old_connections()

    state = CentreRunState.objects.get(source=run.source, starts_at=run.starts_at)
    assert state.road_waits == {"azure": (start + timedelta(seconds=600)).isoformat()}
    assert state.next_ask_at == start + MINUTE

    # One minute later: Azure is still paused, while Google and AWS are asked normally.
    clock[0] = start + MINUTE
    deliver(run)
    assert [road for at, road in asked if at == start] == [Road.AZURE, Road.GOOGLE, Road.AWS]
    assert [road for at, road in asked if at == start + MINUTE] == [Road.GOOGLE, Road.AWS]

    # Single-road source (Clouds): 429/503 pauses the run itself for the provider's Retry-After.
    clouds = cloud_run(DAY)
    monkeypatch.setattr(
        collection,
        "read_apart",
        MagicMock(
            side_effect=OpenMeteoError(
                "provider_request_failed",
                retryable=True,
                status_code=status,
                retry_after_seconds=300,
            )
        ),
    )
    deliver(clouds)
    cloud_state = CentreRunState.objects.get(source=clouds.source, starts_at=clouds.starts_at)
    assert cloud_state.next_ask_at == clock[0] + timedelta(seconds=300)
    assert cloud_state.road_waits == {"aws": (clock[0] + timedelta(seconds=300)).isoformat()}


def test_store_and_child_process_preserve_retry_after_on_429_and_503(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stores = CentreStores()

    def rate_limited(_host: str) -> httpx.Response:
        return httpx.Response(429, headers={"Retry-After": "420"})

    stores.token_answer = rate_limited
    with opened(stores, monkeypatch):
        reply = order.answered(
            {
                "job": ENSEMBLE_RUN.job,
                "road": Road.AZURE.value,
                "points": [],
                "seconds": 20.0,
                "wait": True,
            }
        )
    assert reply == {
        "failure": "provider_request_failed",
        "status_code": 429,
        "retry_after_seconds": 420,
    }
    with pytest.raises(OpenMeteoError) as raised:
        point_answer(reply)
    assert (raised.value.status_code, raised.value.retry_after_seconds) == (429, 420)

    # Blob store 503 with Retry-After passes straight through StoreObjects without tight retry.
    class _Store503(CentreStores):
        def __call__(self, request: httpx.Request) -> httpx.Response:
            if request.url.path.split("/")[1] == "ai4edataeuwest.blob.core.windows.net":
                return httpx.Response(503, headers={"Retry-After": "180"})
            return super().__call__(request)

    with opened(_Store503(), monkeypatch), pytest.raises(OpenMeteoError) as raised2:
        roads.read_run(ENSEMBLE_RUN, Road.AZURE, [], seconds=20)
    assert (raised2.value.status_code, raised2.value.retry_after_seconds) == (503, 180)


def test_two_dispatchers_and_two_workers_at_once_ask_only_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = datetime(2026, 12, 24, 1, 0, tzinfo=UTC)
    monkeypatch.setattr(timezone, "now", lambda: now)
    live_point_feed(38.81, 29.94, "Europe/Istanbul", now)
    run = ensemble_run(DAY)
    monkeypatch.setattr(collection, "_wanted", lambda *_: iter([run]))
    monkeypatch.setattr(point_history, "HISTORY_DAYS", 0)

    # 1. Two concurrent dispatchers racing on PostgreSQL: exactly one sends.
    barrier = Barrier(2, timeout=10)
    dispatched: list[int] = []

    def run_dispatcher() -> None:
        close_old_connections()
        barrier.wait()
        try:
            dispatched.append(collection.dispatch_centre_run(MagicMock(), now=now))
        finally:
            connections.close_all()

    threads = [Thread(target=run_dispatcher), Thread(target=run_dispatcher)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10)
    assert sorted(dispatched) == [0, 1]

    # 2. Two concurrent PostgreSQL connections calling claim_try at the exact same instant:
    # exactly one wins the conditional upsert.
    barrier2 = Barrier(2, timeout=10)
    claims: list[bool] = []

    def run_claim() -> None:
        close_old_connections()
        barrier2.wait()
        try:
            claims.append(claim_try(run, now) is not None)
        finally:
            connections.close_all()

    threads2 = [Thread(target=run_claim), Thread(target=run_claim)]
    for t in threads2:
        t.start()
    for t in threads2:
        t.join(timeout=10)
    assert sorted(claims) == [False, True]

    # 3. Back-to-back deliver_centre_run from two workers: only the first asks the provider.
    CentreRunState.objects.all().delete()
    calls = 0

    def slow_not_ready(*_args: object, **_kwargs: object) -> ReadRun:
        nonlocal calls
        calls += 1
        raise OpenMeteoError(NOT_READY, retryable=True)

    monkeypatch.setattr(collection, "read_apart", slow_not_ready)
    deliver(run)
    calls_after_first = calls
    assert calls_after_first == 3
    deliver(run)
    assert calls == calls_after_first


def test_held_is_judged_from_stored_rows_never_from_state_table(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = datetime(2026, 12, 24, 1, 0, tzinfo=UTC)
    monkeypatch.setattr(timezone, "now", lambda: now)
    live_point_feed(38.81, 29.94, "Europe/Istanbul", now)
    run = ensemble_run(DAY)
    monkeypatch.setattr(collection, "_wanted", lambda *_: iter([run]))
    monkeypatch.setattr(point_history, "HISTORY_DAYS", 0)
    monkeypatch.setattr(
        collection,
        "read_apart",
        lambda *_a, **_kw: _answer(run, published_at=now - MINUTE, seen_at=now),
    )

    deliver(run)
    state = CentreRunState.objects.get(source=run.source, starts_at=run.starts_at)
    assert state.held_at == now
    assert collection.next_run(now) is None

    # Operator withdraws the stored CentreRun row: next_run sees it missing despite state.held_at.
    CentreRun.objects.filter(source=run.source, starts_at=run.starts_at).delete()
    assert collection.next_run(now) == run
    deliver(run)
    assert CentreRun.objects.filter(source=run.source, starts_at=run.starts_at).exists()


def test_first_start_on_thirteen_months_of_rows_asks_nothing_held_and_stays_fast(
    monkeypatch: pytest.MonkeyPatch,
    django_assert_num_queries: DjangoAssertNumQueries,
) -> None:
    now = datetime(2026, 12, 24, 1, 0, tzinfo=UTC)
    monkeypatch.setattr(timezone, "now", lambda: now)
    live_point_feed(38.81, 29.94, "Europe/Istanbul", now - timedelta(days=400))

    # Populate 13 months (~395 days) of stored CentreRun & WeatherNextBox rows with no state rows.
    rows: list[CentreRun] = []
    box_rows: list[WeatherNextBox] = []
    content_bytes = packed(np.array([100.0, 200.0], dtype=np.float64), 16)
    sha = "0" * 64
    today = now.date()
    for back in range(-2, 395):
        day = today - back * ONE_DAY
        dawn, evening = weathernext_runs(day)
        box_rows.append(
            WeatherNextBox(
                starts_at=dawn.starts_at,
                published_at=dawn.starts_at + schedule.FIRST_DELAY[Source.WEATHERNEXT],
                first_seen_at=dawn.starts_at + schedule.FIRST_DELAY[Source.WEATHERNEXT] + MINUTE,
                downloaded_bytes=len(content_bytes),
                content=content_bytes,
            )
        )
        for run in (
            morning_run(day),
            ensemble_run(day),
            evening_run(day),
            cloud_run(day),
            icon_run(day),
            bid_run(day),
            dawn,
            evening,
        ):
            layout: dict[str, object] = (
                {"points": [[38.81, 29.94]]}
                if run.source in (Source.CLOUD_LAYERS, Source.WEATHERNEXT)
                else LAYOUT
            )
            pub = run.starts_at + schedule.FIRST_DELAY[run.source]
            rows.append(
                CentreRun(
                    source=run.source,
                    starts_at=run.starts_at,
                    day=run.day,
                    part=0,
                    road=Road.AWS.value,
                    gap="",
                    published_at=pub,
                    first_seen_at=pub + MINUTE,
                    read_at=pub + 2 * MINUTE,
                    layout=layout,
                    sha256=sha,
                    content=content_bytes,
                )
            )
    # Also cover today/tomorrow renewals for WeatherNext 06Z, 12Z, 18Z, 00Z.
    for run in (
        weathernext_runs(DAY)[0],
        weathernext_runs(DAY)[1],
        bid_run(DAY),
        Run(Source.WEATHERNEXT, datetime(2026, 12, 23, 6, tzinfo=UTC)),
        Run(Source.WEATHERNEXT, datetime(2026, 12, 23, 12, tzinfo=UTC)),
    ):
        pub = run.starts_at + timedelta(hours=7)
        rows.append(
            CentreRun(
                source=run.source,
                starts_at=run.starts_at,
                day=run.day - ONE_DAY,
                part=0,
                road=Road.GOOGLE.value,
                gap="",
                published_at=pub,
                first_seen_at=pub + MINUTE,
                read_at=pub + 2 * MINUTE,
                layout={"points": [[38.81, 29.94]]},
                sha256=sha,
                content=content_bytes,
            )
        )
    CentreRun.objects.bulk_create(rows, ignore_conflicts=True)
    WeatherNextBox.objects.bulk_create(box_rows, ignore_conflicts=True)
    # Also populate 13 months of HostedRun rows including tonight's live hosted 18Z runs.
    lat_dec, lon_dec = coordinate_decimal(38.81), coordinate_decimal(29.94)
    zeros = [0.0] * 72
    full_mask = "f" * 18
    hosted_rows: list[HostedRun] = []
    for back in range(-1, 395):
        day = today - back * ONE_DAY
        for hosted_run in (ifs_runs(day)[0], aifs_runs(day)[0], gfs_evening_run(day)):
            hosted_rows.append(
                HostedRun(
                    latitude=lat_dec,
                    longitude=lon_dec,
                    mode=Mode.PAID.value,
                    model=HOSTED_MODELS[hosted_run.source].value,
                    kind="single_run",
                    first_hour=hosted_run.starts_at,
                    hour_count=72,
                    version=1,
                    cell_latitude=38.81,
                    cell_longitude=29.94,
                    elevation_m=900.0,
                    run_time=hosted_run.starts_at,
                    ghi=zeros,
                    dni=zeros,
                    dhi=zeros,
                    temperature_2m=zeros,
                    wind_speed_10m=zeros,
                    request={},
                    fetched_at=hosted_run.starts_at + timedelta(hours=6),
                    sha256=sha,
                )
            )
    created_hosted = HostedRun.objects.bulk_create(hosted_rows)
    contracts = {
        model.value: contract_sha256(Mode.PAID, model, "single_run")
        for model in HOSTED_MODELS.values()
    }
    HostedRunEvidence.objects.bulk_create(
        [
            HostedRunEvidence(
                run=h,
                contract_version=CONTRACT_VERSION,
                contract_sha256=contracts[h.model],
                contract={},
                domain_evidence={},
                provenance_sha256=sha,
                received_at=h.first_hour + timedelta(hours=6),
                ghi_mask=full_mask,
                dni_mask=full_mask,
                dhi_mask=full_mask,
                temperature_2m_mask=full_mask,
                wind_speed_10m_mask=full_mask,
            )
            for h in created_hosted
        ]
    )
    HostedRunAvailability.objects.bulk_create(
        [
            HostedRunAvailability(run=h, available_at=h.first_hour + timedelta(hours=6))
            for h in created_hosted
        ]
    )
    assert not CentreRunState.objects.exists()

    # Warm query plan once: next_run takes 5 queries (3 + store check + held_named_runs),
    # dispatch takes 7, and stays well under 50 ms.
    assert collection.next_run(now) is None
    seconds: list[float] = []
    for _ in range(3):
        started = monotonic()
        with django_assert_num_queries(5):
            assert collection.next_run(now) is None
        seconds.append(monotonic() - started)
    # The fastest of three: a busy runner slows one measurement, slow code slows all.
    assert min(seconds) < 0.050
    with django_assert_num_queries(7):
        assert collection.dispatch_centre_run(MagicMock(), now=now) == 0

    missing = ensemble_run(today - 300 * ONE_DAY)
    CentreRun.objects.filter(source=missing.source, starts_at=missing.starts_at).delete()
    assert collection.next_run(now) == missing


@pytest.mark.usefixtures("application_role")
def test_daily_mail_never_waits_on_centrerunstate_lock_or_revoke(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    send_at = datetime(2026, 12, 24, 6, 0, tzinfo=UTC)
    monkeypatch.setattr(timezone, "now", lambda: send_at)
    system = make_system(approved=True)
    confirmed_save(
        system.member,
        system.tenant.pk,
        system.region.pk,
        enabled=True,
        recipients=["ops@plant.example"],
        include_workspace_members=False,
        hide_recipients=True,
        language="en",
        now=send_at - ONE_DAY,
    )
    assert Tenant.objects.filter(pk=system.tenant.pk).exists()

    # Hold ACCESS EXCLUSIVE lock on weather_centres_centrerunstate from a second connection.
    with locked("weather_centres_centrerunstate"):
        queued = enqueue_due(send_at)
        assert queued
        delivery = NotificationDelivery.objects.get(pk=queued[-1])
        process_notification(delivery.pk, send_at)
        delivery.refresh_from_db()
        assert delivery.status != "pending"

    # Also verify REVOKE on weather_centres_centrerunstate cannot block the mail path.
    next_day = send_at + ONE_DAY
    monkeypatch.setattr(timezone, "now", lambda: next_day)
    with revoked("weather_centres_centrerunstate"):
        queued_next = enqueue_due(next_day)
        assert queued_next
        second = NotificationDelivery.objects.get(pk=queued_next[-1])
        process_notification(second.pk, next_day)
        second.refresh_from_db()
        assert second.status != "pending"


def test_schedule_state_and_silence_edge_cases() -> None:
    run = ensemble_run(DAY)
    habit = schedule.habit_of(Source.ENSEMBLE, [timedelta(hours=7)] * 14)
    assert schedule.next_ask_at(run, run.starts_at + timedelta(hours=1), habit) == (
        run.starts_at + schedule.ASK_FROM
    )

    wn_run = weathernext_runs(DAY)[0]
    wn_habit = schedule.habit_of(Source.WEATHERNEXT, [timedelta(hours=6, minutes=30)] * 14)
    assert schedule.reserve_from(wn_run, wn_habit) == wn_run.starts_at + timedelta(
        hours=7, minutes=30
    )

    now = datetime(2026, 12, 24, 5, 0, tzinfo=UTC)
    parsed = parse_road_waits(
        {
            Road.AZURE.value: (now - MINUTE).isoformat(),
            Road.AWS.value: (now + 5 * MINUTE).isoformat(),
        },
        now,
    )
    assert parsed == {Road.AWS: now + 5 * MINUTE}

    assert reads.habits_by_cycle(()) == {}
    bad_icon = icon_run(DAY - ONE_DAY)
    CentreRun.objects.create(
        source=bad_icon.source,
        starts_at=bad_icon.starts_at,
        day=bad_icon.day,
        part=0,
        road=Road.DWD.value,
        gap="",
        published_at=bad_icon.starts_at - MINUTE,
        first_seen_at=bad_icon.starts_at,
        read_at=bad_icon.starts_at,
        layout={},
        sha256="0" * 64,
        content=b"x",
    )
    assert (Source.ICON, 0) not in reads.habits_by_cycle([Source.ICON])
    assert not reads.newest_arrived_runs([Source.ICON]).filter(reads.silent_condition(now, ()))
    assert not reads.newest_arrived_runs([Source.ICON]).filter(
        reads.silent_condition(now, [Source.ICON])
    )


def test_road_waits_and_dispatch_contention_edge_cases(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = datetime(2026, 12, 24, 1, 0, tzinfo=UTC)
    monkeypatch.setattr(timezone, "now", lambda: now)
    live_point_feed(38.81, 29.94, "Europe/Istanbul", now)
    monkeypatch.setattr(point_history, "HISTORY_DAYS", 0)

    # 1. 503 without Retry-After uses broken_wait for that road.
    run = ensemble_run(DAY)
    monkeypatch.setattr(collection, "_wanted", lambda *_: iter([run]))
    monkeypatch.setattr(
        collection,
        "read_apart",
        lambda *_a, **_kw: (_ for _ in ()).throw(
            OpenMeteoError("provider_request_failed", retryable=True, status_code=503)
        ),
    )
    deliver(run)
    state = CentreRunState.objects.get(source=run.source, starts_at=run.starts_at)
    assert state.broken_answers == 1
    assert set(state.road_waits) == {Road.AZURE.value, Road.GOOGLE.value, Road.AWS.value}

    # 2. All roads already paused in road_waits: _read skips I/O without calling read_apart.
    state.next_ask_at = now - MINUTE
    state.save(update_fields=["next_ask_at"])
    called = False

    def fail_if_called(*_a: object, **_kw: object) -> ReadRun:
        nonlocal called
        called = True
        raise AssertionError("paused road must not be called")

    monkeypatch.setattr(collection, "read_apart", fail_if_called)
    deliver(run)
    assert not called

    # 3. Cloud layers skips AWS when paused in road_waits.
    clouds = cloud_run(DAY)
    CentreRunState.objects.create(
        source=clouds.source,
        starts_at=clouds.starts_at,
        next_ask_at=now - MINUTE,
        road_waits={Road.AWS.value: (now + 10 * MINUTE).isoformat()},
    )
    deliver(clouds)
    assert not called

    # 4. WeatherNext: 429 on Google clamps next_ask_at to paid_opens_at when reserve opens sooner;
    #    then once paid opens, a paused Road.PAID skips paid service.
    wn = weathernext_runs(DAY)[0]
    paid_opens = schedule.reserve_from(wn, schedule.habit_of(Source.WEATHERNEXT, ()))
    now = paid_opens - 10 * MINUTE
    monkeypatch.setattr(
        collection,
        "read_apart",
        lambda *_a, **_kw: (_ for _ in ()).throw(
            OpenMeteoError(
                "provider_request_failed",
                retryable=True,
                status_code=429,
                retry_after_seconds=3600,
            )
        ),
    )
    deliver(wn)
    wn_state = CentreRunState.objects.get(source=wn.source, starts_at=wn.starts_at)
    assert wn_state.next_ask_at == paid_opens

    now = paid_opens + MINUTE
    wn_state.next_ask_at = now - MINUTE
    wn_state.road_waits = {
        Road.GOOGLE.value: (now + 30 * MINUTE).isoformat(),
        Road.PAID.value: (now + 20 * MINUTE).isoformat(),
    }
    wn_state.save(update_fields=["next_ask_at", "road_waits"])
    monkeypatch.setattr(collection, "read_apart", fail_if_called)
    deliver(wn)
    assert not called

    # 5. Afternoon WeatherNext renewal: contention on claim_try, paused Google road, and
    #    morning protection starting before renewal.
    afternoon = later_runs(DAY)[1]
    now = afternoon.starts_at + timedelta(hours=3)
    CentreRunState.objects.create(
        source=afternoon.source,
        starts_at=afternoon.starts_at,
        next_ask_at=now + 5 * MINUTE,
    )
    deliver(afternoon)
    assert not called

    CentreRunState.objects.filter(source=afternoon.source, starts_at=afternoon.starts_at).update(
        next_ask_at=now - MINUTE,
        road_waits={Road.GOOGLE.value: (now + 10 * MINUTE).isoformat()},
    )
    deliver(afternoon)
    assert not called

    # A queued renewal cannot start in the final Met Office window.
    dawn_today = weathernext_runs(DAY)[0]
    now = datetime(2026, 12, 24, 5, 48, tzinfo=UTC)
    CentreRunState.objects.filter(source=dawn_today.source, starts_at=dawn_today.starts_at).delete()
    WeatherNextBox.objects.create(
        starts_at=dawn_today.starts_at,
        published_at=dawn_today.starts_at + timedelta(hours=7),
        first_seen_at=dawn_today.starts_at + timedelta(hours=7),
        downloaded_bytes=10,
        content=b"x",
    )
    CentreRun.objects.create(
        source=dawn_today.source,
        starts_at=dawn_today.starts_at,
        day=dawn_today.day,
        part=0,
        road=Road.GOOGLE.value,
        gap="",
        published_at=dawn_today.starts_at + timedelta(hours=7),
        first_seen_at=dawn_today.starts_at + timedelta(hours=7),
        read_at=dawn_today.starts_at + timedelta(hours=7),
        layout={"points": [[38.81, 29.94]]},
        sha256="0" * 64,
        content=packed(np.array([100.0, 200.0], dtype=np.float64), 16),
    )
    deliver(dawn_today)
    assert not called

    # 6. Dispatcher moves to the second due run if another dispatcher claimed the first first.
    now = datetime(2026, 12, 24, 1, 0, tzinfo=UTC)
    monkeypatch.setattr(timezone, "now", lambda: now)
    first_run = ensemble_run(DAY)
    second_run = evening_run(DAY)
    CentreRunState.objects.all().delete()
    monkeypatch.setattr(collection, "_wanted", lambda *_: iter([first_run, second_run]))
    attempts: list[Run] = []

    def claim_second(candidate: Run, at: datetime, **targets: bool) -> bool:
        attempts.append(candidate)
        return candidate == second_run

    monkeypatch.setattr(collection, "claim_dispatch", claim_second)
    actor = MagicMock()
    assert collection.dispatch_centre_run(actor, now=now) == 1
    assert attempts == [first_run, second_run]
    actor.send.assert_called_once_with(second_run.job)


def test_failing_azure_road_never_suppresses_healthy_aws_in_morning_window(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Finding 2: AWS answers NOT_READY while Azure returns headerless 429 at 08:37, 08:38, 08:40,
    # 08:44 Istanbul (05:37..05:44 UTC). Healthy AWS must still be asked throughout 08:46-08:49.
    now = datetime(2026, 12, 24, 5, 37, tzinfo=UTC)
    monkeypatch.setattr(timezone, "now", lambda: now)
    live_point_feed(38.81, 29.94, "Europe/Istanbul", now)
    run = morning_run(DAY)
    monkeypatch.setattr(collection, "_wanted", lambda *_: iter([run]))
    monkeypatch.setattr(point_history, "HISTORY_DAYS", 0)

    seen_roads: list[tuple[datetime, Road]] = []

    def road_reply(_run: Run, road: Road, *_a: object, **_kw: object) -> ReadRun:
        seen_roads.append((now, road))
        if road == Road.AWS:
            raise OpenMeteoError(NOT_READY, retryable=True)
        raise OpenMeteoError("provider_request_failed", retryable=True, status_code=429)

    monkeypatch.setattr(collection, "read_apart", road_reply)
    for minute in (37, 38, 39, 40, 41, 42, 43, 44, 45, 46, 47, 48):
        now = datetime(2026, 12, 24, 5, minute, tzinfo=UTC)
        if collection.next_run(now) == run:
            deliver(run)

    # AWS was asked throughout the 05:46-05:48 UTC (08:46-08:48 Istanbul) morning window, while
    # failing Azure backed off 1, 2, 4, 8 min (asked at 37, 38, 40, 44 only, never oscillating).
    aws_minutes = [at.minute for at, road in seen_roads if road == Road.AWS]
    azure_minutes = [at.minute for at, road in seen_roads if road == Road.AZURE]
    assert {46, 47, 48}.issubset(aws_minutes)
    assert azure_minutes == [37, 38, 40, 44]


def test_road_wait_survives_crash_on_subsequent_road(monkeypatch: pytest.MonkeyPatch) -> None:
    # Finding 3: Azure returns Retry-After: 600, then worker crashes while reading Google.
    # The persisted wait must survive so the next worker skips Azure after 1 minute.
    now = datetime(2026, 12, 24, 1, 0, tzinfo=UTC)
    monkeypatch.setattr(timezone, "now", lambda: now)
    live_point_feed(38.81, 29.94, "Europe/Istanbul", now)
    run = ensemble_run(DAY)
    monkeypatch.setattr(collection, "_wanted", lambda *_: iter([run]))
    monkeypatch.setattr(point_history, "HISTORY_DAYS", 0)

    def crash_on_google(_run: Run, road: Road, *_a: object, **_kw: object) -> ReadRun:
        if road == Road.AZURE:
            raise OpenMeteoError(
                "provider_request_failed",
                retryable=True,
                status_code=429,
                retry_after_seconds=600,
            )
        raise RuntimeError("worker killed mid-read")

    monkeypatch.setattr(collection, "read_apart", crash_on_google)
    with pytest.raises(RuntimeError, match="worker killed mid-read"):
        deliver(run)

    state = CentreRunState.objects.get(source=run.source, starts_at=run.starts_at)
    assert Road.AZURE.value in state.road_waits

    now += MINUTE
    asked_after: list[Road] = []

    def after_restart(_run: Run, road: Road, *_a: object, **_kw: object) -> ReadRun:
        asked_after.append(road)
        raise OpenMeteoError(NOT_READY, retryable=True)

    monkeypatch.setattr(collection, "read_apart", after_restart)
    deliver(run)
    assert Road.AZURE not in asked_after
    assert Road.GOOGLE in asked_after


def test_weathernext_06z_learns_its_arrival_habit(monkeypatch: pytest.MonkeyPatch) -> None:
    # Finding 6: WeatherNext 06 UTC stores only renewal rows (day = starts_at.date() + 1).
    # After 14 deliveries at +5 h, habits_by_cycle() must learn +5 h so 1 min before +5 h asks
    # again in 1 minute (not 14 minutes).
    for back in range(1, 15):
        day = DAY - back * ONE_DAY
        run_06 = later_runs(day)[1]
        pub = run_06.starts_at + timedelta(hours=5)
        CentreRun.objects.create(
            source=Source.WEATHERNEXT,
            starts_at=run_06.starts_at,
            day=run_06.day - ONE_DAY,
            part=0,
            road=Road.GOOGLE.value,
            gap="",
            published_at=pub,
            first_seen_at=pub + MINUTE,
            read_at=pub + 2 * MINUTE,
            layout={"points": [[38.81, 29.94]]},
            sha256="0" * 64,
            content=packed(np.array([100.0, 200.0], dtype=np.float64), 16),
        )

    habits = reads.habits_by_cycle([Source.WEATHERNEXT])
    assert (Source.WEATHERNEXT, 6) in habits
    habit = habits[(Source.WEATHERNEXT, 6)]
    assert habit.count == 14
    assert habit.earliest == timedelta(hours=5)

    target = later_runs(DAY)[1]
    before_pub = target.starts_at + timedelta(hours=4, minutes=59)
    assert schedule.next_ask_at(target, before_pub, habit) == before_pub + MINUTE


def test_an_archived_run_teaches_no_arrival_habit() -> None:
    days = [FIRST_WEATHERNEXT_DAY - back * ONE_DAY for back in range(15)]
    live, *archived = (weathernext_runs(day)[0] for day in days)
    keep(SITE, *archived)
    assert reads.habits_by_cycle([Source.WEATHERNEXT]) == {}
    keep(SITE, live)
    assert reads.habits_by_cycle([Source.WEATHERNEXT])[Source.WEATHERNEXT, 18].count == 1


def test_headerless_503_is_bounded_and_preserves_status_code(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Finding 7: persistent headerless 503 never hammers infinitely and never drops status 503.
    calls = 0

    def always_503(_request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(503)

    limits = Limits(
        requests=100,
        bytes=1024 * 1024,
        part_bytes=1024,
        seconds=60.0,
        part_seconds=math.inf,
        pause=lambda: None,
    )
    with httpx.Client(
        base_url="https://store.example", transport=httpx.MockTransport(always_503)
    ) as client:
        store = StoreObjects(client, limits)
        with pytest.raises(OpenMeteoError) as raised:
            store.part("file.bin", 0, 16)
    assert calls == 4
    assert raised.value.status_code == 503

    # Also verify status_code=503 is preserved even if the request limit expires first.
    calls_tight = 0

    def always_503_tight(_request: httpx.Request) -> httpx.Response:
        nonlocal calls_tight
        calls_tight += 1
        return httpx.Response(503)

    tight = Limits(
        requests=2,
        bytes=1024 * 1024,
        part_bytes=1024,
        seconds=60.0,
        part_seconds=math.inf,
        pause=lambda: None,
    )
    with httpx.Client(
        base_url="https://store.example", transport=httpx.MockTransport(always_503_tight)
    ) as client:
        store_tight = StoreObjects(client, tight)
        with pytest.raises(OpenMeteoError) as raised_tight:
            store_tight.part("file.bin", 0, 16)
    assert calls_tight == 2
    assert raised_tight.value.status_code == 503

    # order.answered(wait=True) returns headerless 503 immediately without retrying.
    order_calls = 0

    def fake_read(_order: object, _left: float) -> dict[str, object]:
        nonlocal order_calls
        order_calls += 1
        raise OpenMeteoError("provider_request_failed", retryable=True, status_code=503)

    monkeypatch.setattr(order, "_read", fake_read)
    monkeypatch.setattr(order, "sleep", pytest.fail)
    reply = order.answered({"wait": True, "seconds": 20.0})
    assert order_calls == 1
    assert reply == {"failure": "provider_request_failed", "status_code": 503}


def test_newly_approved_point_receives_already_collected_bid_run(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Finding 8: after storing both days of bid_run for point A, approving point B makes bid_run
    # eligible and stores both tomorrow and today rows for point B from the cached box.
    now = datetime(2026, 12, 24, 9, 30, tzinfo=UTC)
    monkeypatch.setattr(timezone, "now", lambda: now)
    point_a = (38.81, 29.94)
    point_b = (39.50, 32.50)
    live_point_feed(*point_a, "Europe/Istanbul", now - ONE_DAY)
    run = bid_run(DAY)
    monkeypatch.setattr(collection, "_wanted", lambda *_: iter([run]))
    monkeypatch.setattr(collection, "past_work", lambda *_a, **_kw: iter(()))
    monkeypatch.setattr(point_history, "HISTORY_DAYS", 0)

    pub = run.starts_at + timedelta(hours=7)
    box = WeatherNextBox.objects.create(
        starts_at=run.starts_at,
        published_at=pub,
        first_seen_at=pub + MINUTE,
        downloaded_bytes=16,
        content=b"box",
    )
    for target_day in (DAY, DAY - ONE_DAY):
        CentreRun.objects.create(
            source=run.source,
            starts_at=run.starts_at,
            day=target_day,
            part=0,
            road=Road.GOOGLE.value,
            gap="",
            published_at=pub,
            first_seen_at=pub + MINUTE,
            read_at=pub + 2 * MINUTE,
            layout={"points": [list(point_a)]},
            sha256="0" * 64,
            content=packed(np.array([100.0, 200.0], dtype=np.float64), 16),
        )
    assert collection.next_run(now) is None

    # Approve point B: bid_run becomes due even after last_use because the box is held locally.
    live_point_feed(*point_b, "Europe/Istanbul", now)
    assert collection.next_run(now) == run

    def fake_cut(_box: WeatherNextBox, pts: list[tuple[float, float]]) -> ReadRun:
        assert _box.pk == box.pk
        return ReadRun(
            published_at=pub,
            first_seen_at=pub + MINUTE,
            downloaded_bytes=16,
            layout={"points": [list(p) for p in pts]},
            content=packed(np.array([120.0, 220.0], dtype=np.float64), 16),
        )

    def fake_read_today(
        _run: Run, _road: Road, pts: list[tuple[float, float]], **_kw: object
    ) -> ReadRun:
        return ReadRun(
            published_at=pub,
            first_seen_at=pub + MINUTE,
            downloaded_bytes=16,
            layout={"points": [list(p) for p in pts]},
            content=packed(np.array([110.0, 210.0], dtype=np.float64), 16),
        )

    monkeypatch.setattr(collection, "cut_box", fake_cut)
    monkeypatch.setattr(collection, "read_apart", fake_read_today)
    deliver(run)

    for target_day in (DAY, DAY - ONE_DAY):
        stored = [
            pt
            for layout in CentreRun.objects.filter(
                source=run.source, starts_at=run.starts_at, day=target_day, gap=""
            ).values_list("layout", flat=True)
            for pt in layout["points"]
        ]
        assert list(point_b) in stored

    # After last_use without a local box, direct delivery for a newly added point C does nothing.
    now = last_use(run) + MINUTE
    WeatherNextBox.objects.filter(pk=run.starts_at).delete()
    live_point_feed(40.10, 31.20, "Europe/Istanbul", now)
    assert collection.next_run(now) is None
    monkeypatch.setattr(collection, "read_apart", pytest.fail)
    deliver(run)


def test_held_at_waits_for_deferred_morning_protection_renewal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Finding 10: at 08:35 Istanbul (05:35 UTC), WeatherNext stores tomorrow's row and defers
    # today's protected renewal; held_at must stay None until today's renewal is stored at 09:21.
    now = datetime(2026, 12, 24, 5, 35, tzinfo=UTC)
    monkeypatch.setattr(timezone, "now", lambda: now)
    live_point_feed(38.81, 29.94, "Europe/Istanbul", now)
    run = weathernext_runs(DAY)[0]
    monkeypatch.setattr(collection, "_wanted", lambda *_: iter([run]))
    monkeypatch.setattr(point_history, "HISTORY_DAYS", 0)

    pub = run.starts_at + timedelta(hours=7)
    WeatherNextBox.objects.create(
        starts_at=run.starts_at,
        published_at=pub,
        first_seen_at=pub + MINUTE,
        downloaded_bytes=16,
        content=b"box",
    )
    monkeypatch.setattr(
        collection,
        "cut_box",
        lambda _box, pts: ReadRun(
            published_at=pub,
            first_seen_at=pub + MINUTE,
            downloaded_bytes=16,
            layout={"points": [list(p) for p in pts]},
            content=packed(np.array([100.0, 200.0], dtype=np.float64), 16),
        ),
    )
    deliver(run)
    state = CentreRunState.objects.get(source=run.source, starts_at=run.starts_at)
    assert state.held_at is None

    now = datetime(2026, 12, 24, 6, 21, tzinfo=UTC)
    monkeypatch.setattr(
        collection,
        "read_apart",
        lambda _r, _rd, pts, **_kw: ReadRun(
            published_at=pub,
            first_seen_at=pub + MINUTE,
            downloaded_bytes=16,
            layout={"points": [list(p) for p in pts]},
            content=packed(np.array([100.0, 200.0], dtype=np.float64), 16),
        ),
    )
    deliver(run)
    state.refresh_from_db()
    assert state.held_at == now


def test_gap_only_run_never_marks_held_at_and_partial_box_or_renewal_waits_properly(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 1. Recording a Gap.MISSING (e.g. ICON past last_look) must leave state.held_at as None.
    past_look = datetime(2026, 12, 24, 6, 30, tzinfo=UTC)
    now = past_look
    monkeypatch.setattr(timezone, "now", lambda: now)
    live_point_feed(38.81, 29.94, "Europe/Istanbul", now - ONE_DAY)
    icon = icon_run(DAY)
    deliver(icon)
    assert CentreRun.objects.filter(
        source=icon.source, starts_at=icon.starts_at, gap="missing"
    ).exists()
    icon_state = CentreRunState.objects.get(source=icon.source, starts_at=icon.starts_at)
    assert icon_state.held_at is None

    # 2. WeatherNext with cached box covering point A and outside-box point B before paid reserve
    #    opens must jump next_ask_at directly to paid_opens_at (not None and not +1 min), and once
    #    paid opens, a 429 Retry-After on Road.PAID pauses the run for that duration.
    wn = weathernext_runs(DAY)[0]
    paid_opens = schedule.reserve_from(wn, schedule.habit_of(Source.WEATHERNEXT, ()))
    now = paid_opens - timedelta(minutes=30)
    point_a = (38.81, 29.94)
    point_b = (50.0, 10.0)
    live_point_feed(*point_b, "Europe/Istanbul", now - ONE_DAY)
    pub = wn.starts_at + timedelta(hours=6, minutes=40)
    WeatherNextBox.objects.create(
        starts_at=wn.starts_at,
        published_at=pub,
        first_seen_at=pub + MINUTE,
        downloaded_bytes=16,
        content=b"box",
    )

    def cut_only_inside(_box: WeatherNextBox, pts: list[tuple[float, float]]) -> ReadRun | None:
        inside = [p for p in pts if p == point_a]
        if not inside:
            return None
        return ReadRun(
            published_at=pub,
            first_seen_at=pub + MINUTE,
            downloaded_bytes=16,
            layout={"points": [list(p) for p in inside]},
            content=packed(np.array([100.0, 200.0], dtype=np.float64), 16),
        )

    monkeypatch.setattr(collection, "cut_box", cut_only_inside)
    monkeypatch.setattr(
        collection,
        "read_apart",
        lambda _r, _rd, pts, **_kw: ReadRun(
            published_at=pub,
            first_seen_at=pub + MINUTE,
            downloaded_bytes=16,
            layout={"points": [list(p) for p in pts]},
            content=packed(np.array([100.0, 200.0], dtype=np.float64), 16),
        ),
    )
    deliver(wn)
    wn_state = CentreRunState.objects.get(source=wn.source, starts_at=wn.starts_at)
    assert wn_state.held_at is None
    assert wn_state.next_ask_at == paid_opens

    now = paid_opens
    monkeypatch.setattr(
        collection,
        "_from_the_paid_service",
        lambda *_a, **_kw: (_ for _ in ()).throw(
            OpenMeteoError(
                "provider_request_failed",
                retryable=True,
                status_code=429,
                retry_after_seconds=300,
            )
        ),
    )
    deliver(wn)
    wn_state.refresh_from_db()
    assert wn_state.next_ask_at == paid_opens + timedelta(seconds=300)

    # 3. Renewal-only WeatherNext attempt hitting 429 Retry-After on Road.GOOGLE must pause until
    #    Google's Retry-After (never treating unused Road.PAID as an open road).
    wn_evening = weathernext_runs(DAY)[1]
    now = datetime(2026, 12, 24, 2, 0, tzinfo=UTC)
    CentreRun.objects.create(
        source=wn_evening.source,
        starts_at=wn_evening.starts_at,
        day=wn_evening.day,
        part=0,
        road=Road.GOOGLE.value,
        gap="",
        published_at=wn_evening.starts_at + timedelta(hours=7),
        first_seen_at=wn_evening.starts_at + timedelta(hours=7, minutes=1),
        read_at=wn_evening.starts_at + timedelta(hours=7, minutes=2),
        layout={"points": [list(point_a), list(point_b)]},
        sha256="0" * 64,
        content=packed(np.array([100.0, 200.0], dtype=np.float64), 16),
    )
    monkeypatch.setattr(
        collection,
        "read_apart",
        lambda *_a, **_kw: (_ for _ in ()).throw(
            OpenMeteoError(
                "provider_request_failed",
                retryable=True,
                status_code=429,
                retry_after_seconds=600,
            )
        ),
    )
    deliver(wn_evening)
    evening_state = CentreRunState.objects.get(
        source=wn_evening.source, starts_at=wn_evening.starts_at
    )
    assert evening_state.renewal_next_ask_at == now + timedelta(seconds=600)


def test_reserved_met_office_window_is_polled_even_with_slow_habit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Finding 1: 14 previous Met Office 00Z arrivals at +6h30 must not cause a clean NOT_READY at
    # 08:45 Istanbul (05:45 UTC) to skip the reserved 08:46-08:49 window.
    for back in range(1, 15):
        run = morning_run(DAY - back * ONE_DAY)
        (row,) = keep(SITE, run)
        pub = run.starts_at + timedelta(hours=6, minutes=30)
        CentreRun.objects.filter(pk=row.pk).update(
            published_at=pub, first_seen_at=pub + MINUTE, read_at=pub + 2 * MINUTE
        )
    now = datetime(2026, 12, 24, 5, 45, tzinfo=UTC)
    monkeypatch.setattr(timezone, "now", lambda: now)
    live_point_feed(38.81, 29.94, "Europe/Istanbul", now - ONE_DAY)
    target = morning_run(DAY)
    monkeypatch.setattr(collection, "_wanted", lambda *_: iter([target]))
    monkeypatch.setattr(point_history, "HISTORY_DAYS", 0)
    monkeypatch.setattr(
        collection,
        "read_apart",
        MagicMock(side_effect=OpenMeteoError(NOT_READY, retryable=True)),
    )

    asked_minutes: list[int] = []
    for minute in (45, 46, 47, 48, 49):
        now = datetime(2026, 12, 24, 5, minute, tzinfo=UTC)
        if collection.next_run(now) == target:
            asked_minutes.append(minute)
            deliver(target)
    assert asked_minutes == [45, 46, 47, 48, 49]

    # Provider-imposed Retry-After on AWS still pauses the reserved window.
    CentreRunState.objects.all().delete()
    now = datetime(2026, 12, 24, 5, 46, tzinfo=UTC)
    monkeypatch.setattr(
        collection,
        "read_apart",
        MagicMock(
            side_effect=OpenMeteoError(
                "provider_request_failed", retryable=True, status_code=429, retry_after_seconds=600
            )
        ),
    )
    deliver(target)
    assert collection.next_run(datetime(2026, 12, 24, 5, 48, tzinfo=UTC)) is None


def test_failed_today_renewal_never_blocks_local_box_extraction_for_new_point(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Finding 2: Google 429 (2 h wait) on today's renewal at 05:00 UTC must not stop a point
    # approved at 05:10 UTC from receiving tomorrow's rows locally from the cached WeatherNextBox.
    now = datetime(2026, 12, 24, 5, 0, tzinfo=UTC)
    monkeypatch.setattr(timezone, "now", lambda: now)
    point_a = (38.81, 29.94)
    point_b = (39.50, 32.50)
    live_point_feed(*point_a, "Europe/Istanbul", now - ONE_DAY)
    run = weathernext_runs(DAY)[0]
    monkeypatch.setattr(collection, "_wanted", lambda *_: iter([run]))
    monkeypatch.setattr(point_history, "HISTORY_DAYS", 0)
    pub = run.starts_at + timedelta(hours=7)
    box = WeatherNextBox.objects.create(
        starts_at=run.starts_at,
        published_at=pub,
        first_seen_at=pub + MINUTE,
        downloaded_bytes=16,
        content=b"box",
    )
    CentreRun.objects.create(
        source=run.source,
        starts_at=run.starts_at,
        day=run.day,
        part=0,
        road=Road.GOOGLE.value,
        gap="",
        published_at=pub,
        first_seen_at=pub + MINUTE,
        read_at=pub + 2 * MINUTE,
        layout={"points": [list(point_a)]},
        sha256="0" * 64,
        content=packed(np.array([100.0, 200.0], dtype=np.float64), 16),
    )
    monkeypatch.setattr(
        collection,
        "read_apart",
        MagicMock(
            side_effect=OpenMeteoError(
                "provider_request_failed",
                retryable=True,
                status_code=429,
                retry_after_seconds=7200,
            )
        ),
    )
    deliver(run)
    close_old_connections()
    state_before = CentreRunState.objects.get(source=run.source, starts_at=run.starts_at)
    assert state_before.renewal_next_ask_at == now + timedelta(hours=2)

    # Approve point B at 05:10 UTC; dispatch and deliver cut locally with zero network calls.
    now = datetime(2026, 12, 24, 5, 10, tzinfo=UTC)
    live_point_feed(*point_b, "Europe/Istanbul", now)
    actor = MagicMock()
    assert collection.dispatch_centre_run(actor, now=now) == 1
    assert Run.of_job(actor.send.call_args.args[0]) == run

    monkeypatch.setattr(collection, "read_apart", pytest.fail)
    monkeypatch.setattr(
        collection,
        "cut_box",
        lambda _b, pts: ReadRun(
            published_at=pub,
            first_seen_at=pub + MINUTE,
            downloaded_bytes=16,
            layout={"points": [list(p) for p in pts]},
            content=packed(np.array([120.0, 220.0], dtype=np.float64), 16),
        ),
    )
    deliver(run)
    assert box.pk == run.starts_at
    stored = [
        pt
        for layout in CentreRun.objects.filter(
            source=run.source, starts_at=run.starts_at, day=run.day, gap=""
        ).values_list("layout", flat=True)
        for pt in layout["points"]
    ]
    assert list(point_b) in stored
    state_after = CentreRunState.objects.get(source=run.source, starts_at=run.starts_at)
    assert state_after.renewal_next_ask_at == state_before.renewal_next_ask_at
    assert state_after.road_waits == state_before.road_waits
    assert collection.next_run(now) is None


@pytest.mark.parametrize("table", ["hosted_weather_weatherfeed", "plants_plantcapacityrow"])
def test_dispatcher_enforces_one_second_timeout_under_exclusive_feed_lock(table: str) -> None:
    now = datetime(2026, 12, 24, 1, 0, tzinfo=UTC)
    started = monotonic()
    with locked(table):
        assert collection.dispatch_centre_run(MagicMock(), now=now) == 0
    elapsed = monotonic() - started
    assert 0.8 <= elapsed < 2.5


def test_cloud_archive_respects_paused_paid_road_after_reconnect(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Finding 6: a 2-hour 503 Retry-After from hosted cloud archive must not be retried after 1 h.
    now = datetime(2026, 12, 24, 1, 0, tzinfo=UTC)
    monkeypatch.setattr(timezone, "now", lambda: now)
    live_point_feed(38.81, 29.94, "Europe/Istanbul", now - timedelta(days=10))
    old_clouds = cloud_run(DAY - timedelta(days=5))
    monkeypatch.setattr(
        collection,
        "read_apart",
        MagicMock(side_effect=OpenMeteoError(NOT_READY, retryable=True)),
    )
    paid_calls = 0

    def fake_ask_open_road(*_a: object, **_kw: object) -> ReadRun:
        nonlocal paid_calls
        paid_calls += 1
        raise OpenMeteoError(
            "provider_request_failed", retryable=True, status_code=503, retry_after_seconds=7200
        )

    monkeypatch.setattr(collection, "configured_access", lambda: MagicMock(mode=Mode.PAID))
    monkeypatch.setattr(collection, "ask_open_road", fake_ask_open_road)
    deliver(old_clouds)
    assert paid_calls == 1
    close_old_connections()

    # One hour later (OLD_STEP): AWS is checked, hosted road stays paused.
    now += HOUR
    deliver(old_clouds)
    assert paid_calls == 1

    # Two hours after the 503: hosted road opens again.
    now += HOUR
    deliver(old_clouds)
    assert paid_calls == 2


def test_expired_weathernext_bid_run_with_outside_box_point_settles_gap_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Finding 7: past last_use (11:40 UTC) with a cached box, inside-box points are kept and
    # outside-box points settle as Gap.MISSING instead of looping every 5 minutes.
    now = datetime(2026, 12, 24, 13, 0, tzinfo=UTC)
    monkeypatch.setattr(timezone, "now", lambda: now)
    point_in = (38.81, 29.94)
    point_out = (50.0, 10.0)
    live_point_feed(*point_in, "Europe/Istanbul", now - ONE_DAY)
    live_point_feed(*point_out, "Europe/Istanbul", now - ONE_DAY)
    run = bid_run(DAY)
    monkeypatch.setattr(collection, "_wanted", lambda *_: iter([run]))
    monkeypatch.setattr(collection, "past_work", lambda *_a, **_kw: iter(()))
    monkeypatch.setattr(point_history, "HISTORY_DAYS", 0)
    pub = run.starts_at + timedelta(hours=7)
    WeatherNextBox.objects.create(
        starts_at=run.starts_at,
        published_at=pub,
        first_seen_at=pub + MINUTE,
        downloaded_bytes=16,
        content=b"box",
    )
    CentreRun.objects.create(
        source=run.source,
        starts_at=run.starts_at,
        day=run.day,
        part=0,
        road=Road.GOOGLE.value,
        gap="",
        published_at=pub,
        first_seen_at=pub + MINUTE,
        read_at=pub + 2 * MINUTE,
        layout={"points": [list(point_in)]},
        sha256="0" * 64,
        content=packed(np.array([100.0, 200.0], dtype=np.float64), 16),
    )
    CentreRun.objects.create(
        source=run.source,
        starts_at=run.starts_at,
        day=run.day - ONE_DAY,
        part=0,
        road=Road.GOOGLE.value,
        gap="",
        published_at=pub,
        first_seen_at=pub + MINUTE,
        read_at=pub + 2 * MINUTE,
        layout={"points": [list(point_in)]},
        sha256="0" * 64,
        content=packed(np.array([100.0, 200.0], dtype=np.float64), 16),
    )
    monkeypatch.setattr(collection, "cut_box", lambda _b, _pts: None)
    deliver(run)
    gap_row = CentreRun.objects.get(
        source=run.source, starts_at=run.starts_at, day=run.day, gap="missing"
    )
    assert gap_row.layout == {"points": [list(point_out)]}
    assert collection.next_run(now + timedelta(minutes=5)) is None


def test_mail_guard_refuses_superseded_evening_met_office_when_morning_is_held(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Finding 8: at 05:46 UTC with Met Office 00Z already stored, 18Z reserve is superseded and
    # must neither be dispatched nor read.
    now = datetime(2026, 12, 24, 5, 46, tzinfo=UTC)
    monkeypatch.setattr(timezone, "now", lambda: now)
    live_point_feed(SITE.latitude, SITE.longitude, "Europe/Istanbul", now - ONE_DAY)
    morning = morning_run(DAY)
    evening = evening_run(DAY)
    keep(SITE, morning)
    monkeypatch.setattr(point_history, "HISTORY_DAYS", 0)
    for other in (
        ensemble_run(DAY),
        cloud_run(DAY),
        icon_run(DAY),
        weathernext_runs(DAY)[0],
        weathernext_runs(DAY)[1],
    ):
        keep(SITE, other)

    # The hosted runs of the bid may start: the mail has all that it waited for.
    sent = [due.run for due in collection._due_runs_with_mode(now)]
    assert evening not in sent
    assert aifs_runs(DAY)[1] in sent
    monkeypatch.setattr(collection, "read_apart", pytest.fail)
    deliver(evening)


def test_store_objects_keeps_third_attempt_for_stalled_downloads() -> None:
    # Finding 9: two read timeouts followed by a valid 206 must still succeed on attempt 3.
    calls = 0

    def two_stalls_then_ok(_request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if calls <= 2:
            raise httpx.ReadTimeout("stalled")
        return httpx.Response(
            206,
            content=b"0123456789abcdef",
            headers={"Content-Range": "bytes 0-15/16", "ETag": '"v1"'},
        )

    limits = Limits(
        requests=10,
        bytes=1024,
        part_bytes=1024,
        seconds=60.0,
        part_seconds=math.inf,
        pause=lambda: None,
        stalled_after_seconds=5.0,
    )
    with httpx.Client(
        base_url="https://store.example", transport=httpx.MockTransport(two_stalls_then_ok)
    ) as client:
        body = StoreObjects(client, limits).part("file.bin", 0, 16)
    assert calls == 3
    assert body == b"0123456789abcdef"


def test_box_refused_point_never_starves_other_runs_and_new_point_still_cuts_at_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Coordinator point 1: a point inside the box area refused by cut_box (MISSING_LIGHT) must be
    # offered to the stored box once, remembered across restarts so other due runs are dispatched
    # at the next tick, while a newly approved point still gets its row from the box immediately.
    now = datetime(2026, 12, 24, 2, 0, tzinfo=UTC)
    monkeypatch.setattr(timezone, "now", lambda: now)
    refused_point = (38.81, 29.94)
    new_point = (39.50, 32.50)
    live_point_feed(*refused_point, "Europe/Istanbul", now - ONE_DAY)
    wn = weathernext_runs(DAY)[0]
    other = ensemble_run(DAY)
    monkeypatch.setattr(collection, "_wanted", lambda *_: iter([wn, other]))
    monkeypatch.setattr(point_history, "HISTORY_DAYS", 0)

    pub = wn.starts_at + timedelta(hours=6, minutes=40)
    WeatherNextBox.objects.create(
        starts_at=wn.starts_at,
        published_at=pub,
        first_seen_at=pub + MINUTE,
        downloaded_bytes=16,
        content=b"box",
    )

    def cut_refusing_first(_box: WeatherNextBox, pts: list[tuple[float, float]]) -> ReadRun | None:
        good = [p for p in pts if p != refused_point]
        if not good:
            return None
        return ReadRun(
            published_at=pub,
            first_seen_at=pub + MINUTE,
            downloaded_bytes=16,
            layout={
                "points": [list(p) for p in good],
                **({"refused_points": len(pts) - len(good)} if len(good) < len(pts) else {}),
            },
            content=packed(np.array([120.0, 220.0], dtype=np.float64), 16),
        )

    def fake_read(run: Run, _road: Road, pts: list[tuple[float, float]], **_kw: object) -> ReadRun:
        if run.source == Source.WEATHERNEXT:
            return ReadRun(
                published_at=pub,
                first_seen_at=pub + MINUTE,
                downloaded_bytes=16,
                layout={"points": [list(p) for p in pts]},
                content=packed(np.array([100.0, 200.0], dtype=np.float64), 16),
            )
        return _answer(run, published_at=pub, seen_at=now)

    monkeypatch.setattr(collection, "cut_box", cut_refusing_first)
    monkeypatch.setattr(collection, "read_apart", fake_read)

    # Tick 1: wn is tried against the box; refused_point is refused and paid is not open yet.
    actor = MagicMock()
    assert collection.dispatch_centre_run(actor, now=now) == 1
    assert Run.of_job(actor.send.call_args.args[0]) == wn
    deliver(wn)
    close_old_connections()

    with monkeypatch.context() as stale:
        cut = MagicMock(wraps=cut_refusing_first)
        stale.setattr(collection, "cut_box", cut)
        deliver(wn)
        cut.assert_not_called()

    # Tick 2 (1 min later, after restart): refused_point is remembered, so other run dispatches.
    now += MINUTE
    actor2 = MagicMock()
    assert collection.dispatch_centre_run(actor2, now=now) == 1
    assert Run.of_job(actor2.send.call_args.args[0]) == other
    deliver(other)
    assert CentreRun.objects.filter(source=other.source, starts_at=other.starts_at).exists()

    # Approve a new point while wn is still waiting for paid_opens_at: it cuts from box at once.
    # Also approve a second point that the box refuses via _cut_local_box: its refusal is saved
    # without disturbing next_ask_at so wn is not locally due on the next tick.
    refused_later = (40.20, 31.10)
    now += MINUTE
    live_point_feed(*new_point, "Europe/Istanbul", now)
    live_point_feed(*refused_later, "Europe/Istanbul", now)
    monkeypatch.setattr(
        collection,
        "cut_box",
        lambda _b, pts: (
            ReadRun(
                published_at=pub,
                first_seen_at=pub + MINUTE,
                downloaded_bytes=16,
                layout={
                    "points": [list(p) for p in pts if p == new_point],
                    "refused_points": len([p for p in pts if p != new_point]),
                },
                content=packed(np.array([120.0, 220.0], dtype=np.float64), 16),
            )
            if new_point in pts
            else None
        ),
    )
    actor3 = MagicMock()
    assert collection.dispatch_centre_run(actor3, now=now) == 1
    assert Run.of_job(actor3.send.call_args.args[0]) == wn
    deliver(wn)
    close_old_connections()
    stored = [
        pt
        for layout in CentreRun.objects.filter(
            source=wn.source, starts_at=wn.starts_at, day=wn.day, gap=""
        ).values_list("layout", flat=True)
        for pt in layout["points"]
    ]
    assert list(new_point) in stored
    assert list(refused_point) not in stored
    assert list(refused_later) not in stored
    # Next tick: wn is no longer locally due (only refused points await paid_opens_at).
    assert collection.next_run(now + MINUTE) is None

    # Once paid_opens_at arrives, the paid road still fetches the box-refused points.
    paid_opens = schedule.reserve_from(wn, schedule.habit_of(Source.WEATHERNEXT, ()))
    now = paid_opens
    assert collection.next_run(now) == wn
    paid_asked: list[list[tuple[float, float]]] = []

    def fake_paid(
        _run: Run, pts: list[tuple[float, float]], _meter: object, _turn: object
    ) -> list[CentreRun]:
        paid_asked.append(pts)
        return [
            CentreRun(
                source=wn.source,
                starts_at=wn.starts_at,
                day=wn.day,
                road=Road.PAID.value,
                published_at=pub,
                first_seen_at=pub + MINUTE,
                downloaded_bytes=16,
                layout={"points": [list(p) for p in pts]},
                sha256="0" * 64,
                content=packed(np.array([130.0, 230.0], dtype=np.float64), 16),
            )
        ]

    monkeypatch.setattr(collection, "_from_the_paid_service", fake_paid)
    deliver(wn)
    assert paid_asked == [sorted([refused_point, refused_later])]


def test_google_wait_outlives_reserve_opening_when_history_stops_during_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run = weathernext_runs(DAY)[0]
    opens = schedule.reserve_from(run, schedule.habit_of(run.source, ()))
    now = opens - MINUTE
    monkeypatch.setattr(timezone, "now", lambda: now)
    plant = live_plant(38.81, 29.94)
    feed = weather_feed(plant)
    lease = weather_history_delivery._claim_after_expiry(feed.pk, timezone.now)
    assert lease is not None
    assert lease.feed.status == WeatherFeedStatus.COLLECTING
    started, stopped = Event(), Event()
    reserve = MagicMock(side_effect=AssertionError("No hosted fallback"))
    monkeypatch.setattr(collection, "ask_open_road", reserve)
    reads_at = []

    def throttle(*args: object, **kwargs: object) -> ReadRun:
        reads_at.append(now)
        if len(reads_at) == 1:
            started.set()
            assert stopped.wait(5)
        raise OpenMeteoError(
            "provider_request_failed", retryable=True, status_code=429, retry_after_seconds=600
        )

    def worker() -> None:
        try:
            deliver(run)
        finally:
            connections.close_all()

    monkeypatch.setattr(collection, "read_apart", throttle)
    with ThreadPoolExecutor(max_workers=1) as pool:
        pending = pool.submit(worker)
        try:
            assert started.wait(5)
            weather_history_delivery._stop(
                lease, timezone.now, WeatherHistoryStop.PROVIDER_UNAVAILABLE
            )
        finally:
            stopped.set()
        pending.result(timeout=5)
    until = now + 10 * MINUTE
    assert CentreRunState.objects.get().next_ask_at == until
    now = opens
    deliver(run)
    assert reads_at == [opens - MINUTE]
    now = until
    deliver(run)
    assert reads_at == [opens - MINUTE, until]
    assert CentreRunState.objects.get().next_ask_at == until + 10 * MINUTE
    reserve.assert_not_called()
    assert not WeatherReceipt.objects.exists()
    assert WeatherPointSpend.objects.get().entry_calls == 0


@pytest.mark.parametrize("run", [cloud_run(DAY - 5 * ONE_DAY), weathernext_runs(DAY)[0]])
def test_history_stop_during_paid_429_cancels_the_free_fallback(
    run: Run, monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    now = datetime(2026, 12, 24, 4, 10, tzinfo=UTC)
    monkeypatch.setattr(timezone, "now", lambda: now)
    settings.PYRACAST_OPENMETEO_API_KEY = "test-fallback"
    feed = weather_feed(live_plant(38.81, 29.94))
    lease = weather_history_delivery._claim_after_expiry(feed.pk, timezone.now)
    assert lease is not None
    requests: list[str] = []

    def stop_during_request(request: httpx.Request) -> httpx.Response:
        requests.append(request.url.host)
        weather_history_delivery._stop(lease, timezone.now, WeatherHistoryStop.PROVIDER_UNAVAILABLE)
        return httpx.Response(429, headers={"Retry-After": "120"})

    monkeypatch.setattr(
        collection, "read_apart", MagicMock(side_effect=OpenMeteoError(NOT_READY, retryable=True))
    )
    clouds = run.source == Source.CLOUD_LAYERS
    monkeypatch.setattr(
        paid_clouds if clouds else weathernext,
        "open_client",
        lambda _, **hooks: open_client(httpx.MockTransport(stop_during_request), **hooks),
    )
    deliver(run)
    host = "single-runs" if clouds else "ensemble"
    assert requests == [f"customer-{host}-api.open-meteo.com"]
    assert WeatherReceipt.objects.get().service.mode == Mode.PAID
    assert not CentreRun.objects.exists()


def _stop_on_another_connection(lease: weather_history_delivery.DeliveryLease) -> None:
    def stop() -> None:
        try:
            with connections["default"].cursor() as cursor:
                cursor.execute("SET lock_timeout = '3s'")
            weather_history_delivery._stop(
                lease, timezone.now, WeatherHistoryStop.PROVIDER_UNAVAILABLE
            )
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=1) as pool:
        pool.submit(stop).result(timeout=5)
    assert WeatherFeed.objects.get(pk=lease.feed.pk).status == WeatherFeedStatus.STOPPED


def test_stopped_successor_outranks_active_history_for_dispatch_archive_and_reserve(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = datetime(2026, 12, 24, 4, 10, tzinfo=UTC)
    monkeypatch.setattr(timezone, "now", lambda: now)
    WeatherService.objects.filter(mode=Mode.PAID).update(in_use=False)
    old = weather_feed(live_plant(39.05, 35.05))
    WeatherFeed.objects.filter(pk=old.pk).update(contract_sha256="c" * 64)
    with transaction.atomic():
        feed = ensure_weather_feed(39.05, 35.05, "Europe/Istanbul", now)

    def history_due() -> bool:
        return not all(due.live for due in collection._due_runs_with_mode(now))

    assert history_due()
    lease = weather_history_delivery._claim_after_expiry(feed.pk, timezone.now)
    assert lease is not None
    _stop_on_another_connection(lease)
    assert WeatherFeed.objects.get(pk=old.pk).status == WeatherFeedStatus.ACTIVE
    assert not history_due()
    run = weathernext_runs(DAY)[0]
    reader = MagicMock(side_effect=OpenMeteoError(NOT_READY, retryable=True))
    monkeypatch.setattr(collection, "read_apart", reader)
    service = serve(monkeypatch, WeatherNextService([note_of(run)]))
    deliver(cloud_run(DAY - 5 * ONE_DAY))
    reader.assert_not_called()
    monkeypatch.setattr(collection, "_wanted", lambda *args, **kwargs: iter([run]))
    actor = MagicMock()
    assert collection.dispatch_centre_run(actor, now=now) == 1
    actor.send.assert_called_once_with(run.job)
    deliver(run)
    assert [call.kwargs.get("day", run.day) for call in reader.call_args_list] == [
        DAY - ONE_DAY,
        DAY,
    ]
    assert all(call.args[:2] == (run, Road.GOOGLE) for call in reader.call_args_list)
    assert not service.requests
    assert not WeatherReceipt.objects.exists()


@pytest.mark.parametrize(("stop_after", "mixed"), [(1, False), (1, True), (2, False)])
def test_stop_during_successful_exchange_cancels_the_next_and_retries_only_eligible_points(
    stop_after: int,
    mixed: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = datetime(2026, 12, 24, 4, 10, tzinfo=UTC)
    monkeypatch.setattr(timezone, "now", lambda: now)
    WeatherService.objects.filter(mode=Mode.PAID).update(in_use=False)
    run = weathernext_runs(DAY)[0]
    feed = weather_feed(live_plant(39.05, 35.05))
    lease = weather_history_delivery._claim_after_expiry(feed.pk, timezone.now)
    assert lease is not None
    if mixed:
        live_point_feed(41.27, 32.68, "Europe/Istanbul", now)
    monkeypatch.setattr(
        collection, "read_apart", MagicMock(side_effect=OpenMeteoError(NOT_READY, retryable=True))
    )
    service = serve(monkeypatch, WeatherNextService([note_of(run)]))

    def stop_before_response() -> None:
        assert not connections["default"].in_atomic_block
        if len(service.requests) == stop_after:
            _stop_on_another_connection(lease)

    service.before_answer = stop_before_response
    deliver(run)
    assert len(service.requests) == stop_after
    assert service.requests[0].url.path.endswith("/meta.json")
    assert WeatherReceipt.objects.count() == stop_after
    assert WeatherReceipt.objects.filter(possible_transmission=True).count() == stop_after
    if stop_after == 2:
        ensemble_receipt = WeatherReceipt.objects.get(exchange_kind="ensemble")
        assert ensemble_receipt.reported_weight == 1
        assert not ensemble_receipt.charge_refunded
    assert not CentreRun.objects.exists()
    now += 10 * MINUTE
    deliver(run)
    if mixed:
        assert len(service.requests) == 4
        ensemble = service.requests[2].url
        assert ensemble.path == "/v1/ensemble"
        assert ensemble.params["latitude"] == "41.27"
        assert ensemble.params["longitude"] == "32.68"
        assert CentreRun.objects.get().layout["points"] == [[41.27, 32.68]]
    else:
        assert len(service.requests) == stop_after
        assert WeatherReceipt.objects.count() == stop_after


@pytest.mark.parametrize("run", [cloud_run(DAY - 5 * ONE_DAY), weathernext_runs(DAY)[0]])
def test_stop_before_arming_refunds_unsent_centre_request(
    run: Run, monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    now = datetime(2026, 12, 24, 4, 10, tzinfo=UTC)
    monkeypatch.setattr(timezone, "now", lambda: now)
    settings.PYRACAST_OPENMETEO_API_KEY = "test-fallback"
    feed = weather_feed(live_plant(39.05, 35.05))
    lease = weather_history_delivery._claim_after_expiry(feed.pk, timezone.now)
    assert lease is not None
    monkeypatch.setattr(
        collection, "read_apart", MagicMock(side_effect=OpenMeteoError(NOT_READY, retryable=True))
    )
    transport = MagicMock(return_value=httpx.Response(429))
    monkeypatch.setattr(
        paid_clouds if run.source == Source.CLOUD_LAYERS else weathernext,
        "open_client",
        lambda _, **hooks: open_client(
            httpx.MockTransport(transport),
            before_send=lambda: _stop_on_another_connection(lease),
            **hooks,
        ),
    )
    deliver(run)
    transport.assert_not_called()
    receipt = WeatherReceipt.objects.get()
    assert receipt.status == AttemptStatus.CANCELLED_UNSENT
    assert not receipt.possible_transmission
    assert receipt.charge_refunded
    assert receipt.billed_weight == 0
    assert not CentreRun.objects.exists()


def test_local_midnight_wakes_only_the_renewal_across_a_legacy_primary_wait(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run = weathernext_runs(DAY)[0]
    clock = run.starts_at + 2 * HOUR
    monkeypatch.setattr(timezone, "now", lambda: clock)
    live_plant(SITE.latitude, SITE.longitude)
    monkeypatch.setattr(collection, "_wanted", lambda *_: iter([run]))
    keep(SITE, weathernext_runs(DAY - ONE_DAY)[0])
    deadline = clock + 5 * HOUR
    with connections["default"].cursor() as cursor:
        cursor.execute(
            """
            INSERT INTO weather_centres_centrerunstate
              (source, starts_at, next_ask_at, broken_answers, last_error,
               road_waits, point_refusals)
            VALUES (%s, %s, %s, 3, 'interrupted', '{}', '{}')
            """,
            [run.source, run.starts_at, deadline],
        )
    state = CentreRunState.objects.get()
    assert state.renewal_next_ask_at is None
    assert state.renewal_broken_answers == 0
    asked = []

    def missing(*args: object, day: date | None = None, **kwargs: object) -> ReadRun:
        asked.append(day)
        raise OpenMeteoError(NOT_READY, retryable=True)

    monkeypatch.setattr(collection, "read_apart", missing)
    actor = MagicMock()
    for tick in (clock, clock + HOUR - timedelta(seconds=1)):
        assert not collection.dispatch_centre_run(actor, now=tick)
    deliver(run)
    assert not asked
    clock += HOUR
    for tick in (clock, clock + 3 * HOUR):
        clock = tick
        assert collection.dispatch_centre_run(actor, now=clock) == 1
        deliver(run)
        state.refresh_from_db()
        assert state.next_ask_at == deadline
        assert state.broken_answers == 3
        assert state.renewal_next_ask_at == schedule.next_ask_at(
            run, clock, schedule.habit_of(run.source, ())
        )
        assert not collection.dispatch_centre_run(actor, now=clock)
        connections.close_all()
    assert asked == [DAY - ONE_DAY] * 2


@pytest.mark.parametrize("status", [429, 503, None])
def test_throttle_stops_both_days_but_a_broken_object_does_not(
    monkeypatch: pytest.MonkeyPatch,
    status: int | None,
) -> None:
    run = weathernext_runs(DAY)[0]
    now = run.starts_at + 7 * HOUR
    monkeypatch.setattr(timezone, "now", lambda: now)
    live_plant(39.0, 35.0)
    monkeypatch.setattr(collection, "_wanted", lambda *_: iter([run]))
    asked = []

    def fail(*args: object, day: date | None = None, **kwargs: object) -> ReadRun:
        asked.append(day)
        if day is not None:
            raise OpenMeteoError(
                "provider_request_failed",
                retryable=True,
                status_code=status,
                retry_after_seconds=600 if status else None,
            )
        raise OpenMeteoError(NOT_READY, retryable=True)

    monkeypatch.setattr(collection, "read_apart", fail)
    actor = MagicMock()
    assert collection.dispatch_centre_run(actor, now=now) == 1
    deliver(run)
    connections.close_all()
    deliver(run)
    assert asked == ([DAY - ONE_DAY] if status else [DAY - ONE_DAY, None])
    state = CentreRunState.objects.get()
    assert state.renewal_broken_answers == int(status is None)
    assert state.broken_answers == 0
    assert bool(state.road_waits) == bool(status)
    assert not state.point_refusals
    deadline = now + (10 if status else 1) * MINUTE
    assert not collection.dispatch_centre_run(actor, now=deadline - timedelta(seconds=1))
    assert collection.dispatch_centre_run(actor, now=deadline) == 1
    assert not WeatherReceipt.objects.exists()


def test_interrupted_renewal_leaves_the_primary_due_and_keeps_its_own_backoff(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run = weathernext_runs(DAY)[0]
    now = run.starts_at + 7 * HOUR
    monkeypatch.setattr(timezone, "now", lambda: now)
    live_plant(39.0, 35.0)
    monkeypatch.setattr(collection, "_wanted", lambda *_: iter([run]))
    calls = []

    def read(*args: object, day: date | None = None, **kwargs: object) -> ReadRun:
        calls.append(day)
        if day and len(calls) == 1:
            raise RuntimeError("interrupted")
        raise OpenMeteoError(BAD_INIT_TIME if day else NOT_READY, retryable=True)

    monkeypatch.setattr(collection, "read_apart", read)
    with pytest.raises(RuntimeError, match="interrupted"):
        deliver(run)
    connections.close_all()
    actor = MagicMock()
    assert collection.dispatch_centre_run(actor, now=now) == 1
    deliver(run)
    assert calls == [DAY - ONE_DAY, None]
    for delay in (1, 2, 4, 8, 15, 15):
        state = CentreRunState.objects.get()
        assert state.renewal_next_ask_at == now + delay * MINUTE
        assert state.broken_answers == 0
        assert not state.road_waits
        assert not state.point_refusals
        now += delay * MINUTE
        deliver(run)


def test_live_renewal_with_an_archive_gap_resumes_first_after_protection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run = weathernext_runs(DAY)[0]
    now = run.starts_at + 7 * HOUR
    monkeypatch.setattr(timezone, "now", lambda: now)
    live_point_feed(39.0, 35.0, "Europe/Istanbul", now)
    CentreRun.objects.create(
        source=run.source, starts_at=run.starts_at, day=DAY, gap="missing", read_at=now
    )
    monkeypatch.setattr(collection, "_wanted", lambda *_: iter([run, ensemble_run(DAY - ONE_DAY)]))
    reader = MagicMock(side_effect=OpenMeteoError(NOT_READY, retryable=True))
    monkeypatch.setattr(collection, "read_apart", reader)
    deliver(run)
    assert reader.call_args.kwargs["day"] == DAY - ONE_DAY
    for hour, minute in [(5, 21), (5, 30), (5, 46), (6, 20)]:
        now = now.replace(hour=hour, minute=minute)
        deliver(run)
        assert collection.next_run(now) != run
    assert reader.call_count == 1
    now = now.replace(minute=21)
    assert collection.next_run(now) == run
    deliver(run)
    assert reader.call_count == 2
    assert collection.next_run(now) != run
    assert not WeatherReceipt.objects.exists()


def test_clean_misses_share_a_poll_and_do_not_erase_a_broken_sibling(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run = weathernext_runs(DAY)[0]
    now = run.starts_at + 7 * HOUR
    monkeypatch.setattr(timezone, "now", lambda: now)
    live_plant(39.0, 35.0)
    calls = []

    def read(*args: object, day: date | None = None, **kwargs: object) -> ReadRun:
        nonlocal now
        now += timedelta(seconds=2)
        calls.append(day)
        raise OpenMeteoError(BAD_INIT_TIME if len(calls) in (3, 5) else NOT_READY, retryable=True)

    monkeypatch.setattr(collection, "read_apart", read)
    deliver(run)
    state = CentreRunState.objects.get()
    assert state.next_ask_at == state.renewal_next_ask_at
    for minutes in (1, 2):
        assert state.renewal_next_ask_at
        now = state.renewal_next_ask_at
        deliver(run)
        state.refresh_from_db()
        assert state.renewal_broken_answers == minutes
        assert state.renewal_next_ask_at == now - timedelta(seconds=2) + minutes * MINUTE
        assert state.broken_answers == 0
        assert state.next_ask_at == now + MINUTE
    assert calls == [DAY - ONE_DAY, None] * 3
