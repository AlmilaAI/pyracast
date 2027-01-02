from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from threading import Barrier, Event
from uuid import uuid4

import pytest
from django.db import connections
from django.utils import timezone
from dramatiq import Message
from dramatiq.brokers.stub import StubBroker

from pyracast.accounts.authorization import Member
from pyracast.background.failures import PhaseOutcome
from pyracast.hosted_weather.models import (
    HostedRun,
    HostedRunWithdrawal,
    WithdrawalReplacementState,
)
from pyracast.openmeteo.access import Mode
from pyracast.orchestration.dispatcher import phases
from pyracast.orchestration.kinds import METHOD_ISSUE, register_actors
from pyracast.plants.capacity import Values
from pyracast.plants.models import MethodFactsOrigin, MethodIssue, Plant, PlantMethodFacts
from pyracast.plants.operations import create_plant
from pyracast.plants.parameters import PlantParameters
from pyracast.regions.models import Region, RegionStatus
from pyracast.regions.review import set_review_status
from pyracast.trash import trash_region
from pyracast.update_clock import window_checks
from tests.support.budgets import assert_scale_invariant, captured_statements
from tests.support.domain import NOW, System
from tests.support.hosted_weather import seed_hosted_run
from tests.support.method_issues import HISTORY_FROM, enroll
from tests.support.method_issues import LIVE_SLOT as SLOT
from tests.support.plant_operations import make_plant

pytestmark = pytest.mark.django_db(transaction=True)


def method_phase() -> tuple[StubBroker, Callable[[], PhaseOutcome]]:
    broker = StubBroker()
    actors = register_actors(broker)
    return broker, lambda: dict(phases(actors, timezone.now()))["method"]()


def enrolled_plant(system: System, monkeypatch: pytest.MonkeyPatch) -> Plant:
    added = Region.objects.count()
    region = Region.objects.create(
        tenant=system.tenant,
        name=f"Site {added}",
        latitude=40 + added / 100,
        longitude=30,
        timezone="Europe/Istanbul",
    )
    set_review_status(region, RegionStatus.APPROVED, now=NOW - timedelta(days=100))
    with monkeypatch.context() as clock:
        clock.setattr(timezone, "now", lambda: NOW - timedelta(days=100))
        plant = create_plant(
            Member(system.member),
            system.tenant.pk,
            region.pk,
            PlantParameters(production_start=date(2025, 10, 23), name="Plant"),
            Values(100, 130, date(2025, 10, 23)),
        )
    enroll(system, plant, monkeypatch)
    return plant


def test_dispatch_uses_the_morning_after_enrollment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pyracast.method_forecasts.models import MethodSlotJob

    system, plant = make_plant(monkeypatch)
    _, dispatch = method_phase()
    monkeypatch.setattr(timezone, "now", lambda: SLOT - timedelta(seconds=1))
    dispatch()
    assert not MethodSlotJob.objects.exists()
    enroll(system, plant, monkeypatch, at=SLOT - timedelta(hours=1))
    dispatch()
    assert not MethodSlotJob.objects.exists()

    monkeypatch.setattr(timezone, "now", lambda: SLOT)
    dispatch()
    assert list(MethodSlotJob.objects.values_list("plant_id", "slot_at")) == [(plant.pk, SLOT)]

    monkeypatch.setattr(timezone, "now", lambda: SLOT + timedelta(days=1))
    dispatch()
    assert list(MethodSlotJob.objects.order_by("slot_at").values_list("status", "last_error")) == [
        ("stale", "superseded"),
        ("pending", ""),
    ]


@pytest.mark.parametrize("inactive", ["unqualified", "trashed"])
def test_dispatch_skips_an_enrolled_plant_outside_an_eligible_region(
    monkeypatch: pytest.MonkeyPatch, inactive: str
) -> None:
    from pyracast.method_forecasts.models import MethodSlotJob

    system, plant = make_plant(monkeypatch)
    enroll(system, plant, monkeypatch)
    if inactive == "unqualified":
        system.region.timezone = "Europe/Berlin"
        system.region.save(update_fields=("timezone",))
    if inactive == "trashed":
        trash_region(Member(system.member), system.tenant.pk, system.region.pk)
    monkeypatch.setattr(timezone, "now", lambda: SLOT)
    assert method_phase()[1]().published == 1
    assert not MethodSlotJob.objects.exists()


