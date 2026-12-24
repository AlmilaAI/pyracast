from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, date, datetime, timedelta
from threading import Barrier
from typing import cast

import httpx
import pytest
from django.db import close_old_connections, connection

from pyracast.connections.contracts import ProviderData, ProviderError
from pyracast.connections.models import ProviderAccount, SiteBinding
from pyracast.forecasts.jobs.claim import Failure, claim, retry
from pyracast.forecasts.jobs.collect import persist_snapshot
from pyracast.forecasts.models import (
    CollectionJob,
    CollectionJobError,
    ForecastResult,
    ForecastSnapshot,
    RequestAttempt,
)
from pyracast.forecasts.scheduler import enqueue_due
from pyracast.local_time import local_day_bounds
from pyracast.providers import SolcastProvider
from tests.support.domain import NOW, FakeAdapter, make_system, with_provider_site
from tests.support.history_provider import HistoricalFixture, no_calculation
from tests.support.jobs import calculate, collect
from tests.support.providers import binding_for, replace_key

pytestmark = pytest.mark.django_db(transaction=True)
NIGHT = NOW.replace(hour=0)


def test_daily_actuals_request_archives_seven_completed_days_per_immutable_vintage() -> None:
    system = with_provider_site(make_system(approved=True))
    initial_forecast = CollectionJob.objects.get()
    enqueue_due(NIGHT)
    history = CollectionJob.objects.get(endpoint="estimated_actuals")
    provider = HistoricalFixture(NIGHT)
    assert collect(history.pk, provider, no_calculation, NIGHT)
    assert not collect(history.pk, provider, no_calculation, NIGHT)
    initial = ForecastSnapshot.objects.get(job=history)
    assert initial.source_kind == "estimated_actuals"
    assert len(initial.normalized_intervals) == 336
    assert initial.coverage_start == datetime(2026, 11, 1, 21, tzinfo=UTC)
    assert initial.coverage_end == datetime(2026, 11, 8, 21, tzinfo=UTC)
    assert initial.available_at is not None
    assert initial.available_at >= NIGHT
    assert not ForecastResult.objects.exists()
    assert RequestAttempt.objects.filter(purpose="estimated_actuals").count() == 1
    assert collect(initial_forecast.pk, FakeAdapter(), calculate, NOW)
    assert ForecastResult.objects.count() == 1
    enqueue_due(NIGHT + timedelta(days=1))
    tomorrow = CollectionJob.objects.get(
        endpoint="estimated_actuals", target_date=date(2026, 11, 9)
    )
    provider.now += timedelta(days=1)
    assert collect(tomorrow.pk, provider, no_calculation, provider.now)
    latest = ForecastSnapshot.objects.get(job=tomorrow)
    assert len(latest.normalized_intervals) == 336
    assert provider.days == [7, 7]
    initial.refresh_from_db()
    assert len(initial.normalized_intervals) == 336
    assert initial.raw_payload["synthetic"] is True
    assert latest.job.binding_id == system.binding.pk


def test_failed_initial_history_is_backfilled_again_next_day() -> None:
    with_provider_site(make_system(approved=True))
    enqueue_due(NIGHT)
    first = CollectionJob.objects.get(endpoint="estimated_actuals")

    def unavailable() -> None:
        raise ProviderError("private provider message")

    assert not collect(first.pk, HistoricalFixture(action=unavailable), no_calculation, NIGHT)
    enqueue_due(NIGHT + timedelta(days=1))
    next_job = CollectionJob.objects.get(
        endpoint="estimated_actuals", target_date=date(2026, 11, 9)
    )
    provider = HistoricalFixture(NIGHT + timedelta(days=1))
    assert collect(next_job.pk, provider, no_calculation, provider.now)
    assert provider.days == [7]
    assert RequestAttempt.objects.filter(purpose="estimated_actuals", outcome="failed").count() == 1
    assert len(ForecastSnapshot.objects.get().normalized_intervals) == 336


