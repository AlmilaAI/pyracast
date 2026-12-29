import logging
import uuid
from contextlib import ExitStack
from datetime import datetime, timedelta
from typing import Any

import psycopg.errors
import pytest
from django.db import OperationalError, connection, transaction
from django.db.models import Model
from django.test.utils import CaptureQueriesContext

from pyracast.background.clock import Clock
from pyracast.background.deadlines import (
    DATABASE_LOCK_SECONDS,
    DATABASE_STATEMENT_SECONDS,
    LEASE,
    TIME_LIMIT,
)
from pyracast.epias import TIMEZONE, EpiasPlant
from pyracast.metering import jobs as metering_jobs
from pyracast.metering.collection_models import MeterSubscription
from pyracast.metering.market_priority import METER, due_requirements
from pyracast.metering.models import (
    EpiasCollectionJob,
    EpiasConnection,
    EpiasJobError,
    EpiasJobStatus,
    EpiasSnapshot,
    MeterPublication,
    MeterReceipt,
)
from pyracast.metering.subscriptions import _periods_to_copy
from pyracast.plants.models import Plant
from pyracast.regions.models import Region
from tests.support.concurrency import (
    committed_elsewhere,
    row_locked_elsewhere,
    short_lock_timeout,
)
from tests.support.domain import NOW, System
from tests.support.meter_acquisition import MemoryPeriods, install_store, ready_projection
from tests.support.metering import connected, day_data, foreground_jobs_ready_at

pytestmark = pytest.mark.django_db(transaction=True)

SECOND = timedelta(seconds=1)
# Far from real wall clock to ensure _publish relies strictly on Clock.now().
SYNTHETIC_NOW = datetime(2031, 6, 15, 22, 0, tzinfo=TIMEZONE)


def _db_error(cause: BaseException, message: str = "db error") -> OperationalError:
    error = OperationalError(message)
    error.__cause__ = cause
    return error


def _ready_job(
    monkeypatch: pytest.MonkeyPatch,
    *,
    at: datetime = NOW,
) -> tuple[System, Plant, EpiasConnection, MeterSubscription, EpiasCollectionJob, MemoryPeriods]:
    system, plant, linked = connected(monkeypatch)
    job = foreground_jobs_ready_at(linked, at)[0]
    store = install_store(monkeypatch)
    assert job.requirement_id is not None
    siblings = list(
        due_requirements(at)
        .filter(background=False)
        .exclude(pk=job.requirement_id)
        .order_by("available_at", "pk")
    )
    ready_projection(
        store,
        job,
        day_data(EpiasPlant(**job.provider_plant), job.target_date),
        at,
        competing=[(METER, req.pk) for req in siblings],
        expect_next=(METER, siblings[0].pk),
    )
    assert job.subscription_id is not None
    sub = MeterSubscription.objects.get(pk=job.subscription_id)
    return system, plant, linked, sub, job, store


def _lock_target(
    target: str,
    system: System,
    plant: Plant,
    linked: EpiasConnection,
    sub: MeterSubscription,
    job: EpiasCollectionJob,
) -> tuple[type[Model], int]:
    targets: dict[str, tuple[type[Model], int]] = {
        "region": (Region, system.region.pk),
        "plant": (Plant, plant.pk),
        "connection": (EpiasConnection, linked.pk),
        "subscription": (MeterSubscription, sub.pk),
        "job": (EpiasCollectionJob, job.pk),
    }
    return targets[target]


def _finish_logs(logs: pytest.LogCaptureFixture, event: str, job_id: int) -> list[tuple[int, str]]:
    prefix = f"{event} kind=collect_epias job_id={job_id} "
    return [
        (record.levelno, record.getMessage())
        for record in logs.records
        if record.getMessage().startswith(prefix)
    ]