def test_two_dispatchers_create_one_job_for_the_update_slot(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pyracast.method_forecasts.models import MethodSlotJob

    system, plant = make_plant(monkeypatch)
    enroll(system, plant, monkeypatch)
    monkeypatch.setattr(timezone, "now", lambda: SLOT)
    ready = Barrier(2)

    def dispatch() -> None:
        try:
            operation = method_phase()[1]
            ready.wait(timeout=5)
            operation()
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=2) as workers:
        for result in (workers.submit(dispatch), workers.submit(dispatch)):
            result.result(timeout=10)
    assert list(MethodSlotJob.objects.values_list("plant_id", "slot_at")) == [(plant.pk, SLOT)]


@pytest.mark.django_db(transaction=True, databases=["default", "auth_cache"])
def test_a_plant_scheduling_failure_keeps_ready_jobs_publishable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pyracast.method_forecasts import slots
    from tests.support.method_issues import pending_slot

    system, plant = make_plant(monkeypatch)
    enroll(system, plant, monkeypatch)
    job = pending_slot(plant)
    enrolled_plant(system, monkeypatch)
    monkeypatch.setattr(timezone, "now", lambda: SLOT)

    def unavailable(*args: object) -> None:
        raise RuntimeError("Scheduling was interrupted")

    monkeypatch.setattr(slots, "beginning", unavailable)
    monkeypatch.setattr(slots, "began_at", unavailable)
    monkeypatch.setitem(connections["default"].settings_dict, "CONN_MAX_AGE", 0)
    connections["default"].close()
    broker, dispatch = method_phase()
    first = dispatch()
    assert first == PhaseOutcome(published=3, error="method_plants_failed:1")
    for _ in range(2):
        assert (
            Message.decode(broker.queues["method"].get_nowait()).actor_name
            == "collect_morning_weather"
        )
    assert Message.decode(broker.queues["method"].get_nowait()).args == (job.pk,)
    assert dispatch() == PhaseOutcome(published=3)


@pytest.mark.django_db(transaction=True, databases=["default", "auth_cache"])
@pytest.mark.parametrize("hour", [7, 14])
def test_the_method_phase_does_not_grow_with_plants_whose_morning_is_open(
    monkeypatch: pytest.MonkeyPatch, hour: int
) -> None:
    from pyracast.method_forecasts.models import MethodSlotJob
    from pyracast.plants.morning_work import method_work_due

    system, _ = make_plant(monkeypatch)
    now = SLOT.replace(hour=hour)
    _, dispatch = method_phase()

    def seed(count: int) -> None:
        for _ in range(count):
            MethodSlotJob.objects.create(
                plant=enrolled_plant(system, monkeypatch),
                slot_at=SLOT,
                available_at=SLOT,
                status="succeeded",
            )
        monkeypatch.setattr(timezone, "now", lambda: now)

    assert_scale_invariant(seed, dispatch, small=2, large=20)
    assert not method_work_due(now, now)
    unscheduled = enrolled_plant(system, monkeypatch)
    monkeypatch.setattr(timezone, "now", lambda: now)
    dispatch()
    assert MethodSlotJob.objects.filter(plant=unscheduled, slot_at=SLOT).exists()


