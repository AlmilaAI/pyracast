import logging
from contextlib import ExitStack
from datetime import timedelta

import psycopg.errors
import pytest
from django.conf import LazySettings
from django.db import OperationalError, connection, transaction
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from pyracast.accounts.authorization import Member as WorkspaceMember
from pyracast.accounts.models import Tenant
from pyracast.background.claims import is_lock_contention
from pyracast.background.deadlines import DATABASE_STATEMENT_SECONDS, TIME_LIMIT
from pyracast.method_forecasts import retrospective_runtime
from pyracast.method_forecasts.models import RetrospectiveRequest, RetrospectiveUnit
from pyracast.method_forecasts.retrospective import due_units, start_retrospective
from pyracast.method_forecasts.retrospective_runtime import deliver_retrospective_unit
from pyracast.openmeteo.client import OpenMeteoError
from pyracast.plants.models import MethodIssue, MethodIssueStatus, PlantMethodFacts
from pyracast.regions.models import Region
from pyracast.trash import trash_region
from tests.support.concurrency import (
    committed_elsewhere,
    row_locked_elsewhere,
    short_lock_timeout,
)
from tests.support.domain import System
from tests.support.method_issues import capacity_of, fake_version, recorded_access
from tests.support.retrospective import (
    DAY,
    NOW,
    SLOT,
    TIMES,
    held_issue,
    retrospective_plant,
)

pytestmark = pytest.mark.django_db(transaction=True)


def start(system: System, facts: PlantMethodFacts) -> RetrospectiveRequest:
    return start_retrospective(
        system.admin,
        system.region.pk,
        DAY,
        DAY,
        TIMES,
        expected_facts=facts.pk,
        expected_capacity=capacity_of(facts.plant).pk,
        now=NOW,
    )


def finish_logs(logs: pytest.LogCaptureFixture, event: str, unit_id: int) -> list[tuple[int, str]]:
    prefix = f"{event} kind=retrospective job_id={unit_id} "
    return [
        (record.levelno, record.getMessage())
        for record in logs.records
        if record.getMessage().startswith(prefix)
    ]


def test_transient_region_lock_releases_tenant_and_commits_on_retry(
    monkeypatch: pytest.MonkeyPatch,
    settings: LazySettings,
    pyracast_logs: pytest.LogCaptureFixture,
) -> None:
    system, plant, facts = retrospective_plant(monkeypatch)
    recorded_access(monkeypatch, settings)
    request = start(system, facts)
    unit = request.units.get()
    compute_calls = 0
    delays: list[float] = []

    with ExitStack() as locks:

        def hold_before_finish() -> None:
            nonlocal compute_calls
            compute_calls += 1
            locks.enter_context(row_locked_elsewhere(Region, system.region.pk))

        def release_during_backoff(delay: float) -> None:
            delays.append(delay)
            # The timed-out transaction rolled back before sleeping, so Tenant is unlocked.
            tenant_pk = committed_elsewhere(
                lambda: Tenant.objects.select_for_update(nowait=True).get(pk=system.tenant.pk).pk
            )
            assert tenant_pk == system.tenant.pk
            locks.close()

        fake_version(monkeypatch, before_return=hold_before_finish)
        with short_lock_timeout():
            deliver_retrospective_unit(unit.pk, wait=release_during_backoff)

    unit.refresh_from_db()
    request.refresh_from_db()
    assert compute_calls == 1
    assert delays == [0.25]
    assert (unit.status, unit.outcome, unit.attempts, request.status) == (
        "done",
        "computed",
        1,
        "finished",
    )
    assert MethodIssue.objects.filter(plant=plant).count() == 1
    assert finish_logs(pyracast_logs, "job_finish_recovered", unit.pk) == [
        (
            logging.INFO,
            f"job_finish_recovered kind=retrospective job_id={unit.pk} "
            "error_type=LockNotAvailable retries=1",
        )
    ]
    assert finish_logs(pyracast_logs, "job_finish_contended", unit.pk) == []