@pytest.mark.parametrize("target", ["region", "plant", "connection", "subscription", "job"])
def test_transient_lock_on_each_target_recovers_on_first_retry(
    monkeypatch: pytest.MonkeyPatch,
    pyracast_logs: pytest.LogCaptureFixture,
    target: str,
) -> None:
    system, plant, linked, sub, job, _ = _ready_job(monkeypatch)
    lease = metering_jobs.claim_epias_job(job.pk, NOW)
    assert lease is not None
    model, pk = _lock_target(target, system, plant, linked, sub, job)
    delays: list[float] = []

    with ExitStack() as locks:
        locks.enter_context(row_locked_elsewhere(model, pk))

        def release_during_backoff(delay: float) -> None:
            delays.append(delay)
            assert not connection.in_atomic_block
            # Earlier parent locks were rolled back before sleeping.
            if target != "region":
                region_pk = committed_elsewhere(
                    lambda: (
                        Region.objects.select_for_update(nowait=True).get(pk=system.region.pk).pk
                    )
                )
                assert region_pk == system.region.pk
            locks.close()

        with short_lock_timeout():
            assert metering_jobs._publish(lease, Clock(NOW + SECOND), wait=release_during_backoff)

    job.refresh_from_db()
    assert delays == [0.25]
    assert (job.status, job.attempts, job.lease_token, job.lease_expires_at) == (
        EpiasJobStatus.SUCCEEDED,
        1,
        None,
        None,
    )
    assert EpiasSnapshot.objects.filter(job=job).count() == 1
    assert _finish_logs(pyracast_logs, "job_finish_recovered", job.pk) == [
        (
            logging.INFO,
            f"job_finish_recovered kind=collect_epias job_id={job.pk} "
            "error_type=LockNotAvailable retries=1",
        )
    ]
    assert _finish_logs(pyracast_logs, "job_finish_contended", job.pk) == []


def test_recovers_on_second_retry_and_uses_nowait_only_on_retries(
    monkeypatch: pytest.MonkeyPatch,
    pyracast_logs: pytest.LogCaptureFixture,
) -> None:
    system, _, _, _, job, _ = _ready_job(monkeypatch)
    lease = metering_jobs.claim_epias_job(job.pk, NOW)
    assert lease is not None
    delays: list[float] = []

    with ExitStack() as locks:
        locks.enter_context(row_locked_elsewhere(Region, system.region.pk))

        def release_on_second(delay: float) -> None:
            delays.append(delay)
            if len(delays) == 2:
                locks.close()

        with CaptureQueriesContext(connection) as queries, short_lock_timeout():
            assert metering_jobs._publish(lease, Clock(NOW + SECOND), wait=release_on_second)

    for_update_sql = [q["sql"] for q in queries.captured_queries if "FOR UPDATE" in q["sql"]]
    # Attempt 1: 1 Region (timed out, blocking).
    # Attempt 2: 1 Region (NOWAIT).
    # Attempt 3: 5 locks (all NOWAIT, subscription keeps OF "self").
    assert len(for_update_sql) == 7
    assert "NOWAIT" not in for_update_sql[0]
    assert all("NOWAIT" in sql for sql in for_update_sql[1:])
    assert any('FOR UPDATE OF "metering_metersubscription" NOWAIT' in sql for sql in for_update_sql)
    assert delays == [0.25, 1.0]
    assert _finish_logs(pyracast_logs, "job_finish_recovered", job.pk) == [
        (
            logging.INFO,
            f"job_finish_recovered kind=collect_epias job_id={job.pk} "
            "error_type=LockNotAvailable retries=2",
        )
    ]


