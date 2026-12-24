import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from threading import Barrier, Event
from types import SimpleNamespace

import pytest
from django.core.exceptions import ValidationError
from django.db import OperationalError, close_old_connections, connection, transaction

from pyracast.background import clock as monotonic_clock
from pyracast.connections.contracts import ProviderData, ProviderError
from pyracast.connections.currency import binding_is_current
from pyracast.connections.models import ProviderAccount, SiteBinding
from pyracast.forecasts.jobs import collect as jobs
from pyracast.forecasts.jobs import publish as publication
from pyracast.forecasts.jobs.claim import LEASE_DURATION, Failure, Lease, claim, retry
from pyracast.forecasts.jobs.collect import persist_snapshot
from pyracast.forecasts.jobs.ready import pending_job_ids
from pyracast.forecasts.models import (
    CollectionJob,
    CollectionJobError,
    ForecastResult,
    ForecastSnapshot,
    RequestAttempt,
    RequestPurpose,
)
from pyracast.forecasts.quota import QuotaExceededError, reserve_request
from pyracast.forecasts.scheduler import enqueue_due
from pyracast.plants.approval import ReviewDecision, decide_review
from pyracast.regions.models import AuditEvent, Region
from tests.support.approvals import approve_region
from tests.support.domain import NOW, FakeAdapter, make_system, with_provider_site
from tests.support.jobs import calculate, collect, publish
from tests.support.providers import replace_key

pytestmark = pytest.mark.django_db(transaction=True)


def test_duplicate_delivery_publishes_one_immutable_vintage() -> None:
    with_provider_site(make_system(approved=True))
    job = CollectionJob.objects.get()
    assert collect(job.pk, FakeAdapter(), calculate, NOW)
    assert not collect(job.pk, FakeAdapter(), calculate, NOW)
    assert ForecastSnapshot.objects.count() == ForecastResult.objects.count() == 1
    assert RequestAttempt.objects.filter(purpose="forecast").count() == 1
    assert not pending_job_ids(NOW + timedelta(days=1))
    result = ForecastResult.objects.get()
    assert result.payload["energy_kwh_m2"] is None
    assert result.snapshot.issued_at is None


def test_interrupted_lease_can_be_reclaimed_and_old_owner_cannot_publish() -> None:
    with_provider_site(make_system(approved=True))
    job = CollectionJob.objects.get()
    first = claim(job.pk, NOW)
    assert first is not None
    assert claim(job.pk, NOW) is None
    assert pending_job_ids(NOW + LEASE_DURATION + timedelta(seconds=1)) == [job.pk]
    second = claim(job.pk, NOW + LEASE_DURATION + timedelta(seconds=1))
    assert second is not None
    assert first.token != second.token
    assert (
        persist_snapshot(first, ProviderData({}, ()), NOW + LEASE_DURATION + timedelta(seconds=1))
        is None
    )
    snapshot = persist_snapshot(
        second, ProviderData({"vintage": 2}, ()), NOW + LEASE_DURATION + timedelta(seconds=1)
    )
    assert snapshot is not None
    assert not publish(first, snapshot, {}, NOW + LEASE_DURATION + timedelta(seconds=1))
    retry(first, NOW, Failure(CollectionJobError.PROVIDER_FAILURE))
    assert publish(second, snapshot, {"valid": True}, NOW + LEASE_DURATION + timedelta(seconds=1))
    assert ForecastSnapshot.objects.get().raw_payload == {"vintage": 2}


def test_expired_lease_cannot_persist_or_publish_even_without_redelivery() -> None:
    with_provider_site(make_system(approved=True))
    job = CollectionJob.objects.get()
    lease = claim(job.pk, NOW)
    assert lease is not None
    snapshot = persist_snapshot(lease, ProviderData({}, ()), NOW)
    assert snapshot is not None
    assert (
        persist_snapshot(lease, ProviderData({}, ()), NOW + LEASE_DURATION + timedelta(seconds=1))
        is None
    )
    assert not publish(lease, snapshot, {}, NOW + LEASE_DURATION + timedelta(seconds=1))