def test_persistent_region_lock_during_finish_defers_cleanly_for_reclaim(
    monkeypatch: pytest.MonkeyPatch,
    settings: LazySettings,
    pyracast_logs: pytest.LogCaptureFixture,
) -> None:
    system, plant, facts = retrospective_plant(monkeypatch)
    recorded_access(monkeypatch, settings)
    request = start(system, facts)
    unit = request.units.get()
    delays: list[float] = []

    with ExitStack() as locks:
        fake_version(
            monkeypatch,
            before_return=lambda: locks.enter_context(
                row_locked_elsewhere(Region, system.region.pk)
            ),
        )
        with short_lock_timeout():
            deliver_retrospective_unit(unit.pk, wait=delays.append)
        unit.refresh_from_db()
        request.refresh_from_db()
        assert delays == [0.25, 1.0]
        assert (unit.status, unit.attempts, unit.lease_token, unit.lease_expires_at) == (
            "retry",
            0,
            None,
            None,
        )
        assert NOW + timedelta(seconds=30) <= unit.available_at <= NOW + timedelta(seconds=60)
        assert request.status == "open"
        assert not MethodIssue.objects.filter(plant=plant).exists()

    assert finish_logs(pyracast_logs, "job_finish_contended", unit.pk) == [
        (
            logging.WARNING,
            f"job_finish_contended kind=retrospective job_id={unit.pk} "
            "error_type=LockNotAvailable retries=2 outcome=deferred",
        )
    ]

    monkeypatch.setattr(timezone, "now", lambda: unit.available_at)
    assert list(due_units(unit.available_at).values_list("pk", flat=True)) == [unit.pk]
    fake_version(monkeypatch)
    deliver_retrospective_unit(unit.pk)
    unit.refresh_from_db()
    request.refresh_from_db()
    assert (unit.status, unit.outcome, unit.attempts, request.status) == (
        "done",
        "computed",
        1,
        "finished",
    )
    assert MethodIssue.objects.filter(plant=plant).count() == 1


def test_final_attempt_contention_refunds_without_exhausting_budget(
    monkeypatch: pytest.MonkeyPatch,
    settings: LazySettings,
) -> None:
    system, plant, facts = retrospective_plant(monkeypatch)
    recorded_access(monkeypatch, settings)
    request = start(system, facts)
    unit = request.units.get()

    def failing_compute(*_args: object, **_kwargs: object) -> object:
        raise OpenMeteoError("upstream_unavailable", retryable=True)

    original_compute = retrospective_runtime.compute_retrospective
    monkeypatch.setattr(retrospective_runtime, "compute_retrospective", failing_compute)
    for expected_attempts in (1, 2):
        deliver_retrospective_unit(unit.pk)
        unit.refresh_from_db()
        assert (unit.status, unit.attempts) == ("retry", expected_attempts)
        monkeypatch.setattr(timezone, "now", lambda at=unit.available_at: at)

    monkeypatch.setattr(retrospective_runtime, "compute_retrospective", original_compute)
    with ExitStack() as locks:
        fake_version(
            monkeypatch,
            before_return=lambda: locks.enter_context(
                row_locked_elsewhere(Region, system.region.pk)
            ),
        )
        with short_lock_timeout():
            deliver_retrospective_unit(unit.pk, wait=lambda _: None)

    unit.refresh_from_db()
    assert (unit.status, unit.outcome, unit.attempts) == ("retry", "", 2)
    assert not MethodIssue.objects.filter(plant=plant).exists()

    monkeypatch.setattr(timezone, "now", lambda: unit.available_at)
    fake_version(monkeypatch)
    deliver_retrospective_unit(unit.pk)
    unit.refresh_from_db()
    assert (unit.status, unit.outcome, unit.attempts) == ("done", "computed", 3)
    assert MethodIssue.objects.filter(plant=plant).count() == 1


