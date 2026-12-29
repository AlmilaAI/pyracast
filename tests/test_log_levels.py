import logging
from collections.abc import Callable
from datetime import datetime, time, timedelta
from typing import Any

import httpx
import pytest
from django.utils import timezone

from pyracast.background.clock import Clock
from pyracast.background.retry_policy import PROVIDER_JOB
from pyracast.epias import (
    AUTH_URL,
    TIMEZONE,
    EpiasCall,
    EpiasClient,
    EpiasCredentialsError,
    EpiasError,
)
from pyracast.metering import (
    market_admission,
    market_directory,
    market_prices,
    official_schedule_discovery,
    official_schedules,
    period_store,
)
from pyracast.metering import official_schedule_runtime as runtime
from pyracast.metering.directory_models import (
    DirectoryRefresh,
    DirectoryRefreshStatus,
    DirectoryScope,
)
from pyracast.metering.market_admission import reserve
from pyracast.metering.market_directory import (
    MAX_ATTEMPTS as DIRECTORY_MAX_ATTEMPTS,
)
from pyracast.metering.market_directory import (
    request_directory_refresh,
    run_market_directory_refresh,
)
from pyracast.metering.market_prices import collect_market_price, watch_market_prices
from pyracast.metering.market_priority import PRICE
from pyracast.metering.models import (
    EpiasJobStatus,
    MarketAccount,
    MarketPriceFeed,
    OfficialScheduleJob,
    PriceSeries,
    ScheduleDiscoveryJob,
)
from pyracast.metering.official_schedule_discovery import (
    enqueue_discovery,
    run_official_schedule_discovery,
)
from pyracast.metering.official_schedule_runtime import run_official_schedule_job
from pyracast.metering.official_schedule_scheduler import (
    DAY,
    queue_official_schedule_backfill,
)
from tests.support.domain import NOW
from tests.support.epias import PASSWORD, TICKET, USERNAME
from tests.support.metering import connected
from tests.support.official_schedule_jobs import (
    TODAY,
    JobProvider,
    manual_mapping,
    refused,
)
from tests.support.plant_operations import make_plant

pytestmark = pytest.mark.django_db(transaction=True)


@pytest.fixture(autouse=True)
def _deterministic_clock(
    monkeypatch: pytest.MonkeyPatch, retry_jitter: Callable[[int], None]
) -> None:
    monkeypatch.setattr(Clock, "elapsed", lambda _clock: 0.0)
    retry_jitter(0)


def _records_for(
    caplog: pytest.LogCaptureFixture, logger_name: str, event: str
) -> list[tuple[int, dict[str, Any]]]:
    return [
        (record.levelno, record.msg)
        for record in caplog.records
        if record.name == logger_name
        and isinstance(record.msg, dict)
        and record.msg.get("event") == event
    ]


def _price_client(handler: Callable[[httpx.Request], httpx.Response]) -> EpiasClient:
    return EpiasClient(
        httpx.Client(transport=httpx.MockTransport(handler)),
        username=USERNAME,
        password=PASSWORD,
    )


