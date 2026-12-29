import logging
import time as time_module
from contextlib import ExitStack
from datetime import UTC, date, datetime, time, timedelta
from unittest.mock import patch

import psycopg.errors
import pytest
from django.conf import LazySettings
from django.db import OperationalError, connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from dramatiq.brokers.stub import StubBroker

from pyracast.accounts.authorization import Member as WorkspaceMember
from pyracast.accounts.models import Tenant
from pyracast.background.deadlines import DATABASE_STATEMENT_SECONDS, LEASE, TIME_LIMIT
from pyracast.background.retry_policy import METHOD_ISSUE
from pyracast.hosted_weather.models import (
    HostedRun,
    HostedRunWithdrawal,
    WithdrawalReplacementState,
)
from pyracast.method_forecasts import runtime
from pyracast.method_forecasts.models import MethodSlotJob, SlotStatus
from pyracast.method_forecasts.morning_turns import deliver_in_turn
from pyracast.method_forecasts.refresh_reads import refresh_plans
from pyracast.method_forecasts.runtime import deliver_method_issue
from pyracast.orchestration.dispatcher import phases
from pyracast.orchestration.kinds import register_actors
from pyracast.plants.capacity import Row
from pyracast.plants.models import (
    MethodIssue,
    MethodIssueOrigin,
    MethodIssueStatus,
    Plant,
)
from pyracast.regions.models import Region
from pyracast.trash import trash_region
from pyracast.update_clock import GATHER_QUIET
from pyracast.weather_centres.models import CentreRun
from pyracast.weather_centres.runs import (
    bid_run,
    cloud_run,
    ensemble_run,
    evening_run,
    morning_run,
    weathernext_runs,
)
from tests.support.centre_weather import keep
from tests.support.clouded_morning import SITE, clouded_plant
from tests.support.concurrency import (
    committed_elsewhere,
    row_locked_elsewhere,
    short_lock_timeout,
)
from tests.support.method_issues import enrol_capacity
from tests.support.morning import (
    AFTER,
    DAYS,
    MINUTE,
    REFERENCE,
    TICK,
    TODAY,
    TOMORROW,
    WINDOW,
    Morning,
    collect_point,
    morning_version,
)
from tests.support.morning import morning as morning
from tests.support.morning_history import (
    AFTER as REFRESH_AFTER,
)
from tests.support.morning_history import (
    REFERENCE as REFRESH_REFERENCE,
)
from tests.support.morning_history import (
    TODAY as REFRESH_TODAY,
)
from tests.support.morning_history import (
    TOMORROW as REFRESH_TOMORROW,
)
from tests.support.morning_history import (
    run_morning_schedule,
)

pytestmark = pytest.mark.django_db(transaction=True)

BID_TIME = datetime.combine(REFRESH_TODAY, time(7, 35), UTC)
RECORD_DAYS = 181


def finish_logs(logs: pytest.LogCaptureFixture, event: str, job_id: int) -> list[tuple[int, str]]:
    prefix = f"{event} kind=method job_id={job_id} "
    return [
        (record.levelno, record.getMessage())
        for record in logs.records
        if record.getMessage().startswith(prefix)
    ]


def open_morning_job(
    morning: Morning, at: datetime, *, check: datetime = WINDOW[0]
) -> MethodSlotJob:
    morning.cycle(at, deliver=False)
    collect_point(at, check)
    return morning.job()


def _dispatch_method(now: datetime, monkeypatch: pytest.MonkeyPatch) -> int:
    monkeypatch.setattr(timezone, "now", lambda: now)
    actors = register_actors(StubBroker())
    outcome = dict(phases(actors, now))["method"]()
    assert not outcome.error
    return outcome.published or 0


def _refresh_plant(monkeypatch: pytest.MonkeyPatch, settings: LazySettings) -> Plant:
    clouded_plant(monkeypatch, settings, RECORD_DAYS)
    plant = Plant.objects.select_related("region__tenant").get()
    seeded = keep(
        SITE,
        ensemble_run(REFRESH_TOMORROW),
        evening_run(REFRESH_TOMORROW),
        morning_run(REFRESH_TOMORROW),
        cloud_run(REFRESH_TOMORROW),
        *weathernext_runs(REFRESH_TOMORROW),
        *weathernext_runs(REFRESH_TODAY),
    )
    CentreRun.objects.filter(pk__in=[r.pk for r in seeded]).update(
        published_at=REFRESH_REFERENCE - 5 * MINUTE, read_at=REFRESH_REFERENCE - 4 * MINUTE
    )
    run_morning_schedule(plant, monkeypatch)
    return plant


def _open_bid_refresh(
    plant: Plant,
    monkeypatch: pytest.MonkeyPatch,
    *,
    include_after: bool = False,
    seed: bool = True,
) -> tuple[MethodSlotJob, datetime]:
    if seed:
        rows = list(keep(SITE, bid_run(REFRESH_TOMORROW), share=lambda _: 0.15))
        if include_after:
            rows.extend(keep(SITE, cloud_run(REFRESH_AFTER), share=lambda _: 0.18))
        CentreRun.objects.filter(pk__in=[row.pk for row in rows]).update(
            published_at=BID_TIME, read_at=BID_TIME
        )
    ready = BID_TIME + GATHER_QUIET
    assert _dispatch_method(ready, monkeypatch) >= 1
    job = MethodSlotJob.objects.filter(plant=plant, slot_at__gt=REFRESH_REFERENCE).get()
    return job, ready


def _live_issues(plant: Plant, day: date) -> list[MethodIssue]:
    return list(
        MethodIssue.objects.filter(
            plant=plant,
            target_date=day,
            origin=MethodIssueOrigin.LIVE,
            status=MethodIssueStatus.ISSUED,
        ).order_by("reference_at", "slot_at", "pk")
    )


def test_transient_region_lock_during_store_releases_tenant_and_recovers(
    morning: Morning,
    pyracast_logs: pytest.LogCaptureFixture,
) -> None:
    started = WINDOW[0] + TICK
    job = open_morning_job(morning, started)
    delays: list[float] = []
    held_once = False

    with ExitStack() as locks:

        def lock_region_before_store() -> None:
            nonlocal held_once
            if held_once:
                return
            held_once = True
            locks.enter_context(row_locked_elsewhere(Region, morning.system.region.pk))

        def release_during_backoff(delay: float) -> None:
            delays.append(delay)
            tenant_pk = committed_elsewhere(
                lambda: (
                    Tenant.objects.select_for_update(nowait=True)
                    .get(pk=morning.system.tenant.pk)
                    .pk
                )
            )
            assert tenant_pk == morning.system.tenant.pk
            locks.close()

        morning_version(morning, before_return=lock_region_before_store)
        with short_lock_timeout():
            assert deliver_method_issue(job.pk, wait=release_during_backoff) is True

    job.refresh_from_db()
    assert delays == [0.25]
    assert (job.status, job.attempts) == ("succeeded", 0)
    assert set(morning.rows().values_list("target_date", flat=True)) == set(DAYS)
    assert finish_logs(pyracast_logs, "job_finish_recovered", job.pk) == [
        (
            logging.INFO,
            f"job_finish_recovered kind=method job_id={job.pk} "
            "error_type=LockNotAvailable retries=1 stage=store",
        )
    ]
    assert finish_logs(pyracast_logs, "job_finish_contended", job.pk) == []