def test_final_attempt_method_error_under_contention_preserves_method_error_reason(
    monkeypatch: pytest.MonkeyPatch,
    settings: LazySettings,
) -> None:
    system, plant, facts = retrospective_plant(monkeypatch)
    recorded_access(monkeypatch, settings)
    request = start(system, facts)
    unit = request.units.get()

    def broken() -> None:
        raise ArithmeticError("no figures")

    fake_version(monkeypatch, before_return=broken)
    for expected_attempts in (1, 2):
        deliver_retrospective_unit(unit.pk)
        unit.refresh_from_db()
        assert (unit.status, unit.attempts) == ("retry", expected_attempts)
        monkeypatch.setattr(timezone, "now", lambda at=unit.available_at: at)

    with ExitStack() as locks:

        def broken_and_contended() -> None:
            locks.enter_context(row_locked_elsewhere(Region, system.region.pk))
            raise ArithmeticError("no figures")

        fake_version(monkeypatch, before_return=broken_and_contended)
        with short_lock_timeout():
            deliver_retrospective_unit(unit.pk, wait=lambda _: None)

    unit.refresh_from_db()
    assert (unit.status, unit.outcome, unit.attempts) == ("retry", "", 2)

    monkeypatch.setattr(timezone, "now", lambda: unit.available_at)
    fake_version(monkeypatch, before_return=broken)
    deliver_retrospective_unit(unit.pk)
    unit.refresh_from_db()
    assert (unit.status, unit.outcome, unit.reason, unit.attempts) == (
        "done",
        "not_computed",
        MethodIssueStatus.METHOD_ERROR,
        3,
    )
    assert not MethodIssue.objects.filter(plant=plant).exists()


def test_fault_result_under_persistent_contention_preserves_attempt_count(
    monkeypatch: pytest.MonkeyPatch,
    settings: LazySettings,
    pyracast_logs: pytest.LogCaptureFixture,
) -> None:
    system, plant, facts = retrospective_plant(monkeypatch)
    recorded_access(monkeypatch, settings)
    request = start(system, facts)
    unit = request.units.get()

    with ExitStack() as locks:

        def fail_while_contended(*_args: object, **_kwargs: object) -> object:
            locks.enter_context(row_locked_elsewhere(Region, system.region.pk))
            raise OpenMeteoError("upstream_unavailable", retryable=True)

        monkeypatch.setattr(retrospective_runtime, "compute_retrospective", fail_while_contended)
        with short_lock_timeout():
            deliver_retrospective_unit(unit.pk, wait=lambda _: None)

    unit.refresh_from_db()
    assert (unit.status, unit.outcome, unit.attempts, unit.lease_token) == ("retry", "", 1, None)
    assert unit.available_at >= NOW + timedelta(seconds=60)
    assert not MethodIssue.objects.filter(plant=plant).exists()
    assert finish_logs(pyracast_logs, "job_finish_contended", unit.pk) == [
        (
            logging.WARNING,
            f"job_finish_contended kind=retrospective job_id={unit.pk} "
            "error_type=LockNotAvailable retries=2 outcome=deferred",
        )
    ]

    # Spend the remaining two attempts so the 3rd attempt fails under contention too.
    def fail_immediately(*_args: object, **_kwargs: object) -> object:
        raise OpenMeteoError("upstream_unavailable", retryable=True)

    monkeypatch.setattr(retrospective_runtime, "compute_retrospective", fail_immediately)
    monkeypatch.setattr(timezone, "now", lambda: unit.available_at)
    deliver_retrospective_unit(unit.pk)
    unit.refresh_from_db()
    assert (unit.status, unit.attempts) == ("retry", 2)

    third_at = unit.available_at
    monkeypatch.setattr(timezone, "now", lambda: third_at)
    with ExitStack() as locks:

        def fail_third_while_contended(*_args: object, **_kwargs: object) -> object:
            locks.enter_context(row_locked_elsewhere(Region, system.region.pk))
            raise OpenMeteoError("upstream_unavailable", retryable=True, retry_after_seconds=900)

        monkeypatch.setattr(
            retrospective_runtime, "compute_retrospective", fail_third_while_contended
        )
        with short_lock_timeout():
            deliver_retrospective_unit(unit.pk, wait=lambda _: None)

    unit.refresh_from_db()
    assert (unit.status, unit.attempts) == ("retry", 3)
    assert third_at + timedelta(seconds=30) <= unit.available_at <= third_at + timedelta(seconds=60)

    monkeypatch.setattr(timezone, "now", lambda: unit.available_at)
    deliver_retrospective_unit(unit.pk)
    unit.refresh_from_db()
    assert (unit.status, unit.outcome, unit.reason, unit.attempts) == (
        "done",
        "not_computed",
        "attempts_exhausted",
        3,
    )