@pytest.mark.parametrize("endpoint", ["forecasts", "estimated_actuals"])
def test_successful_retry_clears_current_error_and_preserves_request_history(endpoint: str) -> None:
    with_provider_site(make_system(approved=True))
    enqueue_due(NIGHT)
    moment = NIGHT if endpoint == "estimated_actuals" else NOW
    job = CollectionJob.objects.get(endpoint=endpoint)

    def unavailable() -> None:
        raise ProviderError("private provider message")

    failing = (
        HistoricalFixture(action=unavailable)
        if endpoint == "estimated_actuals"
        else FakeAdapter(unavailable)
    )
    assert not collect(job.pk, failing, calculate, moment)
    job.refresh_from_db()
    assert job.status == "retry"
    assert job.last_error == "provider_failure"

    assert collect(job.pk, HistoricalFixture(job.available_at), calculate, job.available_at)
    job.refresh_from_db()
    assert job.status == "succeeded"
    assert job.last_error == ""
    assert job.attempts == 2
    assert list(
        RequestAttempt.objects.filter(job=job)
        .order_by("created_at", "pk")
        .values_list("outcome", flat=True)
    ) == ["failed", "succeeded"]
    assert ForecastSnapshot.objects.get(job=job).available_at is not None


def test_history_restart_reuses_saved_snapshot_without_request() -> None:
    with_provider_site(make_system(approved=True))
    enqueue_due(NIGHT)
    history = CollectionJob.objects.get(endpoint="estimated_actuals")
    lease = claim(history.pk, NIGHT)
    assert lease is not None
    data = HistoricalFixture().fetch_history(lease.binding, lease.target_date, 7)
    snapshot = persist_snapshot(lease, data, NIGHT)
    assert snapshot is not None
    retry(lease, NIGHT, Failure(CollectionJobError.PROVIDER_UNEXPECTED_FAILURE))
    history.refresh_from_db()
    assert collect(history.pk, FakeAdapter(), no_calculation, history.available_at)
    assert not RequestAttempt.objects.filter(job=history).exists()
    snapshot.refresh_from_db()
    assert snapshot.available_at is not None
    assert not ForecastResult.objects.exists()


def test_unsupported_and_mismatched_history_are_bounded_failures() -> None:
    with_provider_site(make_system(approved=True))
    enqueue_due(NIGHT)
    history = CollectionJob.objects.get(endpoint="estimated_actuals")
    assert not collect(history.pk, FakeAdapter(), no_calculation, NIGHT)
    history.refresh_from_db()
    assert history.last_error == "provider_failure"

    class Mismatched(HistoricalFixture):
        def fetch_history(self, binding: SiteBinding, target_date: date, days: int) -> ProviderData:
            return ProviderData({}, (), source_kind="forecast")

    assert not collect(history.pk, Mismatched(), no_calculation, history.available_at)
    history.refresh_from_db()
    assert history.last_error == "invalid_source_kind"
    assert not ForecastResult.objects.exists()


def test_daily_history_keeps_completed_seven_day_window_and_preserves_raw() -> None:
    system = with_provider_site(make_system(approved=True))
    enqueue_due(NIGHT)
    initial = CollectionJob.objects.get(endpoint="estimated_actuals")
    assert collect(initial.pk, HistoricalFixture(), no_calculation, NIGHT)
    next_time = NIGHT + timedelta(days=1)
    enqueue_due(next_time)
    next_job = CollectionJob.objects.get(
        endpoint="estimated_actuals", target_date=date(2026, 11, 9)
    )

    class Rolling(HistoricalFixture):
        def fetch_history(self, binding: SiteBinding, target_date: date, days: int) -> ProviderData:
            data = super().fetch_history(binding, target_date + timedelta(days=1), 9)
            return data

    assert collect(next_job.pk, Rolling(next_time), no_calculation, next_time)
    snapshot = ForecastSnapshot.objects.get(job=next_job)
    assert len(snapshot.normalized_intervals) == 336
    assert len(cast(list[object], snapshot.raw_payload["estimated_actuals"])) == 432
    assert snapshot.coverage_start == datetime(2026, 11, 2, 21, tzinfo=UTC)
    assert snapshot.coverage_end == datetime(2026, 11, 9, 21, tzinfo=UTC)
    assert snapshot.job.binding_id == system.binding.pk