def test_official_schedule_runtime_logs_retry_yield_exhausted_and_unexpected_at_right_levels(
    monkeypatch: pytest.MonkeyPatch,
    pyracast_logs: pytest.LogCaptureFixture,
) -> None:
    system, plant = make_plant(monkeypatch, label="runtime-levels")
    provider = JobProvider()
    monkeypatch.setattr(official_schedules, "get_epias_client", lambda: provider)
    mapping = manual_mapping(system, plant)
    day = TODAY - DAY
    queue_official_schedule_backfill(system.admin, plant.pk, day, day, now=NOW)
    job = OfficialScheduleJob.objects.get(mapping=mapping, target_date=day)

    # 1. HTTP 429 with persisted retry -> WARNING with outcome=deferred.
    provider.error = refused("plan", 429)
    assert not run_official_schedule_job(job.pk, now=NOW)
    job.refresh_from_db()
    assert job.status == EpiasJobStatus.PENDING
    [(level, payload)] = _records_for(
        pyracast_logs, runtime.__name__, "official_schedule_fetch_failed"
    )
    assert level == logging.WARNING
    assert payload.get("outcome") == "deferred"

    # 2. market_account_unavailable yield with persisted retry -> INFO with outcome=yielded.
    pyracast_logs.clear()
    provider.error = EpiasError("market_account_unavailable")
    assert not run_official_schedule_job(job.pk, now=job.available_at)
    job.refresh_from_db()
    assert job.status == EpiasJobStatus.PENDING
    [(level, payload)] = _records_for(
        pyracast_logs, runtime.__name__, "official_schedule_fetch_failed"
    )
    assert level == logging.INFO
    assert payload.get("outcome") == "yielded"

    # 3. Credentials error -> ERROR even though retry is backed off.
    pyracast_logs.clear()
    provider.error = EpiasCredentialsError(
        "epias_credentials_rejected", call=EpiasCall.SIGN_IN, http_status=401
    )
    assert not run_official_schedule_job(job.pk, now=job.available_at)
    job.refresh_from_db()
    assert job.status == EpiasJobStatus.PENDING
    [(level, payload)] = _records_for(
        pyracast_logs, runtime.__name__, "official_schedule_fetch_failed"
    )
    assert level == logging.ERROR
    assert "outcome" not in payload

    # 4. Retryable 503 burns attempts until exhausted: WARNING while deferred, ERROR at end.
    provider.error = refused("plan", 503)
    levels: list[tuple[int, dict[str, Any]]] = []
    for _ in range(PROVIDER_JOB.max_attempts):
        pyracast_logs.clear()
        assert not run_official_schedule_job(job.pk, now=job.available_at)
        job.refresh_from_db()
        [(level, payload)] = _records_for(
            pyracast_logs, runtime.__name__, "official_schedule_fetch_failed"
        )
        levels.append((level, payload))
    assert [lvl for lvl, _ in levels[:-1]] == [logging.WARNING] * (PROVIDER_JOB.max_attempts - 1)
    assert all(msg.get("outcome") == "deferred" for _, msg in levels[:-1])
    assert levels[-1][0] == logging.ERROR
    assert "outcome" not in levels[-1][1]

    # 5. Unexpected non-EpiasError -> ERROR even when retry is scheduled.
    later = job.available_at + timedelta(hours=2)
    other_day = TODAY - 2 * DAY
    queue_official_schedule_backfill(system.admin, plant.pk, other_day, other_day, now=later)
    other_job = OfficialScheduleJob.objects.get(mapping=mapping, target_date=other_day)
    pyracast_logs.clear()

    def boom() -> None:
        raise RuntimeError("unexpected collector bug")

    provider.before_reply = boom
    assert not run_official_schedule_job(other_job.pk, now=later)
    [(level, payload)] = _records_for(
        pyracast_logs, runtime.__name__, "official_schedule_fetch_failed"
    )
    assert level == logging.ERROR
    assert payload.get("error_type") == "UnforeseenReadError"
    assert "outcome" not in payload
    assert "unexpected collector bug" not in str(payload)

    # 6. Plain EpiasError carrying a stored credentials error code still logs ERROR.
    other_job.refresh_from_db()
    provider.before_reply = lambda: None
    provider.error = EpiasError("epias_credentials_rejected", retryable=True)
    pyracast_logs.clear()
    assert not run_official_schedule_job(other_job.pk, now=other_job.available_at)
    [(level, payload)] = _records_for(
        pyracast_logs, runtime.__name__, "official_schedule_fetch_failed"
    )
    assert level == logging.ERROR
    assert "outcome" not in payload