def test_persistent_region_lock_during_finish_preserves_partial_store_and_reclaims(
    morning: Morning,
    pyracast_logs: pytest.LogCaptureFixture,
) -> None:
    started = WINDOW[0] + TICK
    job = open_morning_job(morning, started)
    delays: list[float] = []
    compute_calls = 0

    with ExitStack() as locks:

        def hold_before_finish() -> None:
            nonlocal compute_calls
            compute_calls += 1
            # Call 1 computes ahead days (stored via _store); call 2 computes today (for _finish).
            if compute_calls == 2:
                locks.enter_context(row_locked_elsewhere(Region, morning.system.region.pk))

        morning_version(morning, before_return=hold_before_finish)
        with short_lock_timeout():
            assert deliver_method_issue(job.pk, wait=delays.append) is True

        job.refresh_from_db()
        assert delays == [0.25, 1.0]
        assert (
            job.status,
            job.attempts,
            job.last_error,
            job.lease_token,
            job.lease_expires_at,
        ) == ("retry", 0, "lock_contended", None, None)
        assert job.available_at == started + timedelta(seconds=5)
        assert job.check_retry is not None
        ahead_pks = dict(morning.rows().values_list("target_date", "pk"))
        assert set(ahead_pks) == {TOMORROW, AFTER}
        assert not morning.checks().exists()

    assert finish_logs(pyracast_logs, "job_finish_contended", job.pk) == [
        (
            logging.WARNING,
            f"job_finish_contended kind=method job_id={job.pk} "
            "error_type=LockNotAvailable retries=2 outcome=deferred stage=finish",
        )
    ]

    morning.now = job.available_at
    reclaim_calls = 0

    def count_reclaim() -> None:
        nonlocal reclaim_calls
        reclaim_calls += 1

    morning_version(morning, before_return=count_reclaim)
    assert deliver_method_issue(job.pk) is True
    job.refresh_from_db()
    assert reclaim_calls == 1
    assert (job.status, job.attempts, job.check_retry) == ("succeeded", 0, None)
    final_pks = dict(morning.rows().values_list("target_date", "pk"))
    assert set(final_pks) == set(DAYS)
    assert final_pks[TOMORROW] == ahead_pks[TOMORROW]
    assert final_pks[AFTER] == ahead_pks[AFTER]
    check = morning.checks().get()
    assert {entry["day"] for entry in check.issued} == {day.isoformat() for day in DAYS}


def test_persistent_region_lock_during_store_preserves_weather_checkpoint(
    morning: Morning,
    pyracast_logs: pytest.LogCaptureFixture,
) -> None:
    started = WINDOW[0] + TICK
    job = open_morning_job(morning, started)
    before_requests = len(morning.received)

    with ExitStack() as locks:
        morning_version(
            morning,
            before_return=lambda: locks.enter_context(
                row_locked_elsewhere(Region, morning.system.region.pk)
            ),
        )
        with short_lock_timeout():
            assert deliver_method_issue(job.pk, wait=lambda _: None) is True

    job.refresh_from_db()
    assert (job.status, job.attempts, job.last_error) == ("retry", 0, "lock_contended")
    assert job.check_retry is not None
    assert not morning.rows().exists()
    assert finish_logs(pyracast_logs, "job_finish_contended", job.pk) == [
        (
            logging.WARNING,
            f"job_finish_contended kind=method job_id={job.pk} "
            "error_type=LockNotAvailable retries=2 outcome=deferred stage=store",
        )
    ]

    morning.now = job.available_at
    morning_version(morning)
    assert deliver_method_issue(job.pk) is True
    job.refresh_from_db()
    assert (job.status, job.attempts) == ("succeeded", 0)
    assert len(morning.received) == before_requests
    assert set(morning.rows().values_list("target_date", flat=True)) == set(DAYS)


def test_deadlock_during_lock_acquisition_recovers_with_nowait(
    morning: Morning,
    pyracast_logs: pytest.LogCaptureFixture,
) -> None:
    started = WINDOW[0] + TICK
    job = open_morning_job(morning, started)
    morning_version(morning)

    original_lock = runtime.Scope.lock
    calls = 0

    def deadlock_once(
        self: runtime.Scope,
        verify: tuple[runtime.Lease, runtime.CheckAttempt | tuple[int, ...]] | None = None,
        *,
        nowait: bool = False,
    ) -> MethodSlotJob | None:
        nonlocal calls
        calls += 1
        # Call 1 is _claim; call 2 is _store attempt 0; call 3 is _store retry 1 (nowait=True).
        if calls == 2:
            assert not nowait
            error = OperationalError("deadlock detected")
            error.__cause__ = psycopg.errors.DeadlockDetected()
            raise error
        if calls == 3:
            assert nowait
        return original_lock(self, verify, nowait=nowait)

    morning.monkeypatch.setattr(runtime.Scope, "lock", deadlock_once)
    delays: list[float] = []
    assert deliver_method_issue(job.pk, wait=delays.append) is True

    job.refresh_from_db()
    assert delays == [0.25]
    assert (job.status, job.attempts) == ("succeeded", 0)
    assert set(morning.rows().values_list("target_date", flat=True)) == set(DAYS)
    assert finish_logs(pyracast_logs, "job_finish_recovered", job.pk) == [
        (
            logging.INFO,
            f"job_finish_recovered kind=method job_id={job.pk} "
            "error_type=DeadlockDetected retries=1 stage=store",
        )
    ]


def test_locked_region_and_job_falls_back_to_lease_expiry_and_reclaims(
    morning: Morning,
    pyracast_logs: pytest.LogCaptureFixture,
) -> None:
    started = WINDOW[-1] + TICK
    job = open_morning_job(morning, started, check=WINDOW[-1])

    with ExitStack() as locks:

        def hold_both() -> None:
            locks.enter_context(row_locked_elsewhere(Region, morning.system.region.pk))
            locks.enter_context(row_locked_elsewhere(MethodSlotJob, job.pk))

        morning_version(morning, before_return=hold_both)
        with short_lock_timeout(), CaptureQueriesContext(connection) as queries:
            assert deliver_method_issue(job.pk, wait=lambda _: None) is True

        job.refresh_from_db()
        assert (job.status, job.attempts) == ("running", 1)
        assert job.lease_token is not None
        assert job.lease_expires_at is not None
        expires_at = job.lease_expires_at

    assert any(
        "method_forecasts_methodslotjob" in q["sql"] and "FOR UPDATE SKIP LOCKED" in q["sql"]
        for q in queries
    )
    assert finish_logs(pyracast_logs, "job_finish_contended", job.pk) == [
        (
            logging.WARNING,
            f"job_finish_contended kind=method job_id={job.pk} "
            "error_type=LockNotAvailable retries=2 outcome=lease_fallback stage=store",
        )
    ]

    morning.now = expires_at
    morning_version(morning)
    assert deliver_method_issue(job.pk) is True
    job.refresh_from_db()
    assert (job.status, job.attempts) == ("succeeded", 1)
    assert set(morning.rows().values_list("target_date", flat=True)) == set(DAYS)


def test_expired_and_reclaimed_lease_while_contended_is_not_overwritten(
    morning: Morning,
    pyracast_logs: pytest.LogCaptureFixture,
) -> None:
    started = WINDOW[-1] + TICK
    job = open_morning_job(morning, started, check=WINDOW[-1])
    inserted: list[int] = []

    with ExitStack() as locks:
        morning_version(
            morning,
            before_return=lambda: locks.enter_context(
                row_locked_elsewhere(Region, morning.system.region.pk)
            ),
        )

        def steal_after_expiry(_delay: float) -> None:
            locks.close()
            job.refresh_from_db()
            assert job.lease_expires_at is not None
            morning.now = job.lease_expires_at
            morning_version(morning)
            assert committed_elsewhere(lambda: deliver_method_issue(job.pk)) is True
            inserted.extend(morning.rows().values_list("pk", flat=True))

        with short_lock_timeout():
            assert deliver_method_issue(job.pk, wait=steal_after_expiry) is True

    job.refresh_from_db()
    assert (job.status, job.attempts) == ("succeeded", 1)
    assert list(morning.rows().values_list("pk", flat=True)) == inserted
    assert finish_logs(pyracast_logs, "job_finish_contended", job.pk) == [
        (
            logging.WARNING,
            f"job_finish_contended kind=method job_id={job.pk} "
            "error_type=LockNotAvailable retries=0 outcome=ownership_lost stage=store",
        )
    ]