@pytest.mark.parametrize("target", ["region", "plant", "connection", "subscription"])
def test_persistent_parent_lock_defers_cleanly_preserving_non_defer_fields(
    monkeypatch: pytest.MonkeyPatch,
    pyracast_logs: pytest.LogCaptureFixture,
    target: str,
) -> None:
    system, plant, linked, sub, job, _ = _ready_job(monkeypatch)
    lease = metering_jobs.claim_epias_job(job.pk, NOW)
    assert lease is not None
    before = EpiasCollectionJob.objects.get(pk=job.pk)
    model, pk = _lock_target(target, system, plant, linked, sub, job)
    delays: list[float] = []
    publish_at = NOW + SECOND

    with row_locked_elsewhere(model, pk), short_lock_timeout():
        assert not metering_jobs._publish(lease, Clock(publish_at), wait=delays.append)

    job.refresh_from_db()
    assert delays == [0.25, 1.0]
    assert (
        job.status,
        job.attempts,
        job.active_meter_request_id,
        job.dispatched_at,
        job.lease_token,
        job.lease_expires_at,
    ) == (EpiasJobStatus.PENDING, 0, None, None, None, None)
    assert (
        publish_at + timedelta(seconds=30) <= job.available_at <= publish_at + timedelta(seconds=60)
    )
    # Non-defer fields stay untouched.
    assert (
        job.last_error,
        job.attempt_ended_at,
        job.receipt_id,
        job.requirement_id,
        job.last_call,
        job.last_call_status,
        job.scheduled_for,
        job.retry_until,
    ) == (
        before.last_error,
        before.attempt_ended_at,
        before.receipt_id,
        before.requirement_id,
        before.last_call,
        before.last_call_status,
        before.scheduled_for,
        before.retry_until,
    )
    assert not EpiasSnapshot.objects.filter(job=job).exists()
    assert _finish_logs(pyracast_logs, "job_finish_contended", job.pk) == [
        (
            logging.WARNING,
            f"job_finish_contended kind=collect_epias job_id={job.pk} "
            "error_type=LockNotAvailable retries=2 outcome=deferred",
        )
    ]
    assert metering_jobs.run_epias_job(job.pk, now=job.available_at)
    job.refresh_from_db()
    assert job.status == EpiasJobStatus.SUCCEEDED


def test_locked_job_row_uses_skip_locked_and_falls_back_to_lease_expiry(
    monkeypatch: pytest.MonkeyPatch,
    pyracast_logs: pytest.LogCaptureFixture,
) -> None:
    _, _, _, _, job, _ = _ready_job(monkeypatch)
    lease = metering_jobs.claim_epias_job(job.pk, NOW)
    assert lease is not None
    delays: list[float] = []

    with (
        CaptureQueriesContext(connection) as queries,
        row_locked_elsewhere(EpiasCollectionJob, job.pk),
        short_lock_timeout(),
    ):
        assert not metering_jobs._publish(lease, Clock(NOW + SECOND), wait=delays.append)

    assert any(
        'FOR UPDATE OF "metering_epiascollectionjob" SKIP LOCKED' in q["sql"]
        for q in queries.captured_queries
    )

    job.refresh_from_db()
    assert delays == [0.25, 1.0]
    assert (job.status, job.attempts, job.lease_token, job.lease_expires_at) == (
        EpiasJobStatus.RUNNING,
        1,
        lease.token,
        lease.job.lease_expires_at,
    )
    assert _finish_logs(pyracast_logs, "job_finish_contended", job.pk) == [
        (
            logging.WARNING,
            f"job_finish_contended kind=collect_epias job_id={job.pk} "
            "error_type=LockNotAvailable retries=2 outcome=lease_fallback",
        )
    ]
    assert metering_jobs.run_epias_job(job.pk, now=NOW + LEASE + SECOND)
    job.refresh_from_db()
    assert job.status == EpiasJobStatus.SUCCEEDED