def test_market_prices_logs_retry_yield_and_terminal_or_unexpected_errors(
    monkeypatch: pytest.MonkeyPatch,
    pyracast_logs: pytest.LogCaptureFixture,
) -> None:
    connected(monkeypatch)
    monkeypatch.setattr(period_store, "store", None)
    now = datetime.combine(TODAY, time(15, 0), TIMEZONE)
    watch_market_prices(now)
    feed = MarketPriceFeed.objects.get(series=PriceSeries.DAY_AHEAD)

    def next_ready(moment: datetime) -> datetime:
        feed.refresh_from_db()
        account = MarketAccount.objects.filter(pk=1).first()
        pause = account.provider_pause_until if account else None
        return max(moment, feed.available_at, pause or moment)

    def run_price(moment: datetime, client: EpiasClient) -> bool:
        assert reserve(moment, PRICE) == (PRICE, feed.pk)
        return collect_market_price(feed.pk, now=moment, client=client)

    def reply_status(status: int) -> EpiasClient:
        def handler(request: httpx.Request) -> httpx.Response:
            if str(request.url) == AUTH_URL:
                return httpx.Response(201, text=TICKET)
            return httpx.Response(status)

        return _price_client(handler)

    # 1. HTTP 429 with persisted retry -> WARNING with outcome=deferred.
    assert not run_price(now, reply_status(429))
    [(level, payload)] = _records_for(
        pyracast_logs, market_prices.__name__, "market_price_collection_failed"
    )
    assert level == logging.WARNING
    assert payload.get("outcome") == "deferred"

    # 2. market_account_unavailable yield -> INFO with outcome=yielded.
    now = next_ready(now)
    pyracast_logs.clear()

    class YieldingClient(JobProvider):
        def day_ahead_prices(self, *_args: Any, **_kwargs: Any) -> dict[Any, Any]:
            raise EpiasError("market_account_unavailable")

    assert not run_price(now, YieldingClient())
    [(level, payload)] = _records_for(
        pyracast_logs, market_prices.__name__, "market_price_collection_failed"
    )
    assert level == logging.INFO
    assert payload.get("outcome") == "yielded"

    # 3. Non-retryable 400 -> ERROR.
    now = next_ready(now)
    pyracast_logs.clear()
    assert not run_price(now, reply_status(400))
    [(level, payload)] = _records_for(
        pyracast_logs, market_prices.__name__, "market_price_collection_failed"
    )
    assert level == logging.ERROR
    assert "outcome" not in payload

    # 4. Schema/response changed (real parser refusal) -> ERROR.
    now = next_ready(now)
    pyracast_logs.clear()

    def bad_schema_handler(request: httpx.Request) -> httpx.Response:
        if str(request.url) == AUTH_URL:
            return httpx.Response(201, text=TICKET)
        return httpx.Response(200, json={"items": [{"date": "not-a-date", "price": "bad"}]})

    assert not run_price(now, _price_client(bad_schema_handler))
    [(level, payload)] = _records_for(
        pyracast_logs, market_prices.__name__, "market_price_collection_failed"
    )
    assert level == logging.ERROR
    assert "outcome" not in payload

    # 5. Unexpected RuntimeError -> ERROR and re-raised.
    now = next_ready(now)
    pyracast_logs.clear()

    class CrashingClient(JobProvider):
        def day_ahead_prices(self, *_args: Any, **_kwargs: Any) -> dict[Any, Any]:
            raise RuntimeError("price parser bug")

    with pytest.raises(RuntimeError, match="price parser bug"):
        run_price(now, CrashingClient())
    [(level, payload)] = _records_for(
        pyracast_logs, market_prices.__name__, "market_price_collection_failed"
    )
    assert level == logging.ERROR
    assert payload.get("error_type") == "RuntimeError"
    assert "price parser bug" not in str(payload)

    # 6. Lost permit on market_account_unavailable -> ERROR (not INFO yield).
    now = next_ready(now)
    pyracast_logs.clear()
    monkeypatch.setattr(market_admission, "finish_permit", lambda *_args, **_kwargs: False)
    assert not run_price(now, YieldingClient())
    [(level, payload)] = _records_for(
        pyracast_logs, market_prices.__name__, "market_price_collection_failed"
    )
    assert level == logging.ERROR
    assert "outcome" not in payload