def test_expired_and_reclaimed_lease_while_contended_is_not_overwritten(
    monkeypatch: pytest.MonkeyPatch,
    settings: LazySettings,
    pyracast_logs: pytest.LogCaptureFixture,
) -> None:
    system, plant, facts = retrospective_plant(monkeypatch)
    recorded_access(monkeypatch, settings)
    request = start(system, facts)
    unit = request.units.get()
    inserted: list[int] = []

    with ExitStack() as locks:
        fake_version(
            monkeypatch,
            before_return=lambda: locks.enter_context(
                row_locked_elsewhere(Region, system.region.pk)
            ),
        )

        def steal_after_expiry(_delay: float) -> None:
            locks.close()
            unit.refresh_from_db()
            assert unit.lease_expires_at is not None
            expired_at = unit.lease_expires_at
            monkeypatch.setattr(timezone, "now", lambda: expired_at)
            fake_version(monkeypatch)
            committed_elsewhere(lambda: deliver_retrospective_unit(unit.pk))
            inserted.append(MethodIssue.objects.get(plant=plant).pk)

        with short_lock_timeout():
            deliver_retrospective_unit(unit.pk, wait=steal_after_expiry)

    unit.refresh_from_db()
    request.refresh_from_db()
    assert (unit.status, unit.outcome, unit.attempts, request.status) == (
        "done",
        "computed",
        2,
        "finished",
    )
    assert list(MethodIssue.objects.filter(plant=plant).values_list("pk", flat=True)) == inserted
    assert finish_logs(pyracast_logs, "job_finish_contended", unit.pk) == [
        (
            logging.WARNING,
            f"job_finish_contended kind=retrospective job_id={unit.pk} "
            "error_type=LockNotAvailable retries=0 outcome=ownership_lost",
        )
    ]


def test_closed_scope_discovered_on_finish_retry_logs_ownership_lost(
    monkeypatch: pytest.MonkeyPatch,
    settings: LazySettings,
    pyracast_logs: pytest.LogCaptureFixture,
) -> None:
    system, plant, facts = retrospective_plant(monkeypatch)
    recorded_access(monkeypatch, settings)
    request = start(system, facts)
    unit = request.units.get()

    with ExitStack() as locks:
        fake_version(
            monkeypatch,
            before_return=lambda: locks.enter_context(
                row_locked_elsewhere(Region, system.region.pk)
            ),
        )

        def trash_during_backoff(_delay: float) -> None:
            locks.close()
            committed_elsewhere(
                lambda: trash_region(
                    WorkspaceMember(system.member), system.tenant.pk, system.region.pk
                )
            )

        with short_lock_timeout():
            deliver_retrospective_unit(unit.pk, wait=trash_during_backoff)

    unit.refresh_from_db()
    assert (unit.status, unit.outcome, unit.attempts) == ("running", "", 1)
    assert not MethodIssue.objects.filter(plant=plant).exists()
    assert finish_logs(pyracast_logs, "job_finish_contended", unit.pk) == [
        (
            logging.WARNING,
            f"job_finish_contended kind=retrospective job_id={unit.pk} "
            "error_type=LockNotAvailable retries=1 outcome=ownership_lost",
        )
    ]