def test_trashed_region_discovered_on_retry_logs_ownership_lost(
    morning: Morning,
    pyracast_logs: pytest.LogCaptureFixture,
) -> None:
    started = WINDOW[0] + TICK
    job = open_morning_job(morning, started)

    with ExitStack() as locks:
        morning_version(
            morning,
            before_return=lambda: locks.enter_context(
                row_locked_elsewhere(Region, morning.system.region.pk)
            ),
        )

        def trash_during_backoff(_delay: float) -> None:
            locks.close()
            committed_elsewhere(
                lambda: trash_region(
                    WorkspaceMember(morning.system.member),
                    morning.system.tenant.pk,
                    morning.system.region.pk,
                )
            )

        with short_lock_timeout():
            assert deliver_method_issue(job.pk, wait=trash_during_backoff) is True

    job.refresh_from_db()
    assert (job.status, job.attempts) == ("running", 1)
    assert not morning.rows().exists()
    assert finish_logs(pyracast_logs, "job_finish_contended", job.pk) == [
        (
            logging.WARNING,
            f"job_finish_contended kind=method job_id={job.pk} "
            "error_type=LockNotAvailable retries=1 outcome=ownership_lost stage=store",
        )
    ]


@pytest.mark.parametrize("exhaust_after_wait", [False, True])
def test_actor_budget_stops_retries_and_defers_cleanly(
    morning: Morning,
    pyracast_logs: pytest.LogCaptureFixture,
    exhaust_after_wait: bool,
) -> None:
    started = WINDOW[0] + TICK
    job = open_morning_job(morning, started)
    near_limit = TIME_LIMIT.total_seconds() - DATABASE_STATEMENT_SECONDS
    clock = [10.0]
    delays: list[float] = []

    with ExitStack() as locks:

        def advance_and_hold() -> None:
            clock[0] = 10.0 + near_limit - (1.0 if exhaust_after_wait else 0.1)
            locks.enter_context(row_locked_elsewhere(Region, morning.system.region.pk))

        def slow_wait(delay: float) -> None:
            delays.append(delay)
            clock[0] = 10.0 + near_limit + 1.0

        morning_version(morning, before_return=advance_and_hold)
        with short_lock_timeout():
            assert (
                deliver_method_issue(
                    job.pk, monotonic=lambda: clock[0], wait=slow_wait, started=10.0
                )
                is True
            )

    job.refresh_from_db()
    assert delays == ([0.25] if exhaust_after_wait else [])
    assert (job.status, job.attempts, job.lease_token) == ("retry", 0, None)
    assert not morning.rows().exists()
    assert finish_logs(pyracast_logs, "job_finish_contended", job.pk) == [
        (
            logging.WARNING,
            f"job_finish_contended kind=method job_id={job.pk} "
            "error_type=LockNotAvailable retries=0 outcome=deferred stage=store",
        )
    ]


def test_nearly_spent_actor_budget_skips_defer_transaction(
    morning: Morning,
    pyracast_logs: pytest.LogCaptureFixture,
) -> None:
    started = WINDOW[0] + TICK
    job = open_morning_job(morning, started)
    clock = [0.0]
    delays: list[float] = []
    original_lock = runtime.Scope.lock

    with ExitStack() as locks:

        def leave_eight_seconds_and_hold() -> None:
            clock[0] = TIME_LIMIT.total_seconds() - 8.0
            locks.enter_context(row_locked_elsewhere(Region, morning.system.region.pk))

        def spend_time_during_first_lock(
            self: runtime.Scope,
            verify: tuple[runtime.Lease, runtime.CheckAttempt | tuple[int, ...]] | None = None,
            *,
            nowait: bool = False,
        ) -> MethodSlotJob | None:
            try:
                return original_lock(self, verify, nowait=nowait)
            except OperationalError:
                clock[0] = TIME_LIMIT.total_seconds() - 1.0
                raise

        morning_version(morning, before_return=leave_eight_seconds_and_hold)
        morning.monkeypatch.setattr(runtime.Scope, "lock", spend_time_during_first_lock)
        with short_lock_timeout(), CaptureQueriesContext(connection) as queries:
            assert (
                deliver_method_issue(job.pk, monotonic=lambda: clock[0], wait=delays.append) is True
            )

    job.refresh_from_db()
    assert delays == []
    assert not any("FOR UPDATE SKIP LOCKED" in q["sql"] for q in queries)
    assert (job.status, job.attempts) == ("running", 1)
    assert job.lease_token is not None
    assert not morning.rows().exists()
    assert finish_logs(pyracast_logs, "job_finish_contended", job.pk) == [
        (
            logging.WARNING,
            f"job_finish_contended kind=method job_id={job.pk} "
            "error_type=LockNotAvailable retries=0 outcome=lease_fallback stage=store",
        )
    ]


def test_actor_budget_exhausted_before_first_lock_uses_nowait_and_skips_defer(
    morning: Morning,
    pyracast_logs: pytest.LogCaptureFixture,
) -> None:
    started = WINDOW[0] + TICK
    job = open_morning_job(morning, started)
    clock = [0.0]
    delays: list[float] = []

    with ExitStack() as locks:

        def spend_almost_all_budget_and_hold() -> None:
            clock[0] = TIME_LIMIT.total_seconds() - 1.0
            locks.enter_context(row_locked_elsewhere(Region, morning.system.region.pk))

        morning_version(morning, before_return=spend_almost_all_budget_and_hold)
        with CaptureQueriesContext(connection) as queries:
            assert (
                deliver_method_issue(job.pk, monotonic=lambda: clock[0], wait=delays.append) is True
            )

    job.refresh_from_db()
    assert delays == []
    # First attempt used NOWAIT (did not wait on the 5s DB lock_timeout) and skipped SKIP LOCKED.
    assert any("FOR UPDATE NOWAIT" in q["sql"] for q in queries)
    assert not any("FOR UPDATE SKIP LOCKED" in q["sql"] for q in queries)
    assert (job.status, job.attempts) == ("running", 1)
    assert not morning.rows().exists()
    assert finish_logs(pyracast_logs, "job_finish_contended", job.pk) == [
        (
            logging.WARNING,
            f"job_finish_contended kind=method job_id={job.pk} "
            "error_type=LockNotAvailable retries=0 outcome=lease_fallback stage=store",
        )
    ]