@pytest.mark.parametrize(("days", "hours"), [(1, "13"), (7, "157")])
def test_solcast_actuals_requests_only_required_bounded_lookback(days: int, hours: str) -> None:

    def handle(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/rooftop_sites/site-1/estimated_actuals"
        assert dict(request.url.params) == {"format": "json", "hours": hours}
        assert request.headers["Authorization"] == "Bearer test-credential"
        return httpx.Response(200, json={"estimated_actuals": []})

    binding = binding_for()
    start, _ = local_day_bounds(NOW.date() - timedelta(days=days - 1), binding.timezone)
    data = SolcastProvider(httpx.MockTransport(handle), clock=lambda: NOW).fetch_history_window(
        binding, start, NOW, NOW
    )
    assert data.source_kind == "estimated_actuals"
    assert data.issued_at is None


def test_concurrent_daytime_schedulers_create_forecasts_without_history() -> None:
    with_provider_site(make_system(approved=True))
    barrier = Barrier(2)

    def enqueue() -> list[int]:
        close_old_connections()
        try:
            barrier.wait(timeout=10)
            return enqueue_due(NOW + timedelta(days=1))
        finally:
            connection.close()

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(enqueue), pool.submit(enqueue)]
        assert futures[0].result(timeout=15) == futures[1].result(timeout=15)
    assert CollectionJob.objects.filter(endpoint="forecasts").count() == 2
    assert CollectionJob.objects.filter(endpoint="estimated_actuals").count() == 0


def test_forecast_and_history_share_atomic_account_quota() -> None:
    system = with_provider_site(make_system(approved=True))
    forecast = CollectionJob.objects.get()
    CollectionJob.objects.filter(pk=forecast.pk).update(available_at=NIGHT, scheduled_for=NIGHT)
    enqueue_due(NIGHT)
    ids = list(CollectionJob.objects.values_list("pk", flat=True))
    ProviderAccount.objects.filter(pk=system.account.pk).update(daily_quota=2)
    barrier = Barrier(2)

    def run(job_id: int) -> bool:
        close_old_connections()
        try:
            barrier.wait(timeout=10)
            return collect(job_id, HistoricalFixture(), calculate, NIGHT)
        finally:
            connection.close()

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(run, job_id) for job_id in ids]
        assert sorted(future.result(timeout=15) for future in futures) == [False, True]
    assert RequestAttempt.objects.count() == 2
    assert (
        CollectionJob.objects.filter(
            status__in=("stale", "retry"),
            last_error__in=("quota_exhausted", "history_budget_reserved"),
        ).count()
        == 1
    )


def test_empty_initial_actuals_response_does_not_finish_backfill() -> None:
    with_provider_site(make_system(approved=True))
    enqueue_due(NIGHT)
    first = CollectionJob.objects.get(endpoint="estimated_actuals")

    class Empty(HistoricalFixture):
        def fetch_history(self, binding: SiteBinding, target_date: date, days: int) -> ProviderData:
            return ProviderData(
                {"estimated_actuals": []}, (), collected_at=NIGHT, source_kind="estimated_actuals"
            )

    assert collect(first.pk, Empty(), no_calculation, NIGHT)
    snapshot = ForecastSnapshot.objects.get(job=first)
    assert snapshot.coverage_start is None
    assert snapshot.coverage_end is None
    next_time = NIGHT + timedelta(days=1)
    enqueue_due(next_time)
    next_job = CollectionJob.objects.get(
        endpoint="estimated_actuals", target_date=date(2026, 11, 9)
    )
    provider = HistoricalFixture(next_time)
    assert collect(next_job.pk, provider, no_calculation, next_time)
    assert provider.days == [7]


def test_history_revalidation_rearms_stale_job_without_resetting_attempts() -> None:
    from pyracast.forecasts.validation import validate_binding

    system = with_provider_site(make_system(approved=True))
    enqueue_due(NIGHT)
    history = CollectionJob.objects.get(endpoint="estimated_actuals")
    replace_key(system.admin, system.account.pk, "test-only-revalidated-key")
    assert not collect(history.pk, HistoricalFixture(), no_calculation, NIGHT)
    history.refresh_from_db()
    assert history.status == "stale"
    validate_binding(system.admin, system.binding.pk, FakeAdapter(), NIGHT + timedelta(minutes=1))
    enqueue_due(NIGHT + timedelta(minutes=1))
    history.refresh_from_db()
    assert history.status == "pending"
    assert collect(history.pk, HistoricalFixture(), no_calculation, NIGHT + timedelta(minutes=1))
    assert RequestAttempt.objects.filter(job=history).count() == 1