def test_locked_region_and_unit_falls_back_to_lease_expiry_without_blocking(
    monkeypatch: pytest.MonkeyPatch,
    settings: LazySettings,
    pyracast_logs: pytest.LogCaptureFixture,
) -> None:
    system, plant, facts = retrospective_plant(monkeypatch)
    recorded_access(monkeypatch, settings)
    request = start(system, facts)
    unit = request.units.get()

    with ExitStack() as locks:

        def hold_both() -> None:
            locks.enter_context(row_locked_elsewhere(Region, system.region.pk))
            locks.enter_context(row_locked_elsewhere(RetrospectiveUnit, unit.pk))

        fake_version(monkeypatch, before_return=hold_both)
        with short_lock_timeout(), CaptureQueriesContext(connection) as queries:
            deliver_retrospective_unit(unit.pk, wait=lambda _: None)
        unit.refresh_from_db()
        assert (unit.status, unit.attempts) == ("running", 1)
        assert unit.lease_token is not None
        assert unit.lease_expires_at is not None
        expires_at = unit.lease_expires_at

    assert any(
        "method_forecasts_retrospectiveunit" in q["sql"] and "FOR UPDATE SKIP LOCKED" in q["sql"]
        for q in queries
    )
    assert finish_logs(pyracast_logs, "job_finish_contended", unit.pk) == [
        (
            logging.WARNING,
            f"job_finish_contended kind=retrospective job_id={unit.pk} "
            "error_type=LockNotAvailable retries=2 outcome=lease_fallback",
        )
    ]

    monkeypatch.setattr(timezone, "now", lambda: expires_at)
    assert list(due_units(expires_at).values_list("pk", flat=True)) == [unit.pk]
    fake_version(monkeypatch)
    deliver_retrospective_unit(unit.pk)
    unit.refresh_from_db()
    assert (unit.status, unit.outcome, unit.attempts) == ("done", "computed", 2)
    assert MethodIssue.objects.filter(plant=plant).count() == 1


def test_contention_inside_replacement_business_logic_still_raises(
    monkeypatch: pytest.MonkeyPatch,
    settings: LazySettings,
    pyracast_logs: pytest.LogCaptureFixture,
) -> None:
    system, plant, facts = retrospective_plant(monkeypatch)
    recorded_access(monkeypatch, settings)
    existing = held_issue(facts, slot=SLOT, day=DAY, version="older_version")
    request = start(system, facts)
    unit = request.units.get()
    assert unit.replaces_issue_id == existing.pk
    delays: list[float] = []

    with ExitStack() as locks:
        fake_version(
            monkeypatch,
            before_return=lambda: locks.enter_context(
                row_locked_elsewhere(MethodIssue, existing.pk)
            ),
        )
        with short_lock_timeout(), pytest.raises(OperationalError) as raised:
            deliver_retrospective_unit(unit.pk, wait=delays.append)

    assert isinstance(raised.value.__cause__, psycopg.errors.LockNotAvailable)
    assert delays == []
    assert finish_logs(pyracast_logs, "job_finish_contended", unit.pk) == []
    assert list(MethodIssue.objects.filter(plant=plant).values_list("pk", flat=True)) == [
        existing.pk
    ]


@pytest.mark.parametrize(
    ("cause", "expected"),
    [
        (psycopg.errors.LockNotAvailable(), True),
        (psycopg.errors.DeadlockDetected(), True),
        (psycopg.errors.QueryCanceled(), False),
        (None, False),
    ],
)
def test_is_lock_contention_classifies_database_errors(
    cause: Exception | None, expected: bool
) -> None:
    error = OperationalError("database error")
    error.__cause__ = cause
    assert is_lock_contention(error) is expected