def test_record_refused_days_contention_stops_delivery_without_computing(
    morning: Morning,
    pyracast_logs: pytest.LogCaptureFixture,
) -> None:
    started = WINDOW[-1] + TICK
    job = open_morning_job(morning, started, check=WINDOW[-1])
    morning.monkeypatch.setattr(
        runtime,
        "_refused_days",
        lambda _lease, _days: {AFTER: MethodIssueStatus.FACTS_INCOMPLETE},
    )
    computed = 0

    def record_compute() -> None:
        nonlocal computed
        computed += 1

    morning_version(morning, before_return=record_compute)
    original_claim = runtime._claim

    with ExitStack() as locks:

        def lock_after_claim(
            scope: runtime.Scope, prepared: runtime.Preparation | None = None
        ) -> runtime.Lease | runtime.Repeek | None:
            lease = original_claim(scope, prepared)
            if isinstance(lease, runtime.Lease):
                locks.enter_context(row_locked_elsewhere(Region, morning.system.region.pk))
            return lease

        morning.monkeypatch.setattr(runtime, "_claim", lock_after_claim)
        with short_lock_timeout():
            assert deliver_method_issue(job.pk, wait=lambda _: None) is True

    job.refresh_from_db()
    assert computed == 0
    assert (job.status, job.attempts, job.last_error) == ("retry", 0, "lock_contended")
    assert not morning.rows().exists()
    assert finish_logs(pyracast_logs, "job_finish_contended", job.pk) == [
        (
            logging.WARNING,
            f"job_finish_contended kind=method job_id={job.pk} "
            "error_type=LockNotAvailable retries=2 outcome=deferred stage=refused_days",
        )
    ]

    # Uncontended ownership loss during _record_refused_days stops delivery cleanly too.
    morning.now = job.available_at

    def expire_after_claim(
        scope: runtime.Scope, prepared: runtime.Preparation | None = None
    ) -> runtime.Lease | runtime.Repeek | None:
        lease = original_claim(scope, prepared)
        if isinstance(lease, runtime.Lease):
            morning.now = lease.expires_at
        return lease

    morning.monkeypatch.setattr(runtime, "_claim", expire_after_claim)
    assert deliver_method_issue(job.pk) is True
    assert computed == 0

    # Transient contention during _record_refused_days recovers and finishes the remaining days.
    morning.now = job.available_at + LEASE
    with ExitStack() as locks:

        def lock_once_after_claim(
            scope: runtime.Scope, prepared: runtime.Preparation | None = None
        ) -> runtime.Lease | runtime.Repeek | None:
            lease = original_claim(scope, prepared)
            if isinstance(lease, runtime.Lease):
                locks.enter_context(row_locked_elsewhere(Region, morning.system.region.pk))
            return lease

        morning.monkeypatch.setattr(runtime, "_claim", lock_once_after_claim)
        with short_lock_timeout():
            assert deliver_method_issue(job.pk, wait=lambda _: locks.close()) is True

    job.refresh_from_db()
    assert (job.status, job.attempts) == ("succeeded", 1)
    assert morning.rows().get(target_date=AFTER).status == MethodIssueStatus.FACTS_INCOMPLETE
    assert set(
        morning.rows().filter(status=MethodIssueStatus.ISSUED).values_list("target_date", flat=True)
    ) == {TODAY, TOMORROW}
    assert finish_logs(pyracast_logs, "job_finish_recovered", job.pk) == [
        (
            logging.INFO,
            f"job_finish_recovered kind=method job_id={job.pk} "
            "error_type=LockNotAvailable retries=1 stage=refused_days",
        )
    ]


def test_history_refusal_finish_contention_does_not_save_empty_runs_checkpoint(
    morning: Morning,
    pyracast_logs: pytest.LogCaptureFixture,
) -> None:
    started = WINDOW[0] + TICK
    job = open_morning_job(morning, started)
    morning_version(morning)

    with ExitStack() as locks:

        def refuse_and_lock(*_args: object, **_kwargs: object) -> dict[object, MethodIssueStatus]:
            locks.enter_context(row_locked_elsewhere(Region, morning.system.region.pk))
            return dict.fromkeys(DAYS, MethodIssueStatus.SHORT_METER_HISTORY)

        morning.monkeypatch.setattr(runtime, "history_refusal", refuse_and_lock)
        with short_lock_timeout():
            assert deliver_method_issue(job.pk, wait=lambda _: None) is True

    job.refresh_from_db()
    assert (job.status, job.attempts, job.last_error, job.check_retry) == (
        "retry",
        0,
        "lock_contended",
        None,
    )
    assert finish_logs(pyracast_logs, "job_finish_contended", job.pk) == [
        (
            logging.WARNING,
            f"job_finish_contended kind=method job_id={job.pk} "
            "error_type=LockNotAvailable retries=2 outcome=deferred stage=finish",
        )
    ]


def test_fail_contention_preserves_attempt_policy_and_final_attempt_reason(
    morning: Morning,
    pyracast_logs: pytest.LogCaptureFixture,
) -> None:
    started = WINDOW[0] + TICK
    job = open_morning_job(morning, started)

    def broken() -> None:
        raise ArithmeticError("broken calculation")

    morning_version(morning, before_return=broken)
    at = started
    # Attempt 1 fails with METHOD_ERROR AND hits persistent lock contention -> consumes attempt 1.
    with ExitStack() as locks:

        def broken_and_locked() -> None:
            locks.enter_context(row_locked_elsewhere(Region, morning.system.region.pk))
            raise ArithmeticError("broken calculation")

        morning_version(morning, before_return=broken_and_locked)
        with short_lock_timeout():
            assert deliver_method_issue(job.pk, wait=lambda _: None) is True

    job.refresh_from_db()
    assert (job.status, job.attempts, job.last_error) == ("retry", 1, "method_error")
    assert job.available_at >= at + timedelta(seconds=60)
    assert job.check_retry is not None
    assert finish_logs(pyracast_logs, "job_finish_contended", job.pk) == [
        (
            logging.WARNING,
            f"job_finish_contended kind=method job_id={job.pk} "
            "error_type=LockNotAvailable retries=2 outcome=deferred stage=fail",
        )
    ]

    # Spend attempts 2..4 normally.
    morning_version(morning, before_return=broken)
    for expected in (2, 3, 4):
        morning.now = job.available_at
        assert deliver_method_issue(job.pk) is True
        job.refresh_from_db()
        assert (job.status, job.attempts, job.last_error) == ("retry", expected, "method_error")

    # Attempt 5 fails with METHOD_ERROR under persistent contention -> steps back to 4 so next run
    # commits METHOD_ERROR instead of generic attempts_exhausted.
    morning.now = job.available_at
    with ExitStack() as locks:

        def fifth_broken_and_locked() -> None:
            locks.enter_context(row_locked_elsewhere(Region, morning.system.region.pk))
            raise ArithmeticError("broken calculation")

        morning_version(morning, before_return=fifth_broken_and_locked)
        with short_lock_timeout():
            assert deliver_method_issue(job.pk, wait=lambda _: None) is True

    job.refresh_from_db()
    assert (job.status, job.attempts, job.last_error) == ("retry", 4, "method_error")

    morning.now = job.available_at
    morning_version(morning, before_return=broken)
    assert deliver_method_issue(job.pk) is True
    job.refresh_from_db()
    assert list(morning.rows().values_list("status", flat=True)) == [
        MethodIssueStatus.METHOD_ERROR
    ] * len(DAYS)
    assert job.phase == "catch_up"


def test_non_retry_refusal_fail_contention_refunds_attempt_and_recovers(
    morning: Morning,
    pyracast_logs: pytest.LogCaptureFixture,
) -> None:
    started = WINDOW[0] + TICK
    enrol_capacity(
        morning.plant,
        morning.system.admin,
        REFERENCE - timedelta(hours=1),
        (Row(1, AFTER + timedelta(days=1), 0.8, 1.0, inverter_capacity_mw=0.8),),
    )
    job = open_morning_job(morning, started)
    original_claim = runtime._claim

    with ExitStack() as locks:

        def lock_after_claim(
            scope: runtime.Scope, prepared: runtime.Preparation | None = None
        ) -> runtime.Lease | runtime.Repeek | None:
            lease = original_claim(scope, prepared)
            if isinstance(lease, runtime.Lease):
                locks.enter_context(row_locked_elsewhere(Region, morning.system.region.pk))
            return lease

        morning.monkeypatch.setattr(runtime, "_claim", lock_after_claim)
        with short_lock_timeout():
            assert deliver_method_issue(job.pk, wait=lambda _: None) is True

    job.refresh_from_db()
    assert (job.status, job.attempts, job.last_error) == ("retry", 0, "lock_contended")
    assert finish_logs(pyracast_logs, "job_finish_contended", job.pk) == [
        (
            logging.WARNING,
            f"job_finish_contended kind=method job_id={job.pk} "
            "error_type=LockNotAvailable retries=2 outcome=deferred stage=fail",
        )
    ]

    morning.now = job.available_at
    morning.monkeypatch.setattr(runtime, "_claim", original_claim)
    assert deliver_method_issue(job.pk) is True
    job.refresh_from_db()
    assert (job.status, job.attempts, job.last_error) == (
        "failed",
        0,
        MethodIssueStatus.FACTS_INCOMPLETE,
    )