def test_market_directory_logs_retry_yield_exhausted_429_and_terminal_errors(
    monkeypatch: pytest.MonkeyPatch,
    pyracast_logs: pytest.LogCaptureFixture,
) -> None:
    clock_now = NOW
    monkeypatch.setattr(timezone, "now", lambda: clock_now)

    def make_client(status: int, *, auth_status: int = 201) -> EpiasClient:
        def handler(request: httpx.Request) -> httpx.Response:
            if str(request.url) == AUTH_URL:
                return httpx.Response(auth_status, text=TICKET)
            return httpx.Response(status)

        return _price_client(handler)

    # 1. HTTP 429 persists retry for attempts 1..(MAX_ATTEMPTS - 1) as WARNING,
    #    and logs ERROR when attempt MAX_ATTEMPTS exhausts retries to FAILED.
    request_directory_refresh((DirectoryScope.REALTIME,), clock_now)
    refresh = DirectoryRefresh.objects.get(scope=DirectoryScope.REALTIME)
    seen: list[tuple[int, dict[str, Any], str]] = []
    for _ in range(DIRECTORY_MAX_ATTEMPTS):
        pyracast_logs.clear()
        assert not run_market_directory_refresh(refresh.pk, now=clock_now, client=make_client(429))
        refresh.refresh_from_db()
        [(level, payload)] = _records_for(
            pyracast_logs, market_directory.__name__, "market_directory_refresh_failed"
        )
        seen.append((level, payload, refresh.status))
        clock_now = refresh.available_at + timedelta(seconds=1)

    assert [lvl for lvl, _, _ in seen[:-1]] == [logging.WARNING] * (DIRECTORY_MAX_ATTEMPTS - 1)
    assert all(msg.get("outcome") == "deferred" for _, msg, _ in seen[:-1])
    assert all(status == DirectoryRefreshStatus.PENDING for _, _, status in seen[:-1])
    assert seen[-1][0] == logging.ERROR
    assert "outcome" not in seen[-1][1]
    assert seen[-1][2] == DirectoryRefreshStatus.FAILED

    # 2. market_account_unavailable yield with persisted retry -> INFO with outcome=yielded.
    clock_now = clock_now + timedelta(hours=2)
    request_directory_refresh((DirectoryScope.SETTLEMENT,), clock_now)
    settlement = DirectoryRefresh.objects.get(scope=DirectoryScope.SETTLEMENT)
    pyracast_logs.clear()

    class YieldingDirectoryClient(JobProvider):
        def list_settlement_plants(self, *, deadline: float | None = None) -> tuple[Any, ...]:
            raise EpiasError("market_account_unavailable")

    assert not run_market_directory_refresh(
        settlement.pk, now=clock_now, client=YieldingDirectoryClient()
    )
    settlement.refresh_from_db()
    assert settlement.status == DirectoryRefreshStatus.PENDING
    [(level, payload)] = _records_for(
        pyracast_logs, market_directory.__name__, "market_directory_refresh_failed"
    )
    assert level == logging.INFO
    assert payload.get("outcome") == "yielded"

    # 3. Credentials failure (401) -> terminal FAILED and ERROR.
    clock_now = settlement.available_at + timedelta(seconds=1)
    pyracast_logs.clear()
    assert not run_market_directory_refresh(
        settlement.pk, now=clock_now, client=make_client(200, auth_status=401)
    )
    settlement.refresh_from_db()
    assert settlement.status == DirectoryRefreshStatus.FAILED
    [(level, payload)] = _records_for(
        pyracast_logs, market_directory.__name__, "market_directory_refresh_failed"
    )
    assert level == logging.ERROR
    assert "outcome" not in payload

    # 4. Unexpected RuntimeError -> terminal FAILED, ERROR, and re-raised.
    clock_now = clock_now + timedelta(hours=2)
    request_directory_refresh((DirectoryScope.SETTLEMENT,), clock_now)
    crashed = DirectoryRefresh.objects.filter(scope=DirectoryScope.SETTLEMENT).order_by("-pk")[0]
    pyracast_logs.clear()

    class CrashingDirectoryClient(JobProvider):
        def list_settlement_plants(self, *, deadline: float | None = None) -> tuple[Any, ...]:
            raise RuntimeError("directory bug")

    with pytest.raises(RuntimeError, match="directory bug"):
        run_market_directory_refresh(crashed.pk, now=clock_now, client=CrashingDirectoryClient())
    crashed.refresh_from_db()
    assert crashed.status == DirectoryRefreshStatus.FAILED
    [(level, payload)] = _records_for(
        pyracast_logs, market_directory.__name__, "market_directory_refresh_failed"
    )
    assert level == logging.ERROR
    assert "directory bug" not in str(payload)

    # 5. Retryable 429 whose permit finish rolls back -> ERROR (retry was NOT persisted).
    clock_now = clock_now + timedelta(hours=2)
    request_directory_refresh((DirectoryScope.SETTLEMENT,), clock_now)
    rolled_back = DirectoryRefresh.objects.filter(scope=DirectoryScope.SETTLEMENT).order_by("-pk")[
        0
    ]
    pyracast_logs.clear()
    monkeypatch.setattr(market_admission, "finish_permit", lambda *_args, **_kwargs: False)
    assert not run_market_directory_refresh(rolled_back.pk, now=clock_now, client=make_client(429))
    [(level, payload)] = _records_for(
        pyracast_logs, market_directory.__name__, "market_directory_refresh_failed"
    )
    assert level == logging.ERROR
    assert "outcome" not in payload

    # 6. Lost permit before _finish update still logs ERROR (never silent).
    clock_now = clock_now + timedelta(hours=2)
    pyracast_logs.clear()
    monkeypatch.setattr(market_admission, "owns_permit", lambda *_args, **_kwargs: False)
    assert not run_market_directory_refresh(rolled_back.pk, now=clock_now, client=make_client(429))
    [(level, payload)] = _records_for(
        pyracast_logs, market_directory.__name__, "market_directory_refresh_failed"
    )
    assert level == logging.ERROR
    assert "outcome" not in payload