def test_deadlock_during_finish_lock_retries_and_recovers(
    monkeypatch: pytest.MonkeyPatch,
    settings: LazySettings,
    pyracast_logs: pytest.LogCaptureFixture,
) -> None:
    system, plant, facts = retrospective_plant(monkeypatch)
    recorded_access(monkeypatch, settings)
    request = start(system, facts)
    unit = request.units.get()
    fake_version(monkeypatch)

    original_lock = retrospective_runtime.UnitScope.lock
    calls = 0

    def deadlock_once(
        self: retrospective_runtime.UnitScope, *, nowait: bool = False
    ) -> RetrospectiveUnit | None:
        nonlocal calls
        calls += 1
        # Call 1 is _claim; call 2 is _finish attempt 0; call 3 is _finish retry 1 (nowait=True).
        if calls == 2:
            assert not nowait
            error = OperationalError("deadlock detected")
            error.__cause__ = psycopg.errors.DeadlockDetected()
            raise error
        if calls == 3:
            assert nowait
        return original_lock(self, nowait=nowait)

    monkeypatch.setattr(retrospective_runtime.UnitScope, "lock", deadlock_once)
    delays: list[float] = []
    deliver_retrospective_unit(unit.pk, wait=delays.append)

    unit.refresh_from_db()
    assert delays == [0.25]
    assert (unit.status, unit.outcome, unit.attempts) == ("done", "computed", 1)
    assert MethodIssue.objects.filter(plant=plant).count() == 1
    assert finish_logs(pyracast_logs, "job_finish_recovered", unit.pk) == [
        (
            logging.INFO,
            f"job_finish_recovered kind=retrospective job_id={unit.pk} "
            "error_type=DeadlockDetected retries=1",
        )
    ]


@pytest.mark.parametrize("cause", [psycopg.errors.QueryCanceled(), None])
def test_non_contention_database_error_during_finish_lock_still_raises(
    monkeypatch: pytest.MonkeyPatch,
    settings: LazySettings,
    pyracast_logs: pytest.LogCaptureFixture,
    cause: Exception | None,
) -> None:
    system, plant, facts = retrospective_plant(monkeypatch)
    recorded_access(monkeypatch, settings)
    request = start(system, facts)
    unit = request.units.get()
    fake_version(monkeypatch)

    original_lock = retrospective_runtime.UnitScope.lock
    calls = 0
    raised_error = OperationalError("database failure")
    raised_error.__cause__ = cause

    def fail_on_finish(
        self: retrospective_runtime.UnitScope, *, nowait: bool = False
    ) -> RetrospectiveUnit | None:
        nonlocal calls
        calls += 1
        if calls == 2:
            raise raised_error
        return original_lock(self, nowait=nowait)

    monkeypatch.setattr(retrospective_runtime.UnitScope, "lock", fail_on_finish)
    delays: list[float] = []
    with pytest.raises(OperationalError) as caught:
        deliver_retrospective_unit(unit.pk, wait=delays.append)

    assert caught.value is raised_error
    assert delays == []
    assert finish_logs(pyracast_logs, "job_finish_contended", unit.pk) == []
    unit.refresh_from_db()
    assert (unit.status, unit.attempts) == ("running", 1)
    assert not MethodIssue.objects.filter(plant=plant).exists()


@pytest.mark.parametrize("exhaust_after_wait", [False, True])
def test_finish_stops_retrying_when_actor_budget_is_insufficient(
    monkeypatch: pytest.MonkeyPatch,
    settings: LazySettings,
    pyracast_logs: pytest.LogCaptureFixture,
    exhaust_after_wait: bool,
) -> None:
    system, plant, facts = retrospective_plant(monkeypatch)
    recorded_access(monkeypatch, settings)
    request = start(system, facts)
    unit = request.units.get()

    near_limit = TIME_LIMIT.total_seconds() - DATABASE_STATEMENT_SECONDS
    clock = [0.0]

    def monotonic() -> float:
        return clock[0]

    delays: list[float] = []

    with ExitStack() as locks:

        def advance_and_hold() -> None:
            clock[0] = near_limit - (1.0 if exhaust_after_wait else 0.1)
            locks.enter_context(row_locked_elsewhere(Region, system.region.pk))

        def slow_wait(delay: float) -> None:
            delays.append(delay)
            clock[0] = near_limit + 1.0

        fake_version(monkeypatch, before_return=advance_and_hold)
        with short_lock_timeout():
            deliver_retrospective_unit(unit.pk, monotonic=monotonic, wait=slow_wait)

    unit.refresh_from_db()
    assert delays == ([0.25] if exhaust_after_wait else [])
    assert (unit.status, unit.attempts, unit.lease_token) == ("retry", 0, None)
    assert not MethodIssue.objects.filter(plant=plant).exists()
    assert finish_logs(pyracast_logs, "job_finish_contended", unit.pk) == [
        (
            logging.WARNING,
            f"job_finish_contended kind=retrospective job_id={unit.pk} "
            "error_type=LockNotAvailable retries=0 outcome=deferred",
        )
    ]