def test_weather_change_handler_contention_clears_checkpoint_for_first_and_second_withdrawal(
    morning: Morning,
    pyracast_logs: pytest.LogCaptureFixture,
) -> None:
    started = WINDOW[0] + TICK
    morning.hold_previous()
    job = open_morning_job(morning, started)
    morning_version(morning)
    run_ids = list(HostedRun.objects.order_by("-pk").values_list("pk", flat=True)[:2])

    original_lock = runtime.Scope.lock
    calls = 0

    with ExitStack() as locks:

        def withdraw_then_lock_weather_handler(
            self: runtime.Scope,
            verify: tuple[runtime.Lease, runtime.CheckAttempt | tuple[int, ...]] | None = None,
            *,
            nowait: bool = False,
        ) -> MethodSlotJob | None:
            nonlocal calls
            calls += 1
            if calls == 2:
                # Withdraw one run before _store's verify check so WeatherChangedError is raised.
                committed_elsewhere(
                    lambda: HostedRunWithdrawal.objects.create(
                        run_id=run_ids[0],
                        withdrawn_at=started,
                        reason="corrupt",
                        replacement_state=WithdrawalReplacementState.REPAIR_QUEUED,
                        actor=morning.system.admin,
                    )
                )
            elif calls == 3:
                # Lock Region right as _deliver's WeatherChangedError handler runs.
                locks.enter_context(row_locked_elsewhere(Region, morning.system.region.pk))
            return original_lock(self, verify, nowait=nowait)

        morning.monkeypatch.setattr(runtime.Scope, "lock", withdraw_then_lock_weather_handler)
        with short_lock_timeout():
            assert deliver_method_issue(job.pk, wait=lambda _: None) is True

    job.refresh_from_db()
    assert (job.status, job.attempts, job.last_error, job.check_retry) == (
        "retry",
        0,
        "lock_contended",
        None,
    )
    assert finish_logs(pyracast_logs, "job_finish_contended", job.pk) == [
        (
            logging.WARNING,
            f"job_finish_contended kind=method job_id={job.pk} "
            "error_type=LockNotAvailable retries=2 outcome=deferred stage=weather",
        )
    ]

    # Second withdrawal in the same delivery consumes the attempt and logs weather_withdrawn.
    morning.now = job.available_at
    calls = 0

    with ExitStack() as locks:

        def withdraw_twice_then_lock(
            self: runtime.Scope,
            verify: tuple[runtime.Lease, runtime.CheckAttempt | tuple[int, ...]] | None = None,
            *,
            nowait: bool = False,
        ) -> MethodSlotJob | None:
            nonlocal calls
            calls += 1
            if calls == 2:
                # First _store triggers WeatherChangedError (facts stay valid -> loops once).
                raise runtime.WeatherChangedError(morning.facts)
            if calls == 4:
                # Second _store after refresh triggers WeatherChangedError again.
                raise runtime.WeatherChangedError(morning.facts)
            if calls == 5:
                locks.enter_context(row_locked_elsewhere(Region, morning.system.region.pk))
            return original_lock(self, verify, nowait=nowait)

        morning.monkeypatch.setattr(runtime.Scope, "lock", withdraw_twice_then_lock)
        with short_lock_timeout():
            assert deliver_method_issue(job.pk, wait=lambda _: None) is True

    job.refresh_from_db()
    assert (job.status, job.attempts, job.last_error, job.check_retry) == (
        "retry",
        1,
        "weather_withdrawn",
        None,
    )

    # Transient contention on facts=None recovers and awaits weather without consuming attempt.
    morning.now = job.available_at
    calls = 0
    with ExitStack() as locks:

        def withdraw_to_none_then_lock_once(
            self: runtime.Scope,
            verify: tuple[runtime.Lease, runtime.CheckAttempt | tuple[int, ...]] | None = None,
            *,
            nowait: bool = False,
        ) -> MethodSlotJob | None:
            nonlocal calls
            calls += 1
            if calls == 2:
                raise runtime.WeatherChangedError(None)
            if calls == 3:
                locks.enter_context(row_locked_elsewhere(Region, morning.system.region.pk))
            return original_lock(self, verify, nowait=nowait)

        morning.monkeypatch.setattr(runtime.Scope, "lock", withdraw_to_none_then_lock_once)
        with short_lock_timeout():
            assert deliver_method_issue(job.pk, wait=lambda _: locks.close()) is True

    job.refresh_from_db()
    assert (job.status, job.attempts, job.check_retry) == ("retry", 1, None)

    # Transient contention on second withdrawal recovers and sets weather_withdrawn.
    morning.now = job.available_at
    calls = 0
    with ExitStack() as locks:

        def withdraw_twice_then_lock_once(
            self: runtime.Scope,
            verify: tuple[runtime.Lease, runtime.CheckAttempt | tuple[int, ...]] | None = None,
            *,
            nowait: bool = False,
        ) -> MethodSlotJob | None:
            nonlocal calls
            calls += 1
            if calls == 2:
                raise runtime.WeatherChangedError(morning.facts)
            if calls == 4:
                raise runtime.WeatherChangedError(morning.facts)
            if calls == 5:
                locks.enter_context(row_locked_elsewhere(Region, morning.system.region.pk))
            return original_lock(self, verify, nowait=nowait)

        morning.monkeypatch.setattr(runtime.Scope, "lock", withdraw_twice_then_lock_once)
        with short_lock_timeout():
            assert deliver_method_issue(job.pk, wait=lambda _: locks.close()) is True

    job.refresh_from_db()
    assert (job.status, job.attempts, job.last_error) == ("retry", 2, "weather_withdrawn")


def test_double_weather_withdrawal_from_saved_checkpoint_retries_cleanly(
    morning: Morning,
) -> None:
    started = WINDOW[0] + TICK
    morning.hold_previous()
    job = open_morning_job(morning, started)

    # First delivery saves check_retry via _store contention deferral.
    with ExitStack() as locks:
        morning_version(
            morning,
            before_return=lambda: locks.enter_context(
                row_locked_elsewhere(Region, morning.system.region.pk)
            ),
        )
        with short_lock_timeout():
            assert deliver_method_issue(job.pk, wait=lambda _: None) is True

    job.refresh_from_db()
    assert job.check_retry is not None

    # Reclaim starts from saved check_retry (prepared.view is None). Two WeatherChangedErrors in
    # one delivery must cleanly retry with weather_withdrawn instead of raising ValueError.
    morning.now = job.available_at
    morning_version(morning)
    original_lock = runtime.Scope.lock
    calls = 0

    def withdraw_twice(
        self: runtime.Scope,
        verify: tuple[runtime.Lease, runtime.CheckAttempt | tuple[int, ...]] | None = None,
        *,
        nowait: bool = False,
    ) -> MethodSlotJob | None:
        nonlocal calls
        calls += 1
        if calls in (2, 4):
            raise runtime.WeatherChangedError(morning.facts)
        return original_lock(self, verify, nowait=nowait)

    morning.monkeypatch.setattr(runtime.Scope, "lock", withdraw_twice)
    assert deliver_method_issue(job.pk) is True
    job.refresh_from_db()
    assert (job.status, job.attempts, job.last_error, job.check_retry) == (
        "retry",
        1,
        "weather_withdrawn",
        None,
    )