@pytest.mark.django_db(transaction=True, databases=["default", "auth_cache"])
def test_method_work_due_and_history_allowed_isolate_shadow_jobs_in_both_directions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pyracast.metering.market_priority import history_allowed
    from pyracast.method_forecasts.models import MethodSlotJob, SlotPhase, SlotStatus
    from pyracast.method_forecasts.retrospective_throttle import live_work_open
    from pyracast.plants.morning_work import method_work_due

    system, plant = make_plant(monkeypatch)
    enroll(system, plant, monkeypatch)
    shadow_at = datetime(2026, 12, 20, 10, 20, tzinfo=UTC)
    shadow_slot = datetime(2026, 12, 20, 10, 15, tzinfo=UTC)
    morning_slot = datetime(2026, 12, 20, 5, 40, tzinfo=UTC)

    # (i) A plant with only a SHADOW job pending or running does not open morning work.
    shadow_job = MethodSlotJob.objects.create(
        plant=plant,
        slot_at=shadow_slot,
        phase=SlotPhase.SHADOW,
        available_at=shadow_slot,
        status=SlotStatus.PENDING,
    )
    assert method_work_due(shadow_at, shadow_at) is False
    assert live_work_open(shadow_at) is False

    MethodSlotJob.objects.filter(pk=shadow_job.pk).update(
        status=SlotStatus.RUNNING,
        lease_token=uuid4(),
        lease_expires_at=shadow_at + timedelta(minutes=10),
    )
    assert method_work_due(shadow_at, shadow_at) is False
    assert live_work_open(shadow_at) is False

    MethodSlotJob.objects.create(
        plant=plant,
        slot_at=morning_slot,
        phase=SlotPhase.WINDOW,
        available_at=morning_slot,
        status=SlotStatus.SUCCEEDED,
        finished_at=morning_slot + timedelta(minutes=5),
    )
    assert method_work_due(shadow_at, shadow_at) is False
    assert live_work_open(shadow_at) is False

    # (ii) Yesterday's succeeded SHADOW job + today's pending morning CATCH_UP job keeps
    # method_work_due == True and history_allowed == False (single-join positive morning_phase).
    MethodSlotJob.objects.filter(plant=plant).delete()
    yesterday_shadow = datetime(2026, 12, 19, 10, 15, tzinfo=UTC)
    catch_up_at = datetime(2026, 12, 20, 6, 25, tzinfo=UTC)
    MethodSlotJob.objects.create(
        plant=plant,
        slot_at=yesterday_shadow,
        phase=SlotPhase.SHADOW,
        available_at=yesterday_shadow,
        status=SlotStatus.SUCCEEDED,
        finished_at=yesterday_shadow + timedelta(minutes=5),
    )
    MethodSlotJob.objects.create(
        plant=plant,
        slot_at=morning_slot,
        phase=SlotPhase.CATCH_UP,
        available_at=catch_up_at,
        status=SlotStatus.PENDING,
    )
    assert method_work_due(catch_up_at, catch_up_at) is True
    assert history_allowed(catch_up_at) is False


def test_a_queued_message_of_the_hidden_forecast_does_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pyracast.method_forecasts.models import MethodSlotJob, SlotPhase
    from pyracast.method_forecasts.runtime import deliver_method_issue

    system, plant = make_plant(monkeypatch)
    enroll(system, plant, monkeypatch)
    hidden_at = SLOT.replace(hour=10, minute=15)
    hidden = MethodSlotJob.objects.create(
        plant=plant, slot_at=hidden_at, available_at=hidden_at, phase=SlotPhase.SHADOW
    )
    monkeypatch.setattr(timezone, "now", lambda: hidden_at)

    METHOD_ISSUE.deliver(hidden.pk)
    deliver_method_issue(hidden.pk)

    before = (hidden.status, hidden.attempts, hidden.started_check_at)
    hidden.refresh_from_db()
    assert (hidden.status, hidden.attempts, hidden.started_check_at) == before
    assert not MethodIssue.objects.exists()


def _revise_facts_for_withdrawal(system: System, plant: Plant, *, at: datetime) -> PlantMethodFacts:
    first_hour = at.replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(days=1)

    def make_run(start: datetime) -> HostedRun:
        return seed_hosted_run(
            version=1,
            first_hour=start,
            sha256=uuid4().hex + uuid4().hex,
            latitude=Decimal(f"{plant.region.latitude:.2f}"),
            longitude=Decimal(f"{plant.region.longitude:.2f}"),
            cell_latitude=plant.region.latitude,
            cell_longitude=plant.region.longitude,
            mode=Mode.PAID,
            model="icon_global",
            kind="fixed_24h",
            hour_count=24,
            elevation_m=750.0,
            fetched_at=at - timedelta(hours=2),
            ghi=[200.0] * 24,
            dni=[200.0] * 24,
            dhi=[50.0] * 24,
            temperature_2m=[18.0] * 24,
            wind_speed_10m=[2.0] * 24,
            request={},
        )

    withdrawn_run = make_run(first_hour)
    replacement_run = make_run(first_hour - timedelta(days=1))
    withdrawal = HostedRunWithdrawal.objects.create(
        run=withdrawn_run,
        withdrawn_at=at - timedelta(hours=1),
        actor=system.admin,
        reason="Corrupt weather run",
        replacement_state=WithdrawalReplacementState.NO_FEED,
    )
    return PlantMethodFacts.objects.create(
        plant=plant,
        revision=2,
        altitude_m=1005.0,
        latitude=plant.region.latitude,
        longitude=plant.region.longitude,
        history_from=HISTORY_FROM,
        recorded_at=at,
        effective_from=at,
        origin=MethodFactsOrigin.SYSTEM,
        source_run=replacement_run,
        reassessed_for_withdrawal=withdrawal,
    )