def test_official_schedule_discovery_logs_retry_yield_exhausted_and_terminal_errors(
    monkeypatch: pytest.MonkeyPatch,
    pyracast_logs: pytest.LogCaptureFixture,
) -> None:
    connected(monkeypatch)
    provider = JobProvider()
    monkeypatch.setattr(official_schedules, "get_epias_client", lambda: provider)
    enqueue_discovery(NOW)
    job = ScheduleDiscoveryJob.objects.get()

    # 1. HTTP 429 with persisted retry -> WARNING with outcome=deferred.
    provider.catalog_error = refused("plant_list", 429)
    assert not run_official_schedule_discovery(job.pk, now=NOW)
    job.refresh_from_db()
    assert job.status == EpiasJobStatus.PENDING
    [(level, payload)] = _records_for(
        pyracast_logs, official_schedule_discovery.__name__, "official_schedule_discovery_failed"
    )
    assert level == logging.WARNING
    assert payload.get("outcome") == "deferred"

    # 2. market_account_unavailable yield with persisted retry -> INFO with outcome=yielded.
    pyracast_logs.clear()
    provider.catalog_error = EpiasError("market_account_unavailable")
    assert not run_official_schedule_discovery(job.pk, now=job.available_at)
    job.refresh_from_db()
    assert job.status == EpiasJobStatus.PENDING
    [(level, payload)] = _records_for(
        pyracast_logs, official_schedule_discovery.__name__, "official_schedule_discovery_failed"
    )
    assert level == logging.INFO
    assert payload.get("outcome") == "yielded"

    # 3. Credentials error -> ERROR even though backed off to PENDING.
    pyracast_logs.clear()
    provider.catalog_error = EpiasCredentialsError(
        "epias_credentials_rejected", call=EpiasCall.SIGN_IN, http_status=401
    )
    assert not run_official_schedule_discovery(job.pk, now=job.available_at)
    job.refresh_from_db()
    assert job.status == EpiasJobStatus.PENDING
    [(level, payload)] = _records_for(
        pyracast_logs, official_schedule_discovery.__name__, "official_schedule_discovery_failed"
    )
    assert level == logging.ERROR
    assert "outcome" not in payload

    # 4. Retryable 503 until exhausted -> WARNING while deferred, ERROR when terminal FAILED.
    provider.catalog_error = refused("plant_list", 503)
    remaining = PROVIDER_JOB.max_attempts - job.attempts
    levels: list[tuple[int, dict[str, Any]]] = []
    for _ in range(remaining):
        pyracast_logs.clear()
        assert not run_official_schedule_discovery(job.pk, now=job.available_at)
        job.refresh_from_db()
        [(level, payload)] = _records_for(
            pyracast_logs,
            official_schedule_discovery.__name__,
            "official_schedule_discovery_failed",
        )
        levels.append((level, payload))
    assert [lvl for lvl, _ in levels[:-1]] == [logging.WARNING] * (remaining - 1)
    assert all(msg.get("outcome") == "deferred" for _, msg in levels[:-1])
    assert levels[-1][0] == logging.ERROR
    assert "outcome" not in levels[-1][1]
    assert job.status == EpiasJobStatus.FAILED