def test_refresh_transient_and_partial_publish_contention_recover_cleanly(
    monkeypatch: pytest.MonkeyPatch,
    settings: LazySettings,
    pyracast_logs: pytest.LogCaptureFixture,
) -> None:
    plant = _refresh_plant(monkeypatch, settings)
    job, ready = _open_bid_refresh(plant, monkeypatch, include_after=True)
    monkeypatch.setattr(timezone, "now", lambda: ready)

    # 1. Transient Region lock on first _refresh_day recovers cleanly on retry 1.
    real_compute = runtime._compute_refresh
    delays: list[float] = []
    compute_calls = 0

    with ExitStack() as locks:

        def lock_after_first_day(*args: object, **kwargs: object) -> runtime.RefreshResult:
            nonlocal compute_calls
            compute_calls += 1
            result = real_compute(*args, **kwargs)  # type: ignore[arg-type]
            if compute_calls == 1:
                locks.enter_context(row_locked_elsewhere(Region, plant.region_id))
            return result

        def release_once(delay: float) -> None:
            delays.append(delay)
            locks.close()

        with (
            patch.object(runtime, "_compute_refresh", side_effect=lock_after_first_day),
            short_lock_timeout(),
        ):
            assert deliver_method_issue(job.pk, wait=release_once) is True

    job.refresh_from_db()
    assert delays == [0.25]
    assert (job.status, job.attempts) == (SlotStatus.SUCCEEDED, 0)
    assert len(_live_issues(plant, REFRESH_TOMORROW)) == 2
    assert finish_logs(pyracast_logs, "job_finish_recovered", job.pk) == [
        (
            logging.INFO,
            f"job_finish_recovered kind=method job_id={job.pk} "
            "error_type=LockNotAvailable retries=1 stage=refresh_day",
        )
    ]

    # 2. Persistent Region lock on Day 2 (after Day 1 published) defers cleanly without
    # mislabeling as method_error or duplicating Day 1 on reclaim.
    MethodSlotJob.objects.filter(pk=job.pk).delete()
    MethodIssue.objects.filter(plant=plant, reference_at=ready).delete()
    job2, ready2 = _open_bid_refresh(plant, monkeypatch, seed=False)
    monkeypatch.setattr(timezone, "now", lambda: ready2)
    compute_calls = 0

    with ExitStack() as locks:

        def lock_on_second_day(*args: object, **kwargs: object) -> runtime.RefreshResult:
            nonlocal compute_calls
            compute_calls += 1
            result = real_compute(*args, **kwargs)  # type: ignore[arg-type]
            if compute_calls == 2:
                locks.enter_context(row_locked_elsewhere(Region, plant.region_id))
            return result

        with (
            patch.object(runtime, "_compute_refresh", side_effect=lock_on_second_day),
            short_lock_timeout(),
        ):
            assert deliver_method_issue(job2.pk, wait=lambda _: None) is True

    job2.refresh_from_db()
    assert (job2.status, job2.attempts, job2.last_error) == (SlotStatus.RETRY, 0, "lock_contended")
    tomorrow_after_partial = _live_issues(plant, REFRESH_TOMORROW)
    assert len(tomorrow_after_partial) == 2
    assert finish_logs(pyracast_logs, "job_finish_contended", job2.pk) == [
        (
            logging.WARNING,
            f"job_finish_contended kind=method job_id={job2.pk} "
            "error_type=LockNotAvailable retries=2 outcome=deferred stage=refresh_day",
        )
    ]

    # Reclaim finishes cleanly, publishing Day 2 without duplicating Day 1's issue.
    monkeypatch.setattr(timezone, "now", lambda: job2.available_at)
    assert deliver_method_issue(job2.pk) is True
    job2.refresh_from_db()
    assert job2.status == SlotStatus.SUCCEEDED
    assert [row.pk for row in _live_issues(plant, REFRESH_TOMORROW)] == [
        row.pk for row in tomorrow_after_partial
    ]
    assert len(_live_issues(plant, REFRESH_AFTER)) == 2


def test_refresh_closing_and_prior_failure_contention_policies(
    monkeypatch: pytest.MonkeyPatch,
    settings: LazySettings,
    pyracast_logs: pytest.LogCaptureFixture,
) -> None:
    plant = _refresh_plant(monkeypatch, settings)
    job, ready = _open_bid_refresh(plant, monkeypatch, include_after=True)
    monkeypatch.setattr(timezone, "now", lambda: ready)

    # 1. Persistent Region lock on closing _refresh_days tx defers cleanly (stage=refresh_finish).
    original_lock = runtime.Scope.lock
    calls = 0
    locked_closing = False

    with ExitStack() as locks:

        def lock_on_closing(
            self: runtime.Scope,
            verify: tuple[runtime.Lease, runtime.CheckAttempt | tuple[int, ...]] | None = None,
            *,
            nowait: bool = False,
        ) -> MethodSlotJob | None:
            nonlocal calls, locked_closing
            calls += 1
            # Call 1: _claim; calls 2-3: _refresh_day (verify!=None); call 4: closing (verify=None).
            if verify is None and calls > 1 and not locked_closing:
                locked_closing = True
                locks.enter_context(row_locked_elsewhere(Region, plant.region_id))
            return original_lock(self, verify, nowait=nowait)

        monkeypatch.setattr(runtime.Scope, "lock", lock_on_closing)
        with short_lock_timeout():
            assert deliver_method_issue(job.pk, wait=lambda _: None) is True

    job.refresh_from_db()
    assert (job.status, job.attempts, job.last_error) == (SlotStatus.RETRY, 0, "lock_contended")
    assert len(_live_issues(plant, REFRESH_TOMORROW)) == 2
    assert finish_logs(pyracast_logs, "job_finish_contended", job.pk) == [
        (
            logging.WARNING,
            f"job_finish_contended kind=method job_id={job.pk} "
            "error_type=LockNotAvailable retries=2 outcome=deferred stage=refresh_finish",
        )
    ]

    # Reclaim sees all days already published -> closes cleanly as NO_NEW_RUN with no duplicates.
    monkeypatch.setattr(runtime.Scope, "lock", original_lock)
    monkeypatch.setattr(timezone, "now", lambda: job.available_at)
    assert deliver_method_issue(job.pk) is True
    job.refresh_from_db()
    assert (job.status, job.attempts) == (SlotStatus.NO_NEW_RUN, 0)
    assert len(_live_issues(plant, REFRESH_TOMORROW)) == 2

    # 2. Day 1 real error (ComputationError) followed by Day 2 persistent lock contention
    # preserves attempt consumption and method_error reason.
    MethodSlotJob.objects.filter(pk=job.pk).delete()
    MethodIssue.objects.filter(plant=plant, reference_at=ready).delete()
    job2, ready2 = _open_bid_refresh(plant, monkeypatch, seed=False)
    monkeypatch.setattr(timezone, "now", lambda: ready2)
    real_compute = runtime._compute_refresh
    day_calls = 0

    with ExitStack() as locks:

        def fail_first_lock_second(*args: object, **kwargs: object) -> runtime.RefreshResult:
            nonlocal day_calls
            day_calls += 1
            if day_calls == 1:
                raise runtime.ComputationError
            result = real_compute(*args, **kwargs)  # type: ignore[arg-type]
            locks.enter_context(row_locked_elsewhere(Region, plant.region_id))
            return result

        with (
            patch.object(runtime, "_compute_refresh", side_effect=fail_first_lock_second),
            short_lock_timeout(),
        ):
            assert deliver_method_issue(job2.pk, wait=lambda _: None) is True

    job2.refresh_from_db()
    assert (job2.status, job2.attempts, job2.last_error) == (SlotStatus.RETRY, 1, "method_error")
    assert job2.available_at >= ready2 + timedelta(seconds=60)