@pytest.mark.django_db(transaction=True, databases=["default", "auth_cache"])
def test_opening_morning_slots_uses_the_same_statements_at_5_and_50_plants(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pyracast.method_forecasts import scheduler
    from pyracast.method_forecasts.models import MethodSlotJob, SlotStatus

    system, _ = make_plant(monkeypatch)
    day_0 = SLOT - timedelta(days=2)
    day_1 = SLOT - timedelta(days=1)
    day_2 = SLOT

    def add_plants(count: int, *, prior_slot: datetime) -> list[Plant]:
        created = [enrolled_plant(system, monkeypatch) for _ in range(count)]
        _revise_facts_for_withdrawal(system, created[0], at=day_0)
        MethodSlotJob.objects.bulk_create(
            [
                MethodSlotJob(plant=plant, slot_at=prior_slot, available_at=prior_slot)
                for plant in created
            ]
        )
        return created

    plants_5 = add_plants(5, prior_slot=day_0)
    monkeypatch.setattr(timezone, "now", lambda: day_1)
    with captured_statements() as statements_at_5:
        scheduler._schedule_enrolled(day_1)

    assert MethodSlotJob.objects.filter(slot_at=day_1).count() == 5
    assert (
        MethodSlotJob.objects.filter(
            plant__in=plants_5, slot_at=day_0, status=SlotStatus.STALE, last_error="superseded"
        ).count()
        == 5
    )

    add_plants(45, prior_slot=day_1)
    monkeypatch.setattr(timezone, "now", lambda: day_2)
    with captured_statements() as statements_at_50:
        scheduler._schedule_enrolled(day_2)

    assert MethodSlotJob.objects.filter(slot_at=day_2).count() == 50
    assert (
        MethodSlotJob.objects.filter(
            slot_at=day_1, status=SlotStatus.STALE, last_error="superseded"
        ).count()
        == 50
    )
    assert len(statements_at_5) == len(statements_at_50), (
        f"opening morning slots grew with fleet size: "
        f"{len(statements_at_5)} at 5 plants, {len(statements_at_50)} at 50 plants"
    )


@pytest.mark.django_db(transaction=True, databases=["default", "auth_cache"])
def test_one_failing_plant_does_not_stop_the_others_from_getting_morning_slots(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pyracast.method_forecasts import scheduler
    from pyracast.method_forecasts.models import MethodSlotJob, SlotStatus

    system, _ = make_plant(monkeypatch)
    first = enrolled_plant(system, monkeypatch)
    failing = enrolled_plant(system, monkeypatch)
    last = enrolled_plant(system, monkeypatch)
    yesterday = SLOT - timedelta(days=1)
    for plant in (first, failing, last):
        MethodSlotJob.objects.create(plant=plant, slot_at=yesterday, available_at=yesterday)
    bad_old_id = MethodSlotJob.objects.get(plant=failing, slot_at=yesterday).pk

    monkeypatch.setattr(timezone, "now", lambda: SLOT)
    monkeypatch.setattr(scheduler.DEFERRED, "_until", {})

    locked = Event()
    release = Event()

    def hold_lock() -> None:
        conn = connections["default"]
        try:
            with conn.cursor() as cursor:
                cursor.execute("BEGIN")
                cursor.execute(
                    "SELECT id FROM method_forecasts_methodslotjob WHERE id = %s FOR UPDATE",
                    [bad_old_id],
                )
                locked.set()
                release.wait(timeout=10)
                cursor.execute("ROLLBACK")
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=1) as locker:
        future = locker.submit(hold_lock)
        assert locked.wait(timeout=5)
        try:
            with connections["default"].cursor() as cursor:
                cursor.execute("SET lock_timeout = '50ms'")
            _, dispatch = method_phase()
            outcome = dispatch()
            assert outcome.error == "method_plants_failed:1"
            assert list(
                MethodSlotJob.objects.filter(slot_at=SLOT)
                .order_by("plant_id")
                .values_list("plant_id", "available_at")
            ) == [
                (first.pk, window_checks(SLOT)[0]),
                (last.pk, window_checks(SLOT)[0]),
            ]
            assert (
                MethodSlotJob.objects.get(plant=first, slot_at=yesterday).status == SlotStatus.STALE
            )
            assert (
                MethodSlotJob.objects.get(plant=last, slot_at=yesterday).status == SlotStatus.STALE
            )
            assert (
                MethodSlotJob.objects.get(plant=failing, slot_at=yesterday).status
                == SlotStatus.PENDING
            )
            # The failing plant is deferred, so the next cycle finishes without error.
            assert dispatch().error == ""
        finally:
            release.set()
            future.result(timeout=10)
            with connections["default"].cursor() as cursor:
                cursor.execute("RESET lock_timeout")


@pytest.mark.django_db(transaction=True, databases=["default", "auth_cache"])
def test_two_dispatchers_open_morning_slots_for_multiple_plants_at_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import structlog.testing

    from pyracast.method_forecasts.models import MethodSlotJob, SlotStatus

    system, _ = make_plant(monkeypatch)
    plants = [enrolled_plant(system, monkeypatch) for _ in range(10)]
    yesterday = SLOT - timedelta(days=1)
    for plant in plants[:5]:
        MethodSlotJob.objects.create(plant=plant, slot_at=yesterday, available_at=yesterday)
    _revise_facts_for_withdrawal(system, plants[0], at=yesterday)
    _revise_facts_for_withdrawal(system, plants[6], at=yesterday)

    monkeypatch.setattr(timezone, "now", lambda: SLOT)
    ready = Barrier(2)

    def dispatch() -> PhaseOutcome:
        try:
            operation = method_phase()[1]
            ready.wait(timeout=5)
            return operation()
        finally:
            connections.close_all()

    with structlog.testing.capture_logs() as logs, ThreadPoolExecutor(max_workers=2) as workers:
        outcomes = [
            future.result(timeout=15)
            for future in (workers.submit(dispatch), workers.submit(dispatch))
        ]
    assert [o.error for o in outcomes] == ["", ""]
    assert not [entry for entry in logs if entry.get("event") == "method_plants_batch_failed"]
    assert list(
        MethodSlotJob.objects.filter(slot_at=SLOT)
        .order_by("plant_id")
        .values_list("plant_id", "available_at")
    ) == [(plant.pk, window_checks(SLOT)[0]) for plant in sorted(plants, key=lambda p: p.pk)]
    assert (
        MethodSlotJob.objects.filter(
            slot_at=yesterday, status=SlotStatus.STALE, last_error="superseded"
        ).count()
        == 5
    )


@pytest.mark.django_db(transaction=True, databases=["default", "auth_cache"])
def test_mornings_to_open_matches_morning_to_open_for_revised_and_ineligible_plants(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pyracast.method_forecasts.slots import morning_to_open, mornings_to_open

    system, _ = make_plant(monkeypatch)
    eligible = enrolled_plant(system, monkeypatch)
    revised_facts = _revise_facts_for_withdrawal(system, eligible, at=SLOT - timedelta(days=1))
    revised_facts.plant = eligible

    late_approved = enrolled_plant(system, monkeypatch)
    Region.objects.filter(pk=late_approved.region_id).update(approved_at=SLOT + timedelta(hours=1))
    late_approved.region.refresh_from_db()
    late_facts = PlantMethodFacts.objects.select_related("plant__region").get(plant=late_approved)

    rows = [revised_facts, late_facts]
    now = SLOT + timedelta(hours=2)
    assert morning_to_open(revised_facts, now) == SLOT
    assert morning_to_open(late_facts, now) is None
    assert mornings_to_open(rows, now) == {eligible.pk: SLOT}
    # After Istanbul midnight the morning's day is over for every plant.
    after_midnight = SLOT.replace(hour=21, minute=30)
    assert mornings_to_open(rows, after_midnight) == {}


@pytest.mark.django_db(transaction=True, databases=["default", "auth_cache"])
def test_opening_morning_slots_does_not_deadlock_with_a_worker_locking_the_plant(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from django.db import transaction

    from pyracast.method_forecasts import scheduler
    from pyracast.method_forecasts.models import MethodSlotJob, SlotStatus
    from pyracast.method_forecasts.runtime import Scope

    system, _ = make_plant(monkeypatch)
    plant = enrolled_plant(system, monkeypatch)
    yesterday = SLOT - timedelta(days=1)
    old_job = MethodSlotJob.objects.create(plant=plant, slot_at=yesterday, available_at=yesterday)
    facts = PlantMethodFacts.objects.select_related("plant__region").get(plant=plant)
    scope = Scope(old_job.pk, plant.pk, plant.region_id, system.tenant.pk)

    worker_holds_plant = Event()
    let_worker_lock_job = Event()

    def worker() -> SlotStatus:
        conn = connections["default"]

        def pause_before_job_lock(
            execute: Callable[..., object],
            sql: str,
            params: object,
            many: bool,
            context: dict[str, object],
        ) -> object:
            if '"method_forecasts_methodslotjob"' in sql and "FOR UPDATE" in sql:
                worker_holds_plant.set()
                assert let_worker_lock_job.wait(timeout=5)
            return execute(sql, params, many, context)

        try:
            with conn.execute_wrapper(pause_before_job_lock), transaction.atomic():
                locked = scope.lock()
                assert locked is not None
                return SlotStatus(locked.status)
        finally:
            connections.close_all()

    def dispatcher() -> list[str]:
        conn = connections["default"]
        locks: list[str] = []

        def release_worker(
            execute: Callable[..., object],
            sql: str,
            params: object,
            many: bool,
            context: dict[str, object],
        ) -> object:
            if '"plants_plant"' in sql and "FOR " in sql:
                locks.append(sql)
                let_worker_lock_job.set()
            elif 'UPDATE "method_forecasts_methodslotjob"' in sql:
                locks.append(sql)
            result = execute(sql, params, many, context)
            if 'UPDATE "method_forecasts_methodslotjob"' in sql:
                let_worker_lock_job.set()
            return result

        try:
            assert worker_holds_plant.wait(timeout=5)
            with conn.execute_wrapper(release_worker):
                scheduler._schedule_batch([facts], SLOT)
            return locks
        finally:
            let_worker_lock_job.set()
            connections.close_all()

    with ThreadPoolExecutor(max_workers=2) as pool:
        worker_future = pool.submit(worker)
        dispatcher_future = pool.submit(dispatcher)
        worker_status = worker_future.result(timeout=15)
        dispatcher_locks = dispatcher_future.result(timeout=15)

    assert len(dispatcher_locks) == 2
    assert '"plants_plant"."id"' in dispatcher_locks[0]
    assert "ORDER BY 1 ASC FOR NO KEY UPDATE" in dispatcher_locks[0]
    assert 'UPDATE "method_forecasts_methodslotjob"' in dispatcher_locks[1]
    assert worker_status == SlotStatus.PENDING
    old_job.refresh_from_db()
    assert old_job.status == SlotStatus.STALE
    assert MethodSlotJob.objects.filter(plant=plant, slot_at=SLOT).exists()


@pytest.mark.django_db(transaction=True, databases=["default", "auth_cache"])
def test_pk_conflict_fails_batch_logs_once_without_row_values_and_keeps_old_job(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import structlog.testing

    from pyracast.method_forecasts import scheduler
    from pyracast.method_forecasts.models import MethodSlotJob, SlotStatus

    system, _ = make_plant(monkeypatch)
    first = enrolled_plant(system, monkeypatch)
    second = enrolled_plant(system, monkeypatch)
    Region.objects.filter(pk=first.region_id).update(name="Canary Alpha Site")
    Region.objects.filter(pk=second.region_id).update(name="Canary Beta Site")
    yesterday = SLOT - timedelta(days=1)
    old_first, old_second = MethodSlotJob.objects.bulk_create(
        [
            MethodSlotJob(plant=first, slot_at=yesterday, available_at=yesterday),
            MethodSlotJob(plant=second, slot_at=yesterday, available_at=yesterday),
        ]
    )
    assert old_second.pk == old_first.pk + 1

    with connections["default"].cursor() as cursor:
        cursor.execute(
            "SELECT setval("
            "pg_get_serial_sequence('method_forecasts_methodslotjob', 'id'), %s, false)",
            [old_first.pk],
        )

    monkeypatch.setattr(timezone, "now", lambda: SLOT)
    monkeypatch.setattr(scheduler.DEFERRED, "_until", {})

    with structlog.testing.capture_logs() as logs:
        _, dispatch = method_phase()
        outcome = dispatch()

    assert outcome.error == "method_plants_failed:1"
    batch_logs = [entry for entry in logs if entry.get("event") == "method_plants_batch_failed"]
    assert len(batch_logs) == 1
    assert set(batch_logs[0]) == {
        "event",
        "log_level",
        "plants",
        "error_type",
        "origin",
        "cause_types",
        "sqlstate",
        "constraint_name",
    }
    assert batch_logs[0]["log_level"] == "error"
    assert batch_logs[0]["sqlstate"] == "23505"
    assert batch_logs[0]["constraint_name"] == "method_forecasts_methodslotjob_pkey"
    assert batch_logs[0]["plants"] == 2
    assert "Canary" not in str(batch_logs[0])

    # Batch failure is logged before single-plant fallback failures.
    plant_log_indices = [
        index for index, entry in enumerate(logs) if entry.get("event") == "method_plant_failed"
    ]
    batch_log_index = logs.index(batch_logs[0])
    assert len(plant_log_indices) == 1
    assert batch_log_index < plant_log_indices[0]

    # First plant failed to insert, so its old job stays PENDING; second plant succeeded.
    old_first.refresh_from_db()
    old_second.refresh_from_db()
    assert old_first.status == SlotStatus.PENDING
    assert not MethodSlotJob.objects.filter(plant=first, slot_at=SLOT).exists()
    assert old_second.status == SlotStatus.STALE
    assert MethodSlotJob.objects.filter(plant=second, slot_at=SLOT).exists()


@pytest.mark.django_db(transaction=True, databases=["default", "auth_cache"])
def test_existing_morning_slot_keeps_its_old_job_unchanged_in_batch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pyracast.method_forecasts import scheduler
    from pyracast.method_forecasts.models import MethodSlotJob, SlotStatus

    system, _ = make_plant(monkeypatch)
    already = enrolled_plant(system, monkeypatch)
    fresh = enrolled_plant(system, monkeypatch)
    yesterday = SLOT - timedelta(days=1)
    old_already = MethodSlotJob.objects.create(
        plant=already, slot_at=yesterday, available_at=yesterday
    )
    old_fresh = MethodSlotJob.objects.create(plant=fresh, slot_at=yesterday, available_at=yesterday)
    facts_rows = list(
        PlantMethodFacts.objects.select_related("plant__region")
        .filter(plant__in=(already, fresh))
        .order_by("plant_id")
    )
    # Another writer opens `already` between the enrolled read and the batch lock.
    MethodSlotJob.objects.create(plant=already, slot_at=SLOT, available_at=SLOT)

    scheduler._schedule_batch(facts_rows, SLOT)

    old_already.refresh_from_db()
    old_fresh.refresh_from_db()
    assert old_already.status == SlotStatus.PENDING
    assert old_fresh.status == SlotStatus.STALE
    assert MethodSlotJob.objects.filter(plant=fresh, slot_at=SLOT).exists()

    # When every plant already has the morning slot, the batch is a no-op.
    scheduler._schedule_batch(facts_rows, SLOT)
    old_already.refresh_from_db()
    assert old_already.status == SlotStatus.PENDING


@pytest.mark.django_db(transaction=True, databases=["default", "auth_cache"])
def test_mornings_to_open_skips_plants_whose_facts_vanish_between_reads(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pyracast.method_forecasts import scheduler
    from pyracast.method_forecasts.models import MethodSlotJob
    from pyracast.method_forecasts.slots import morning_to_open, mornings_to_open

    system, _ = make_plant(monkeypatch)
    kept = enrolled_plant(system, monkeypatch)
    vanished_row = enrolled_plant(system, monkeypatch)
    vanished_epoch = enrolled_plant(system, monkeypatch)
    epoch_facts = _revise_facts_for_withdrawal(system, vanished_epoch, at=SLOT - timedelta(days=1))
    epoch_facts.plant = vanished_epoch

    kept_facts = PlantMethodFacts.objects.select_related("plant__region").get(plant=kept)
    deleted_facts = PlantMethodFacts.objects.select_related("plant__region").get(plant=vanished_row)

    # Between the first and second reads: one facts row is deleted, and another plant's region moves
    # so its site-epoch query matches nothing.
    PlantMethodFacts.objects.filter(pk=deleted_facts.pk).delete()
    Region.objects.filter(pk=vanished_epoch.region_id).update(
        latitude=vanished_epoch.region.latitude + 1.0
    )

    assert mornings_to_open([kept_facts, deleted_facts, epoch_facts], SLOT) == {kept.pk: SLOT}
    assert morning_to_open(epoch_facts, SLOT) is None
    scheduler._schedule(epoch_facts, SLOT)
    assert not MethodSlotJob.objects.filter(plant=vanished_epoch, slot_at=SLOT).exists()