def test_finish_skips_defer_transaction_when_actor_time_limit_is_nearly_spent(
    monkeypatch: pytest.MonkeyPatch,
    settings: LazySettings,
    pyracast_logs: pytest.LogCaptureFixture,
) -> None:
    system, plant, facts = retrospective_plant(monkeypatch)
    recorded_access(monkeypatch, settings)
    request = start(system, facts)
    unit = request.units.get()

    clock = [0.0]

    def monotonic() -> float:
        return clock[0]

    delays: list[float] = []

    with ExitStack() as locks:

        def leave_one_second_and_hold() -> None:
            clock[0] = TIME_LIMIT.total_seconds() - 1.0
            locks.enter_context(row_locked_elsewhere(Region, system.region.pk))

        fake_version(monkeypatch, before_return=leave_one_second_and_hold)
        with short_lock_timeout(), CaptureQueriesContext(connection) as queries:
            deliver_retrospective_unit(unit.pk, monotonic=monotonic, wait=delays.append)

    unit.refresh_from_db()
    assert delays == []
    assert not any("FOR UPDATE SKIP LOCKED" in q["sql"] for q in queries)
    assert (unit.status, unit.attempts) == ("running", 1)
    assert unit.lease_token is not None
    assert not MethodIssue.objects.filter(plant=plant).exists()
    assert finish_logs(pyracast_logs, "job_finish_contended", unit.pk) == [
        (
            logging.WARNING,
            f"job_finish_contended kind=retrospective job_id={unit.pk} "
            "error_type=LockNotAvailable retries=0 outcome=lease_fallback",
        )
    ]


def test_defer_contended_handles_contention_ownership_and_deleted_unit(
    monkeypatch: pytest.MonkeyPatch,
    settings: LazySettings,
) -> None:
    system, _, facts = retrospective_plant(monkeypatch)
    recorded_access(monkeypatch, settings)
    request = start(system, facts)
    unit = request.units.get()
    scope = retrospective_runtime.UnitScope(
        unit.pk, request.pk, facts.plant.pk, system.region.pk, system.tenant.pk
    )
    lease = retrospective_runtime._claim(scope)
    assert lease is not None
    result = retrospective_runtime.RetrospectiveResult([], None, None)

    deadlock = OperationalError("deadlock")
    deadlock.__cause__ = psycopg.errors.DeadlockDetected()
    monkeypatch.setattr(
        retrospective_runtime, "_retry", lambda *_a, **_kw: (_ for _ in ()).throw(deadlock)
    )
    assert retrospective_runtime._defer_contended(scope, lease, result) == "lease_fallback"

    canceled = OperationalError("canceled")
    canceled.__cause__ = psycopg.errors.QueryCanceled()
    monkeypatch.setattr(
        retrospective_runtime, "_retry", lambda *_a, **_kw: (_ for _ in ()).throw(canceled)
    )
    with pytest.raises(OperationalError) as caught:
        retrospective_runtime._defer_contended(scope, lease, result)
    assert caught.value is canceled

    monkeypatch.setattr(timezone, "now", lambda: lease.expires_at)
    assert retrospective_runtime._defer_contended(scope, lease, result) == "ownership_lost"

    RetrospectiveUnit.objects.filter(pk=unit.pk).delete()
    assert retrospective_runtime._defer_contended(scope, lease, result) == "ownership_lost"
    with transaction.atomic():
        assert scope.lock(nowait=True) is None