def test_refresh_stamp_retry_and_read_error_boundaries(
    monkeypatch: pytest.MonkeyPatch,
    settings: LazySettings,
    pyracast_logs: pytest.LogCaptureFixture,
) -> None:
    plant = _refresh_plant(monkeypatch, settings)
    job, ready = _open_bid_refresh(plant, monkeypatch)
    monkeypatch.setattr(timezone, "now", lambda: ready)

    # 1. _stamp_refresh recovers from transient MethodSlotJob lock.
    original_plans = refresh_plans
    delays: list[float] = []

    with ExitStack() as locks:

        def lock_job_after_plans(*args: object, **kwargs: object) -> object:
            result = original_plans(*args, **kwargs)  # type: ignore[arg-type]
            locks.enter_context(row_locked_elsewhere(MethodSlotJob, job.pk))
            return result

        def release_job(delay: float) -> None:
            delays.append(delay)
            locks.close()

        with (
            patch.object(runtime, "refresh_plans", side_effect=lock_job_after_plans),
            short_lock_timeout(),
        ):
            assert deliver_method_issue(job.pk, wait=release_job) is True

    job.refresh_from_db()
    assert delays == [0.25]
    assert job.status == SlotStatus.SUCCEEDED
    assert finish_logs(pyracast_logs, "job_finish_recovered", job.pk) == [
        (
            logging.INFO,
            f"job_finish_recovered kind=method job_id={job.pk} "
            "error_type=LockNotAvailable retries=1 stage=refresh_stamp",
        )
    ]

    # 2. _stamp_refresh with expired lease exits cleanly without running _refresh_days.
    MethodSlotJob.objects.filter(pk=job.pk).delete()
    MethodIssue.objects.filter(plant=plant, reference_at=ready).delete()
    job2, ready2 = _open_bid_refresh(plant, monkeypatch, seed=False)
    clock = [ready2]
    monkeypatch.setattr(timezone, "now", lambda: clock[0])

    def expire_during_plans(*args: object, **kwargs: object) -> object:
        result = original_plans(*args, **kwargs)  # type: ignore[arg-type]
        clock[0] = ready2 + LEASE
        return result

    with patch.object(runtime, "refresh_plans", side_effect=expire_during_plans):
        assert deliver_method_issue(job2.pk) is True
    job2.refresh_from_db()
    assert (job2.status, job2.attempts) == (SlotStatus.RUNNING, 1)

    # _stamp_refresh also detects a deleted job while the lease has not expired.
    scope2 = runtime.Scope(job2.pk, plant.pk, plant.region_id, plant.region.tenant_id)
    clock[0] = ready2 + LEASE
    lease2 = runtime._claim(scope2)
    assert isinstance(lease2, runtime.Lease)
    MethodSlotJob.objects.filter(pk=job2.pk).delete()
    assert (
        runtime._stamp_refresh(
            lease2, runtime.CheckAttempt(job2.slot_at, clock[0], clock[0], (), (), {})
        )
        is False
    )

    # 3. _retry_refresh under persistent Region lock on 5th attempt preserves method_error
    # instead of turning into attempts_exhausted, and non-contention OperationalError in
    # refresh_plans routes to _retry_refresh while LockNotAvailable propagates visibly.
    MethodSlotJob.objects.filter(pk=job2.pk).delete()
    job3, ready3 = _open_bid_refresh(plant, monkeypatch, seed=False)
    clock[0] = ready3
    monkeypatch.setattr(timezone, "now", lambda: clock[0])
    stmt_timeout = OperationalError("statement timeout")
    stmt_timeout.__cause__ = psycopg.errors.QueryCanceled()

    with patch.object(runtime, "refresh_plans", side_effect=stmt_timeout):
        for expected in range(1, METHOD_ISSUE.max_attempts):
            assert deliver_method_issue(job3.pk) is True
            job3.refresh_from_db()
            assert (job3.status, job3.attempts, job3.last_error) == (
                SlotStatus.RETRY,
                expected,
                "method_error",
            )
            clock[0] = job3.available_at

    # Attempt 5 hits statement timeout AND persistent Region lock during _retry_refresh.
    with ExitStack() as locks:

        def timeout_and_lock(*_args: object, **_kwargs: object) -> object:
            locks.enter_context(row_locked_elsewhere(Region, plant.region_id))
            raise stmt_timeout

        with (
            patch.object(runtime, "refresh_plans", side_effect=timeout_and_lock),
            short_lock_timeout(),
        ):
            assert deliver_method_issue(job3.pk, wait=lambda _: None) is True

    job3.refresh_from_db()
    assert (job3.status, job3.attempts, job3.last_error) == (SlotStatus.RETRY, 4, "method_error")
    assert finish_logs(pyracast_logs, "job_finish_contended", job3.pk) == [
        (
            logging.WARNING,
            f"job_finish_contended kind=method job_id={job3.pk} "
            "error_type=LockNotAvailable retries=2 outcome=deferred stage=refresh_retry",
        )
    ]

    # Reclaim on unlocked Region finishes attempt 5 as FAILED with exact method_error.
    clock[0] = job3.available_at
    with patch.object(runtime, "refresh_plans", side_effect=stmt_timeout):
        assert deliver_method_issue(job3.pk) is True
    job3.refresh_from_db()
    assert (job3.status, job3.attempts, job3.last_error) == (SlotStatus.FAILED, 5, "method_error")

    # 4. LockNotAvailable inside refresh_plans or _compute_refresh is NOT swallowed as method_error.
    MethodSlotJob.objects.filter(pk=job3.pk).delete()
    job4, ready4 = _open_bid_refresh(plant, monkeypatch, seed=False)
    clock[0] = ready4
    monkeypatch.setattr(timezone, "now", lambda: clock[0])
    lock_err = OperationalError("lock timeout")
    lock_err.__cause__ = psycopg.errors.LockNotAvailable()
    with (
        patch.object(runtime, "refresh_plans", side_effect=lock_err),
        pytest.raises(OperationalError) as caught_plans,
    ):
        deliver_method_issue(job4.pk)
    assert caught_plans.value is lock_err

    clock[0] = ready4 + LEASE
    with (
        patch.object(runtime, "_compute_refresh", side_effect=lock_err),
        pytest.raises(OperationalError) as caught_compute,
    ):
        deliver_method_issue(job4.pk)
    assert caught_compute.value is lock_err

    # Non-contention OperationalError during _compute_refresh routes to _retry_refresh.
    clock[0] = ready4 + 2 * LEASE
    with patch.object(runtime, "_compute_refresh", side_effect=stmt_timeout):
        assert deliver_method_issue(job4.pk) is True
    job4.refresh_from_db()
    assert (job4.status, job4.last_error) == (SlotStatus.RETRY, "method_error")

    # 5. Post-acquisition OperationalError inside _publish propagates visibly (never retried or
    # swallowed as method_error).
    clock[0] = job4.available_at
    with (
        patch.object(runtime, "_publish", side_effect=stmt_timeout),
        pytest.raises(OperationalError) as caught_publish,
    ):
        deliver_method_issue(job4.pk)
    assert caught_publish.value is stmt_timeout