def test_snapshot_reused_after_calculation_failure_without_second_provider_request() -> None:
    with_provider_site(make_system(approved=True))
    job = CollectionJob.objects.get()

    def fail(binding: SiteBinding, target_date: object, data: ProviderData) -> dict[str, object]:
        raise ValueError("invalid numerical inputs")

    assert not collect(job.pk, FakeAdapter(), fail, NOW)
    assert ForecastSnapshot.objects.count() == 1
    job.refresh_from_db()
    assert (job.status, job.last_error) == ("retry", "calculation_failure")
    assert claim(job.pk, NOW) is None
    assert collect(job.pk, FakeAdapter(), calculate, job.available_at)
    assert RequestAttempt.objects.filter(purpose="forecast").count() == 1


def test_estimated_actuals_snapshot_cannot_be_published_after_restart() -> None:
    with_provider_site(make_system(approved=True))
    job = CollectionJob.objects.get()
    lease = claim(job.pk, NOW)
    assert lease is not None
    snapshot = persist_snapshot(lease, ProviderData({}, (), source_kind="estimated_actuals"), NOW)
    assert snapshot is not None
    snapshot.refresh_from_db()
    assert snapshot.source_kind == "estimated_actuals"
    with pytest.raises(ValidationError):
        publish(lease, snapshot, {}, NOW)
    retry(lease, NOW, Failure(CollectionJobError.PROVIDER_UNEXPECTED_FAILURE))
    job.refresh_from_db()
    assert not collect(job.pk, FakeAdapter(), calculate, job.available_at)
    job.refresh_from_db()
    assert job.last_error == "invalid_source_kind"
    assert not ForecastResult.objects.exists()
    assert not RequestAttempt.objects.filter(purpose="forecast").exists()