def test_defer_after_lost_leases_resets_attempts_and_keeps_period_uncopied(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant, _, sub, job, _ = _ready_job(monkeypatch)
    assert plant.current_configuration is not None
    at = NOW
    # Four genuinely lost leases bring attempts to 4; fifth claim sets attempts=5.
    for _ in range(4):
        assert metering_jobs.claim_epias_job(job.pk, at) is not None
        at += LEASE + SECOND
    fifth = metering_jobs.claim_epias_job(job.pk, at)
    assert fifth is not None
    assert fifth.job.attempts == 5

    with row_locked_elsewhere(Region, system.region.pk), short_lock_timeout():
        assert not metering_jobs._publish(fifth, Clock(at + SECOND), wait=lambda _d: None)

    job.refresh_from_db()
    assert (job.status, job.attempts) == (EpiasJobStatus.PENDING, 0)
    assert (job.target_date, job.period_end_day or job.target_date) in _periods_to_copy(
        sub, plant.current_configuration, at + SECOND
    )
    assert metering_jobs.run_epias_job(job.pk, now=job.available_at)
    job.refresh_from_db()
    assert (job.status, job.attempts) == (EpiasJobStatus.SUCCEEDED, 1)
    assert EpiasSnapshot.objects.filter(job=job).count() == 1


def test_five_genuinely_lost_leases_still_exhaust_attempts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, _, _, _, job, _ = _ready_job(monkeypatch)
    at = NOW
    for _ in range(5):
        assert metering_jobs.claim_epias_job(job.pk, at) is not None
        at += LEASE + SECOND
    assert metering_jobs.claim_epias_job(job.pk, at) is None
    job.refresh_from_db()
    assert (job.status, job.last_error) == (
        EpiasJobStatus.FAILED,
        EpiasJobError.ATTEMPTS_EXHAUSTED,
    )


def test_ownership_lost_during_retry_backoff_does_not_overwrite_new_owner(
    monkeypatch: pytest.MonkeyPatch,
    pyracast_logs: pytest.LogCaptureFixture,
) -> None:
    system, _, _, _, job, _ = _ready_job(monkeypatch)
    first = metering_jobs.claim_epias_job(job.pk, NOW)
    assert first is not None
    second_token: list[uuid.UUID] = []

    with ExitStack() as locks:
        locks.enter_context(row_locked_elsewhere(Region, system.region.pk))

        def reclaim_during_backoff(_delay: float) -> None:
            locks.close()
            reclaimed = metering_jobs.claim_epias_job(job.pk, NOW + LEASE + SECOND)
            assert reclaimed is not None
            second_token.append(reclaimed.token)

        with short_lock_timeout():
            assert not metering_jobs._publish(
                first, Clock(NOW + SECOND), wait=reclaim_during_backoff
            )

    job.refresh_from_db()
    assert (job.status, job.lease_token, job.attempts) == (
        EpiasJobStatus.RUNNING,
        second_token[0],
        2,
    )
    assert _finish_logs(pyracast_logs, "job_finish_contended", job.pk) == [
        (
            logging.WARNING,
            f"job_finish_contended kind=collect_epias job_id={job.pk} "
            "error_type=LockNotAvailable retries=1 outcome=ownership_lost",
        )
    ]


def test_ownership_lost_in_defer_when_job_superseded_or_deleted(
    monkeypatch: pytest.MonkeyPatch,
    pyracast_logs: pytest.LogCaptureFixture,
) -> None:
    system, _, linked, _, job, _ = _ready_job(monkeypatch)
    lease = metering_jobs.claim_epias_job(job.pk, NOW)
    assert lease is not None

    with ExitStack() as locks:
        locks.enter_context(row_locked_elsewhere(Region, system.region.pk))

        def supersede_on_second_wait(delay: float) -> None:
            if delay == 1.0:
                locks.close()
                committed_elsewhere(linked.supersede_open_jobs)
                locks.enter_context(row_locked_elsewhere(Region, system.region.pk))

        with short_lock_timeout():
            assert not metering_jobs._publish(
                lease, Clock(NOW + SECOND), wait=supersede_on_second_wait
            )

    job.refresh_from_db()
    assert job.status == EpiasJobStatus.SUPERSEDED
    assert _finish_logs(pyracast_logs, "job_finish_contended", job.pk) == [
        (
            logging.WARNING,
            f"job_finish_contended kind=collect_epias job_id={job.pk} "
            "error_type=LockNotAvailable retries=2 outcome=ownership_lost",
        )
    ]


def test_deleted_job_in_defer_contended_returns_ownership_lost(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, _, _, _, job, _ = _ready_job(monkeypatch)
    lease = metering_jobs.claim_epias_job(job.pk, NOW)
    assert lease is not None
    with transaction.atomic():
        EpiasCollectionJob.objects.filter(pk=job.pk).delete()

    assert not EpiasCollectionJob.objects.filter(pk=job.pk).exists()
    assert metering_jobs._defer_contended(lease, Clock(NOW + SECOND)) == "ownership_lost"


def test_run_epias_job_passes_elapsed_clock_to_claim(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, _, _, _, job, _ = _ready_job(monkeypatch)
    seen: list[datetime] = []
    original_claim = metering_jobs.claim_epias_job

    def capture_claim(job_id: int, now: datetime, **kwargs: Any) -> metering_jobs.EpiasLease | None:
        seen.append(now)
        return original_claim(job_id, now, **kwargs)

    # Simulate 2s spent in the initial dispatched_at read using Clock.now.
    original_now = Clock.now
    calls = 0

    def advancing_now(self: Clock) -> datetime:
        nonlocal calls
        calls += 1
        return self.entered + timedelta(seconds=2) if calls == 1 else original_now(self)

    monkeypatch.setattr(Clock, "now", advancing_now)
    monkeypatch.setattr(metering_jobs, "claim_epias_job", capture_claim)
    assert metering_jobs.run_epias_job(job.pk, now=NOW)
    assert seen == [NOW + timedelta(seconds=2)]


def test_publish_default_deadline_uses_injected_monotonic(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, _, _, _, job, _ = _ready_job(monkeypatch)
    lease = metering_jobs.claim_epias_job(job.pk, NOW)
    assert lease is not None
    # Monotonic scale far from time.monotonic(): if deadline used clock.started it would abort.
    waits: list[float] = []
    with ExitStack() as locks:
        locks.enter_context(row_locked_elsewhere(Region, system.region.pk))

        def release_first(delay: float) -> None:
            waits.append(delay)
            locks.close()

        with short_lock_timeout():
            assert metering_jobs._publish(
                lease,
                Clock(NOW + SECOND),
                monotonic=lambda: 1_000_000.0,
                wait=release_first,
            )
    assert waits == [0.25]


def test_budget_guards_for_initial_retry_and_fallback(
    monkeypatch: pytest.MonkeyPatch,
    pyracast_logs: pytest.LogCaptureFixture,
) -> None:
    system, _, _, _, job, _ = _ready_job(monkeypatch)
    lease = metering_jobs.claim_epias_job(job.pk, NOW)
    assert lease is not None

    # 1. Missing lease_expires_at returns False without locking.
    no_expiry = metering_jobs.EpiasLease(
        EpiasCollectionJob(pk=job.pk, lease_expires_at=None), lease.token
    )
    called = False
    original_lock = metering_jobs._locked_job

    def fail_if_locked(job_id: int, *, nowait: bool = False) -> EpiasCollectionJob | None:
        nonlocal called
        called = True
        return original_lock(job_id, nowait=nowait)

    with monkeypatch.context() as patch:
        patch.setattr(metering_jobs, "_locked_job", fail_if_locked)
        assert not metering_jobs._publish(no_expiry, Clock(NOW))
        assert not called

        # 2. Expired lease before initial publish returns False without locking.
        assert lease.job.lease_expires_at is not None
        assert not metering_jobs._publish(lease, Clock(lease.job.lease_expires_at))
        assert not called

        # 3. Remaining actor budget <= DATABASE_LOCK_SECONDS returns False without locking.
        assert not metering_jobs._publish(
            lease,
            Clock(NOW + SECOND),
            monotonic=lambda: 100.0,
            deadline=100.0 + DATABASE_LOCK_SECONDS,
        )
        assert not called

        # 3b. Positive but insufficient lease budget (<= DATABASE_LOCK_SECONDS) skips locking.
        short_lease = metering_jobs.EpiasLease(
            EpiasCollectionJob(
                pk=job.pk,
                lease_expires_at=NOW + SECOND + timedelta(seconds=DATABASE_LOCK_SECONDS),
            ),
            lease.token,
        )
        assert not metering_jobs._publish(short_lease, Clock(NOW + SECOND))
        assert not called

    # 4. Before sleep: remaining <= delay + DATABASE_STATEMENT_SECONDS skips sleep and defers.
    waits: list[float] = []
    with row_locked_elsewhere(Region, system.region.pk), short_lock_timeout():
        assert not metering_jobs._publish(
            lease,
            Clock(NOW + SECOND),
            monotonic=lambda: 0.0,
            deadline=DATABASE_STATEMENT_SECONDS + 0.25,
            wait=waits.append,
        )
    assert waits == []
    assert _finish_logs(pyracast_logs, "job_finish_contended", job.pk) == [
        (
            logging.WARNING,
            f"job_finish_contended kind=collect_epias job_id={job.pk} "
            "error_type=LockNotAvailable retries=0 outcome=deferred",
        )
    ]

    # 5. After sleep: remaining <= DATABASE_STATEMENT_SECONDS stops before retry and falls back.
    job.refresh_from_db()
    lease2 = metering_jobs.claim_epias_job(job.pk, job.available_at)
    assert lease2 is not None
    ticks = iter([0.0, 0.0, 1.0, 1.0 + DATABASE_STATEMENT_SECONDS])
    cur = 0.0

    def step_clock() -> float:
        nonlocal cur
        cur = next(ticks, cur)
        return cur

    waits2: list[float] = []
    with row_locked_elsewhere(Region, system.region.pk), short_lock_timeout():
        assert not metering_jobs._publish(
            lease2,
            Clock(job.available_at + SECOND),
            monotonic=step_clock,
            deadline=DATABASE_STATEMENT_SECONDS + 1.0,
            wait=waits2.append,
        )
    assert waits2 == [0.25]
    assert _finish_logs(pyracast_logs, "job_finish_contended", job.pk)[-1] == (
        logging.WARNING,
        f"job_finish_contended kind=collect_epias job_id={job.pk} "
        "error_type=LockNotAvailable retries=0 outcome=lease_fallback",
    )


def test_fallback_returns_ownership_lost_when_lease_expired_after_retry(
    monkeypatch: pytest.MonkeyPatch,
    pyracast_logs: pytest.LogCaptureFixture,
) -> None:
    _, _, _, _, job, _ = _ready_job(monkeypatch)
    lease = metering_jobs.claim_epias_job(job.pk, NOW)
    assert lease is not None
    assert lease.job.lease_expires_at is not None
    expired = metering_jobs._publish_fallback(
        lease,
        Clock(lease.job.lease_expires_at),
        expires_at=lease.job.lease_expires_at,
        monotonic=lambda: 0.0,
        deadline=TIME_LIMIT.total_seconds(),
    )
    assert expired == "ownership_lost"
    assert not pyracast_logs.records


def test_synthetic_clock_far_from_wall_clock_defers_and_publishes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, _, _, _, job, _ = _ready_job(monkeypatch, at=SYNTHETIC_NOW)
    lease = metering_jobs.claim_epias_job(job.pk, SYNTHETIC_NOW)
    assert lease is not None

    with row_locked_elsewhere(Region, system.region.pk), short_lock_timeout():
        assert not metering_jobs._publish(
            lease, Clock(SYNTHETIC_NOW + SECOND), wait=lambda _d: None
        )

    job.refresh_from_db()
    assert job.status == EpiasJobStatus.PENDING
    assert (
        SYNTHETIC_NOW + timedelta(seconds=31)
        <= job.available_at
        <= SYNTHETIC_NOW + timedelta(seconds=61)
    )
    assert metering_jobs.run_epias_job(job.pk, now=job.available_at)
    job.refresh_from_db()
    assert job.status == EpiasJobStatus.SUCCEEDED


def test_deadlock_detected_retries_and_logs_latest_error_type(
    monkeypatch: pytest.MonkeyPatch,
    pyracast_logs: pytest.LogCaptureFixture,
) -> None:
    _, _, _, _, job, _ = _ready_job(monkeypatch)
    lease = metering_jobs.claim_epias_job(job.pk, NOW)
    assert lease is not None
    original = metering_jobs._locked_job
    attempts = 0

    def flaky_lock(job_id: int, *, nowait: bool = False) -> EpiasCollectionJob | None:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise _db_error(psycopg.errors.LockNotAvailable("locked"))
        if attempts == 2:
            raise _db_error(psycopg.errors.DeadlockDetected("deadlock"))
        return original(job_id, nowait=nowait)

    monkeypatch.setattr(metering_jobs, "_locked_job", flaky_lock)
    assert metering_jobs._publish(lease, Clock(NOW + SECOND), wait=lambda _d: None)
    assert attempts == 3
    assert _finish_logs(pyracast_logs, "job_finish_recovered", job.pk) == [
        (
            logging.INFO,
            f"job_finish_recovered kind=collect_epias job_id={job.pk} "
            "error_type=DeadlockDetected retries=2",
        )
    ]


def test_post_lock_fk_contention_propagates_without_retry(
    monkeypatch: pytest.MonkeyPatch,
    pyracast_logs: pytest.LogCaptureFixture,
) -> None:
    _, _, _, _, job, _ = _ready_job(monkeypatch)
    job.refresh_from_db()
    assert job.requirement is not None
    assert job.requirement.receipt_id is not None
    receipt = MeterReceipt.objects.get(pk=job.requirement.receipt_id)
    publication = MeterPublication.objects.get(edition_id=receipt.edition_id)
    lease = metering_jobs.claim_epias_job(job.pk, NOW)
    assert lease is not None
    waits: list[float] = []

    with (
        row_locked_elsewhere(MeterPublication, publication.pk),
        short_lock_timeout(),
        pytest.raises(OperationalError) as exc_info,
    ):
        metering_jobs._publish(lease, Clock(NOW + SECOND), wait=waits.append)

    assert isinstance(exc_info.value.__cause__, psycopg.errors.LockNotAvailable)
    assert waits == []
    assert not EpiasSnapshot.objects.filter(job=job).exists()
    assert _finish_logs(pyracast_logs, "job_finish_recovered", job.pk) == []
    assert _finish_logs(pyracast_logs, "job_finish_contended", job.pk) == []


def test_non_contention_database_errors_propagate_everywhere(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, _, _, _, job, _ = _ready_job(monkeypatch)
    lease = metering_jobs.claim_epias_job(job.pk, NOW)
    assert lease is not None
    canceled = _db_error(psycopg.errors.QueryCanceled("canceled"))

    def raise_canceled(*_args: Any, **_kwargs: Any) -> None:
        raise canceled

    with monkeypatch.context() as patch:
        patch.setattr(metering_jobs, "_locked_job", raise_canceled)
        with pytest.raises(OperationalError):
            metering_jobs._publish(lease, Clock(NOW + SECOND), wait=lambda _d: None)

    with monkeypatch.context() as patch:
        patch.setattr(metering_jobs, "_last_stored_attempt", raise_canceled)
        with pytest.raises(OperationalError):
            metering_jobs._defer_contended(lease, Clock(NOW + SECOND))

    with monkeypatch.context() as patch:
        patch.setattr(EpiasCollectionJob.objects, "filter", raise_canceled)
        with pytest.raises(OperationalError):
            metering_jobs.run_epias_job(job.pk, now=NOW)
        with pytest.raises(OperationalError):
            metering_jobs.release_epias_dispatch(job.pk, NOW)


def test_defer_contended_returns_lease_fallback_on_lock_contention(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, _, _, _, job, _ = _ready_job(monkeypatch)
    lease = metering_jobs.claim_epias_job(job.pk, NOW)
    assert lease is not None

    def raise_deadlock(*_args: Any, **_kwargs: Any) -> int:
        raise _db_error(psycopg.errors.DeadlockDetected("deadlock"))

    monkeypatch.setattr(metering_jobs, "_last_stored_attempt", raise_deadlock)
    assert metering_jobs._defer_contended(lease, Clock(NOW + SECOND)) == "lease_fallback"


def test_run_epias_job_handles_initial_read_and_release_contention(
    monkeypatch: pytest.MonkeyPatch,
    pyracast_logs: pytest.LogCaptureFixture,
) -> None:
    system, _, _, _, job, _ = _ready_job(monkeypatch)
    contended = _db_error(psycopg.errors.LockNotAvailable("SECRET_TOKEN_XYZ"))

    # 1. Initial dispatched_at read contention returns False and logs exact claim contention.
    def fail_filter(*_args: Any, **_kwargs: Any) -> Any:
        raise contended

    with monkeypatch.context() as patch:
        patch.setattr(EpiasCollectionJob.objects, "filter", fail_filter)
        assert not metering_jobs.run_epias_job(job.pk, now=NOW)
    claim_logs = [
        (rec.levelno, rec.getMessage(), rec.exc_info)
        for rec in pyracast_logs.records
        if rec.getMessage().startswith("job_claim_contended ")
    ]
    assert claim_logs == [
        (
            logging.WARNING,
            f"job_claim_contended kind=collect_epias job_id={job.pk} error_type=LockNotAvailable",
            None,
        )
    ]

    # 2. release_epias_dispatch contention logs exact warning without raising or leaking error text.
    with monkeypatch.context() as patch:
        patch.setattr(EpiasCollectionJob.objects, "filter", fail_filter)
        metering_jobs.release_epias_dispatch(job.pk, NOW)
    release_logs = [
        (rec.levelno, rec.getMessage(), rec.exc_info)
        for rec in pyracast_logs.records
        if rec.getMessage().startswith("job_dispatch_release_contended ")
    ]
    assert release_logs == [
        (
            logging.WARNING,
            f"job_dispatch_release_contended kind=collect_epias job_id={job.pk} "
            "error_type=LockNotAvailable",
            None,
        )
    ]
    assert all("SECRET_TOKEN_XYZ" not in rec.getMessage() for rec in pyracast_logs.records)

    # 3. Claim contention clears the job's own dispatch mark via release_epias_dispatch.
    assert metering_jobs.reserve_epias_dispatch(job.pk, NOW)
    with monkeypatch.context() as patch:
        patch.setattr(
            metering_jobs,
            "claim_epias_job",
            lambda *_args, **_kwargs: (_ for _ in ()).throw(contended),
        )
        assert not metering_jobs.run_epias_job(job.pk, now=NOW)
    job.refresh_from_db()
    assert job.dispatched_at is None

    # 4. End-to-end run_epias_job recovers from transient lock during publish.
    delays: list[float] = []
    with ExitStack() as locks:
        original_claim = metering_jobs.claim_epias_job

        def lock_after_claim(*args: Any, **kwargs: Any) -> metering_jobs.EpiasLease | None:
            result = original_claim(*args, **kwargs)
            locks.enter_context(row_locked_elsewhere(Region, system.region.pk))
            return result

        def release_during_backoff(delay: float) -> None:
            delays.append(delay)
            locks.close()

        monkeypatch.setattr(metering_jobs, "claim_epias_job", lock_after_claim)
        with short_lock_timeout():
            assert metering_jobs.run_epias_job(job.pk, now=NOW, wait=release_during_backoff)
    assert delays == [0.25]


def test_normal_false_outcome_on_retry_logs_recovered_not_ownership_lost(
    monkeypatch: pytest.MonkeyPatch,
    pyracast_logs: pytest.LogCaptureFixture,
) -> None:
    system, _, _, _, job, store = _ready_job(monkeypatch)
    lease = metering_jobs.claim_epias_job(job.pk, NOW)
    assert lease is not None
    assert job.requirement is not None
    # Removing held receipt makes _publish return normal False (re-queued PENDING with BACK_OFF).
    store.receipts.clear()

    with ExitStack() as locks:
        locks.enter_context(row_locked_elsewhere(Region, system.region.pk))

        def release_during_backoff(_delay: float) -> None:
            locks.close()

        with short_lock_timeout():
            assert not metering_jobs._publish(
                lease, Clock(NOW + SECOND), wait=release_during_backoff
            )

    job.refresh_from_db()
    assert job.status == EpiasJobStatus.PENDING
    assert job.available_at >= NOW + timedelta(minutes=15)
    assert _finish_logs(pyracast_logs, "job_finish_recovered", job.pk) == [
        (
            logging.INFO,
            f"job_finish_recovered kind=collect_epias job_id={job.pk} "
            "error_type=LockNotAvailable retries=1",
        )
    ]
    assert _finish_logs(pyracast_logs, "job_finish_contended", job.pk) == []