def test_post_acquisition_and_non_contention_database_errors_propagate(
    morning: Morning,
    pyracast_logs: pytest.LogCaptureFixture,
) -> None:
    started = WINDOW[-1] + TICK
    job = open_morning_job(morning, started, check=WINDOW[-1])
    morning_version(morning)

    # 1. Non-contention OperationalError during Scope.lock propagates without retry.
    canceled = OperationalError("statement canceled")
    canceled.__cause__ = psycopg.errors.QueryCanceled()
    original_lock = runtime.Scope.lock
    calls = 0

    def fail_on_store_lock(
        self: runtime.Scope,
        verify: tuple[runtime.Lease, runtime.CheckAttempt | tuple[int, ...]] | None = None,
        *,
        nowait: bool = False,
    ) -> MethodSlotJob | None:
        nonlocal calls
        calls += 1
        if calls == 2:
            raise canceled
        return original_lock(self, verify, nowait=nowait)

    morning.monkeypatch.setattr(runtime.Scope, "lock", fail_on_store_lock)
    delays: list[float] = []
    with pytest.raises(OperationalError) as caught:
        deliver_method_issue(job.pk, wait=delays.append)
    assert caught.value is canceled
    assert delays == []
    assert finish_logs(pyracast_logs, "job_finish_contended", job.pk) == []

    # 2. LockNotAvailable raised AFTER Scope.lock (inside _publish) propagates without retry.
    morning.monkeypatch.setattr(runtime.Scope, "lock", original_lock)
    morning.now = started + LEASE
    post_lock_err = OperationalError("post-lock contention")
    post_lock_err.__cause__ = psycopg.errors.LockNotAvailable()
    with (
        patch.object(runtime, "_publish", side_effect=post_lock_err),
        pytest.raises(OperationalError) as caught_post,
    ):
        deliver_method_issue(job.pk, wait=delays.append)
    assert caught_post.value is post_lock_err
    assert delays == []

    # 3. Non-contention error inside _stamp_refresh propagates too.
    scope = runtime.Scope(
        job.pk, morning.plant.pk, morning.system.region.pk, morning.system.tenant.pk
    )
    morning.now = started + 2 * LEASE
    lease = runtime._claim(scope)
    assert isinstance(lease, runtime.Lease)
    stamp = runtime.CheckAttempt(job.slot_at, morning.now, morning.now, (), (), {})
    with (
        patch.object(runtime, "owns", side_effect=canceled),
        pytest.raises(OperationalError) as caught_stamp,
    ):
        runtime._stamp_refresh(lease, stamp)
    assert caught_stamp.value is canceled


def test_deliver_in_turn_contended_morning_consumes_one_turn_without_raising(
    morning: Morning,
    pyracast_logs: pytest.LogCaptureFixture,
) -> None:
    started = WINDOW[0] + TICK
    job = open_morning_job(morning, started)

    with ExitStack() as locks:
        morning_version(
            morning,
            before_return=lambda: locks.enter_context(
                row_locked_elsewhere(Region, morning.system.region.pk)
            ),
        )
        morning.monkeypatch.setattr(time_module, "sleep", lambda _: None)
        with short_lock_timeout():
            deliver_in_turn(job.pk)

    job.refresh_from_db()
    assert (job.status, job.attempts, job.last_error) == ("retry", 0, "lock_contended")
    assert not any(
        isinstance(record.msg, dict) and record.msg.get("event") == "morning_turn_failed"
        for record in pyracast_logs.records
    )
    assert finish_logs(pyracast_logs, "job_finish_contended", job.pk) == [
        (
            logging.WARNING,
            f"job_finish_contended kind=method job_id={job.pk} "
            "error_type=LockNotAvailable retries=2 outcome=deferred stage=store",
        )
    ]


def test_yield_busy_skips_locked_job_without_blocking(morning: Morning) -> None:
    started = WINDOW[0] + TICK
    job = open_morning_job(morning, started)
    before = job.available_at

    with row_locked_elsewhere(MethodSlotJob, job.pk), short_lock_timeout():
        runtime._yield_busy(job.pk, started + timedelta(minutes=2))

    job.refresh_from_db()
    assert job.available_at == before


def test_defer_contended_edge_cases_and_stale_recovery(
    morning: Morning,
    pyracast_logs: pytest.LogCaptureFixture,
) -> None:
    started = WINDOW[0] + TICK
    job = open_morning_job(morning, started)
    scope = runtime.Scope(
        job.pk, morning.plant.pk, morning.system.region.pk, morning.system.tenant.pk
    )
    lease = runtime._claim(scope)
    assert isinstance(lease, runtime.Lease)
    policy = runtime._DeferPolicy("store")

    deadlock = OperationalError("deadlock")
    deadlock.__cause__ = psycopg.errors.DeadlockDetected()
    with patch.object(runtime, "_retry_check", side_effect=deadlock):
        assert runtime._defer_contended(lease, policy) == "lease_fallback"

    canceled = OperationalError("canceled")
    canceled.__cause__ = psycopg.errors.QueryCanceled()
    with (
        patch.object(runtime, "_retry_check", side_effect=canceled),
        pytest.raises(OperationalError) as caught,
    ):
        runtime._defer_contended(lease, policy)
    assert caught.value is canceled

    morning.now = lease.expires_at
    assert runtime._defer_contended(lease, policy) == "ownership_lost"

    MethodSlotJob.objects.filter(pk=job.pk).delete()
    assert runtime._defer_contended(lease, policy) == "ownership_lost"


def test_stale_region_change_discovered_on_retry_marks_job_stale_and_recovers(
    morning: Morning,
    pyracast_logs: pytest.LogCaptureFixture,
) -> None:
    started = WINDOW[0] + TICK
    job = open_morning_job(morning, started)

    with ExitStack() as locks:
        morning_version(
            morning,
            before_return=lambda: locks.enter_context(
                row_locked_elsewhere(Region, morning.system.region.pk)
            ),
        )

        def bump_revision_during_backoff(_delay: float) -> None:
            locks.close()
            committed_elsewhere(
                lambda: Region.objects.filter(pk=morning.system.region.pk).update(
                    revision=morning.system.region.revision + 1
                )
            )

        with short_lock_timeout():
            assert deliver_method_issue(job.pk, wait=bump_revision_during_backoff) is True

    job.refresh_from_db()
    assert (job.status, job.last_error) == ("stale", "region_changed")
    assert not morning.rows().exists()
    assert finish_logs(pyracast_logs, "job_finish_recovered", job.pk) == [
        (
            logging.INFO,
            f"job_finish_recovered kind=method job_id={job.pk} "
            "error_type=LockNotAvailable retries=1 stage=store",
        )
    ]


@pytest.mark.parametrize("target", ["tenant", "plant"])
def test_transient_tenant_or_plant_lock_recovers_on_nowait_retry(
    morning: Morning,
    pyracast_logs: pytest.LogCaptureFixture,
    target: str,
) -> None:
    started = WINDOW[0] + TICK
    job = open_morning_job(morning, started)
    held_once = False
    delays: list[float] = []

    with ExitStack() as locks:

        def lock_target_once() -> None:
            nonlocal held_once
            if held_once:
                return
            held_once = True
            if target == "tenant":
                locks.enter_context(row_locked_elsewhere(Tenant, morning.system.tenant.pk))
            else:
                locks.enter_context(row_locked_elsewhere(Plant, morning.plant.pk))

        def release_during_backoff(delay: float) -> None:
            delays.append(delay)
            locks.close()

        morning_version(morning, before_return=lock_target_once)
        with short_lock_timeout(), CaptureQueriesContext(connection) as queries:
            assert deliver_method_issue(job.pk, wait=release_during_backoff) is True

    job.refresh_from_db()
    assert delays == [0.25]
    assert (job.status, job.attempts) == ("succeeded", 0)
    assert any("FOR UPDATE NOWAIT" in q["sql"] for q in queries)
    assert finish_logs(pyracast_logs, "job_finish_recovered", job.pk) == [
        (
            logging.INFO,
            f"job_finish_recovered kind=method job_id={job.pk} "
            "error_type=LockNotAvailable retries=1 stage=store",
        )
    ]