def test_collection_reserves_quota_after_time_spent_claiming(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with_provider_site(make_system(approved=True))
    job = CollectionJob.objects.get()
    clock = [0.0]
    original_claim = claim

    def delayed_claim(job_id: int, now: object) -> Lease | None:
        assert isinstance(now, type(NOW))
        lease = original_claim(job_id, now)
        clock[0] = 2.0
        return lease

    monkeypatch.setattr(monotonic_clock, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    monkeypatch.setattr(jobs, "claim", delayed_claim)
    before_midnight = NOW.replace(hour=23, minute=59, second=59)
    assert collect(job.pk, FakeAdapter(), calculate, before_midnight)
    assert (
        RequestAttempt.objects.get(purpose="forecast").utc_day
        == (before_midnight + timedelta(days=1)).date()
    )


def test_provider_retries_consume_quota_and_fail_after_bounded_attempts() -> None:
    with_provider_site(make_system(approved=True))
    job = CollectionJob.objects.get()

    def fail() -> None:
        raise ProviderError("sensitive exception must not be stored")

    for _ in range(3):
        assert not collect(job.pk, FakeAdapter(fail), calculate, job.available_at)
        job.refresh_from_db()
    assert (job.status, job.last_error, job.attempts) == ("failed", "provider_failure", 3)
    assert RequestAttempt.objects.filter(purpose="forecast", outcome="failed").count() == 3
    assert not ForecastSnapshot.objects.exists()
    assert claim(job.pk, job.available_at) is None


def test_quota_backoff_survives_until_next_utc_day() -> None:
    system = with_provider_site(make_system(approved=True))
    ProviderAccount.objects.filter(pk=system.account.pk).update(daily_quota=1)
    job = CollectionJob.objects.get()
    assert not collect(job.pk, FakeAdapter(), calculate, NOW)
    job.refresh_from_db()
    assert job.status == "retry"
    assert job.available_at.isoformat() == "2026-11-10T00:02:00+00:00"
    assert job.last_error == "quota_exhausted"
    assert collect(job.pk, FakeAdapter(), calculate, job.available_at)


def test_quota_retry_after_midnight_waits_for_the_following_utc_day(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system = with_provider_site(make_system(approved=True))
    job = CollectionJob.objects.get()
    before_midnight = NOW.replace(hour=23, minute=59, second=59)
    after_midnight = before_midnight + timedelta(seconds=2)
    ProviderAccount.objects.filter(pk=system.account.pk).update(daily_quota=1)
    reserve_request(system.binding, after_midnight, purpose=RequestPurpose.VALIDATION)
    clock = [0.0]
    original_claim = claim

    def delayed_claim(job_id: int, now: datetime) -> Lease | None:
        lease = original_claim(job_id, now)
        clock[0] = 2.0
        return lease

    def reject_request() -> None:
        pytest.fail("An exhausted UTC-day budget must prevent provider access")

    monkeypatch.setattr(monotonic_clock, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    monkeypatch.setattr(jobs, "claim", delayed_claim)

    assert not collect(job.pk, FakeAdapter(reject_request), calculate, before_midnight)

    job.refresh_from_db()
    assert job.status == "retry"
    assert job.available_at.isoformat() == "2026-11-11T00:02:00+00:00"
    assert pending_job_ids(after_midnight) == []
    assert not RequestAttempt.objects.filter(purpose="forecast").exists()


@pytest.mark.parametrize("failure", ["provider", "calculation"])
def test_failure_backoff_starts_after_the_failed_operation_finishes(
    monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    with_provider_site(make_system(approved=True))
    job = CollectionJob.objects.get()
    clock = [0.0]
    monkeypatch.setattr(monotonic_clock, "time", SimpleNamespace(monotonic=lambda: clock[0]))

    def fail_provider() -> None:
        if failure == "provider":
            clock[0] = 90.0
            raise ProviderError("Provider failed after a delayed response")

    def fail_calculation(
        binding: SiteBinding, target_date: object, data: ProviderData
    ) -> dict[str, object]:
        clock[0] = 90.0
        raise ValueError("Calculation failed after processing the snapshot")

    assert not collect(job.pk, FakeAdapter(fail_provider), fail_calculation, NOW)

    job.refresh_from_db()
    assert job.status == "retry"
    delay = 330 if failure == "provider" else 150
    assert job.available_at == NOW + timedelta(seconds=delay)
    assert pending_job_ids(NOW + timedelta(seconds=90)) == []


@pytest.mark.parametrize("change", ["suspended", "revision", "credential", "disabled"])
def test_stale_binding_is_rejected_before_network(change: str) -> None:
    system = with_provider_site(make_system(approved=True))
    if change == "suspended":
        decide_review(system.admin, system.region.pk, ReviewDecision.SUSPEND, reason="Paused.")
    elif change == "revision":
        Region.objects.filter(pk=system.region.pk).update(revision=2)
    elif change == "credential":
        replace_key(system.admin, system.account.pk, "test-only-new-key")
    else:
        ProviderAccount.objects.filter(pk=system.account.pk).update(enabled=False)
    job = CollectionJob.objects.get()
    assert not collect(job.pk, FakeAdapter(), calculate, NOW)
    job.refresh_from_db()
    assert (job.status, job.last_error) == ("stale", "binding_not_current")
    assert RequestAttempt.objects.filter(purpose="forecast").count() == 0


def test_approval_change_during_network_prevents_publication_but_preserves_snapshot() -> None:
    system = with_provider_site(make_system(approved=True))
    job = CollectionJob.objects.get()

    def suspend() -> None:
        decide_review(system.admin, system.region.pk, ReviewDecision.SUSPEND, reason="Paused.")

    adapter = FakeAdapter(suspend)
    assert not collect(job.pk, adapter, calculate, NOW)
    assert ForecastSnapshot.objects.count() == 1
    assert ForecastResult.objects.count() == 0
    job.refresh_from_db()
    assert (job.status, job.last_error) == ("stale", "binding_not_current")


def test_stale_worker_fetch_cannot_overwrite_reclaimed_lease() -> None:
    with_provider_site(make_system(approved=True))
    job = CollectionJob.objects.get()

    def steal() -> None:
        CollectionJob.objects.filter(pk=job.pk).update(lease_token=uuid.uuid4())

    assert not collect(job.pk, FakeAdapter(steal), calculate, NOW)
    assert not ForecastSnapshot.objects.exists()


def test_an_expired_running_lease_is_reclaimed_and_naive_now_rejected() -> None:
    system = with_provider_site(make_system(approved=True))
    job = CollectionJob.objects.get()
    CollectionJob.objects.filter(pk=job.pk).update(
        status="running", lease_token=uuid.uuid4(), lease_expires_at=NOW
    )
    lease = claim(job.pk, NOW)
    assert lease is not None
    with pytest.raises(ValidationError):
        claim(job.pk, NOW.replace(tzinfo=None))
    retry(lease, NOW, Failure(CollectionJobError.PROVIDER_FAILURE))
    retry(lease, NOW, Failure(CollectionJobError.CALCULATION_FAILURE))
    job.refresh_from_db()
    assert job.last_error == "provider_failure"
    assert isinstance(lease, Lease)
    assert lease.binding.pk == system.binding.pk


def test_scheduler_deduplicates_the_morning_and_recovers_a_missed_slot() -> None:
    with_provider_site(make_system(approved=True))
    morning = NOW.replace(hour=5, minute=40) + timedelta(days=1)
    jobs = enqueue_due(morning)
    assert len(jobs) == 3
    assert enqueue_due(morning + timedelta(minutes=1)) == jobs
    scheduled = CollectionJob.objects.get(pk__in=jobs, endpoint="forecasts")
    assert scheduled.scheduled_for == morning
    assert scheduled.target_date.isoformat() == "2026-11-11"
    assert enqueue_due(morning + timedelta(hours=1)) == [scheduled.pk]
    following = morning + timedelta(days=1)
    recovered = enqueue_due(following + timedelta(hours=1))
    assert len(recovered) == 1
    next_job = CollectionJob.objects.get(pk=recovered[0])
    assert next_job.scheduled_for == following
    assert next_job.target_date.isoformat() == "2026-11-12"


def test_scheduler_ignores_unvalidated_bindings_and_future_first_slots() -> None:
    system = with_provider_site(make_system())
    Region.objects.filter(pk=system.region.pk).update(approved_binding=system.binding)
    assert enqueue_due(NOW) == []
    first_slot = NOW + timedelta(days=1)
    Region.objects.filter(pk=system.region.pk).update(
        status="approved", approved_revision=system.region.revision, approved_at=first_slot
    )
    assert enqueue_due(NOW) == []
    SiteBinding.objects.filter(pk=system.binding.pk).update(
        validated_at=NOW + timedelta(seconds=1), validated_credential_revision=1
    )
    first = CollectionJob.objects.create(
        binding=system.binding,
        target_date=first_slot.date() + timedelta(days=1),
        scheduled_for=first_slot,
        available_at=first_slot,
    )
    assert enqueue_due(NOW) == []
    assert enqueue_due(first_slot) == []
    assert list(CollectionJob.objects.values_list("pk", flat=True)) == [first.pk]
    next_morning = first_slot.replace(hour=5, minute=40) + timedelta(days=1)
    due = enqueue_due(next_morning)
    assert CollectionJob.objects.get(pk__in=due, endpoint="forecasts").scheduled_for == next_morning
    with pytest.raises(ValidationError):
        enqueue_due(NOW.replace(tzinfo=None))


def test_concurrent_quota_reservations_share_one_account_budget() -> None:
    system = with_provider_site(make_system())
    ProviderAccount.objects.filter(pk=system.account.pk).update(daily_quota=1)
    barrier = Barrier(2)

    def reserve() -> bool:
        close_old_connections()
        try:
            barrier.wait(timeout=10)
            reserve_request(system.binding, NOW, purpose=RequestPurpose.FORECAST)
            return True
        except QuotaExceededError:
            return False
        finally:
            connection.close()

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(reserve), pool.submit(reserve)]
        assert sorted(future.result(timeout=15) for future in futures) == [False, True]
    assert RequestAttempt.objects.count() == 1


def test_concurrent_approvals_share_atomic_first_job() -> None:
    system = with_provider_site(make_system(approved=True))
    CollectionJob.objects.all().delete()
    Region.objects.filter(pk=system.region.pk).update(
        status="pending", approved_binding=None, approved_revision=None, approved_at=None
    )
    AuditEvent.objects.filter(action="region_approved").delete()
    barrier = Barrier(2)

    def approve() -> int:
        close_old_connections()
        try:
            barrier.wait(timeout=10)
            job = approve_region(
                system.admin, system.region.pk, system.binding.pk, NOW, verified_market_code=False
            ).job
            assert job is not None
            return job.pk
        finally:
            connection.close()

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(approve), pool.submit(approve)]
        assert len({future.result(timeout=15) for future in futures}) == 1
    assert CollectionJob.objects.count() == 1
    assert AuditEvent.objects.filter(action="region_approved").count() == 1


def test_concurrent_job_claims_have_a_single_lease_owner() -> None:
    with_provider_site(make_system(approved=True))
    job = CollectionJob.objects.get()
    barrier = Barrier(2)

    def acquire() -> Lease | None:
        close_old_connections()
        try:
            barrier.wait(timeout=10)
            return claim(job.pk, NOW)
        finally:
            connection.close()

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(acquire), pool.submit(acquire)]
        assert sum(future.result(timeout=15) is not None for future in futures) == 1


def test_publication_rejects_snapshot_from_another_job() -> None:
    system = with_provider_site(make_system(approved=True))
    first = CollectionJob.objects.get()
    morning = NOW.replace(hour=5, minute=40) + timedelta(days=1)
    first.scheduled_for = morning - timedelta(minutes=1)
    first.save(update_fields=["scheduled_for"])
    other = CollectionJob.objects.create(
        binding=system.binding,
        scheduled_for=morning,
        target_date=first.target_date + timedelta(days=1),
        available_at=morning,
    )
    first_lease = claim(first.pk, first.scheduled_for)
    other_lease = claim(other.pk, morning)
    assert first_lease is not None
    assert other_lease is not None
    snapshot = persist_snapshot(first_lease, ProviderData({}, ()), morning)
    assert snapshot is not None
    with pytest.raises(ValidationError):
        publish(other_lease, snapshot, {"wrong": True}, morning)
    assert not ForecastResult.objects.exists()
    other.refresh_from_db()
    assert other.status == "running"


def test_publication_holds_account_lock_against_credential_rotation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system = with_provider_site(make_system(approved=True))
    job = CollectionJob.objects.get()
    lease = claim(job.pk, NOW)
    assert lease is not None
    snapshot = persist_snapshot(lease, ProviderData({}, ()), NOW)
    assert snapshot is not None
    account_checked = Event()
    rotation_blocked = Event()
    original = binding_is_current

    def checked(binding: SiteBinding) -> bool:
        current = original(binding)
        account_checked.set()
        assert rotation_blocked.wait(timeout=10)
        return current

    monkeypatch.setattr(publication, "binding_is_current", checked)

    def publish_result() -> bool:
        close_old_connections()
        try:
            return publish(lease, snapshot, {"valid": True}, NOW)
        finally:
            connection.close()

    def rotate() -> None:
        close_old_connections()
        try:
            assert account_checked.wait(timeout=10)
            with transaction.atomic():
                with connection.cursor() as cursor:
                    cursor.execute("SET LOCAL lock_timeout = '100ms'")
                with pytest.raises(OperationalError):
                    replace_key(system.admin, system.account.pk, "test-only-new-key")
        finally:
            rotation_blocked.set()
            connection.close()

    with ThreadPoolExecutor(max_workers=2) as pool:
        published = pool.submit(publish_result)
        rotated = pool.submit(rotate)
        rotated.result(timeout=15)
        assert published.result(timeout=15)
    system.account.refresh_from_db()
    assert system.account.credential_revision == 1


def test_lease_expiration_includes_time_waiting_for_publication_locks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with_provider_site(make_system(approved=True))
    job = CollectionJob.objects.get()
    lease = claim(job.pk, NOW)
    assert lease is not None
    snapshot = persist_snapshot(lease, ProviderData({}, ()), NOW)
    assert snapshot is not None
    ticks = iter([0.0, LEASE_DURATION.total_seconds() + 1])
    monkeypatch.setattr(monotonic_clock, "time", SimpleNamespace(monotonic=lambda: next(ticks)))
    assert not publish(lease, snapshot, {}, NOW)
    assert not ForecastResult.objects.exists()
