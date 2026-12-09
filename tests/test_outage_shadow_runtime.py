from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import date, datetime, timedelta
from threading import Barrier
from unittest.mock import Mock

import pytest
from django.db import connection, connections, transaction
from django.utils import timezone
from dramatiq.brokers.stub import StubBroker

from pyracast.accounts.authorization import Member
from pyracast.background import failures
from pyracast.background.deadlines import LEASE
from pyracast.background.failures import BACK_OFF
from pyracast.db import read_snapshot
from pyracast.incidents.candidates import sync_signals
from pyracast.incidents.models import OutageCandidate
from pyracast.method_forecasts import outage_shadow_runtime as runtime
from pyracast.method_forecasts.models import OutageShadowSample
from pyracast.orchestration import dispatcher
from pyracast.orchestration.kinds import OUTAGE_SHADOW, register_actors
from pyracast.plants.models import MethodIssue, Plant, PlantMethodFacts
from pyracast.plants.outage_signals import OutageSignal
from pyracast.trash import RETENTION, purge_expired, trash_region
from tests.support.method_issues import LIVE_SLOT, VERSION, capacity_of, enroll
from tests.support.plant_operations import make_plant

pytestmark = pytest.mark.django_db(transaction=True)

DAY = timedelta(days=1)
HOUR = timedelta(hours=1)
TARGET = LIVE_SLOT.date() + DAY
NOW = (LIVE_SLOT + 3 * DAY).replace(hour=12)


def issue(
    plant: Plant, facts: PlantMethodFacts, target: date, reference: datetime, mode: str = "paid"
) -> MethodIssue:
    return MethodIssue.objects.create(
        plant=plant,
        capacity=capacity_of(plant),
        facts=facts,
        configuration=plant.current_configuration,
        version=VERSION,
        slot_at=reference,
        reference_at=reference,
        target_date=target,
        issued_at=reference + timedelta(minutes=1),
        cutoff_at=reference + HOUR,
        mode=mode,
        status="issued",
        payloads={},
        steps={},
        outage_scenarios={},
    )


def candidate(plant: Plant, at: datetime, monkeypatch: pytest.MonkeyPatch, *, kind: str) -> None:
    start = LIVE_SLOT - 3 * DAY
    reading = OutageSignal(
        kind="short_stop" if kind == "short_stop" else "persistent_derating",
        starts_at=start,
        ends_at=None,
        observed_through=start + HOUR,
        severity=0.5,
        actual_mwh=1,
        expected_mwh=2,
        status="ongoing",
        evidence={
            "configuration_id": plant.current_configuration_id,
            "comparison_intervals": [[start.isoformat(), (start + HOUR).isoformat()]],
        },
        algorithm_version="shadow-test-v1",
    )
    with monkeypatch.context() as clock:
        clock.setattr(timezone, "now", lambda: at)
        sync_signals(
            plant.pk, signals=[reading], evaluated_at=at, evidence_start=start, evidence_end=at
        )


def test_shadow_admission_selects_one_eligible_recent_pair_and_stores_a_snapshot(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = make_plant(monkeypatch)
    facts = enroll(system, plant, monkeypatch)
    issue(plant, facts, TARGET, LIVE_SLOT)
    issue(plant, facts, TARGET, LIVE_SLOT - HOUR)
    issue(plant, facts, TARGET + DAY, LIVE_SLOT + DAY, mode="free")
    issue(plant, facts, TARGET - DAY, LIVE_SLOT - 2 * DAY)
    issue(plant, facts, TARGET - 9 * DAY, LIVE_SLOT - 9 * DAY)
    actor = OUTAGE_SHADOW.make_actor(StubBroker())
    candidate(plant, LIVE_SLOT, monkeypatch, kind="short_stop")
    assert runtime.dispatch_outage_shadow(actor, now=NOW) == 0

    candidate(plant, LIVE_SLOT - HOUR, monkeypatch, kind="persistent_derating")
    assert runtime.dispatch_outage_shadow(actor, now=NOW) == 1
    assert runtime.dispatch_outage_shadow(actor, now=NOW) == 0
    row = OutageShadowSample.objects.get(plant=plant)
    assert row.target_date == TARGET
    values: dict[str, object] = {"summary": {"status": "paired", "provisional_paired_hours": 2}}

    def evaluate(scoped: Plant, first: date, last: date, now: datetime) -> dict[str, object]:
        assert (scoped.pk, first, last, now) == (plant.pk, TARGET, TARGET, NOW)
        with connection.cursor() as cursor:
            cursor.execute("SHOW transaction_read_only")
            assert cursor.fetchone() == ("on",)
        return values

    monkeypatch.setattr(timezone, "now", lambda: NOW)
    monkeypatch.setattr(runtime, "evaluate_outage_shadow", evaluate)
    runtime.deliver_outage_shadow(row.pk)
    runtime.deliver_outage_shadow(row.pk)
    assert runtime.dispatch_outage_shadow(actor, now=NOW) == 0
    row.refresh_from_db()
    assert row.evaluated_at == NOW
    assert row.result == values
    assert row.attempts == 1
    assert row.reserved_until is None
    assert row.claimed_until is None

    trash_region(Member(system.member), system.tenant.pk, system.region.pk)
    assert purge_expired(NOW + RETENTION + DAY)["plants"] == 1
    assert not OutageShadowSample.objects.filter(pk=row.pk).exists()


def test_admission_excludes_an_earlier_decision_but_keeps_later_decisions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = make_plant(monkeypatch)
    facts = enroll(system, plant, monkeypatch)
    issue(plant, facts, TARGET, LIVE_SLOT)
    candidate(plant, LIVE_SLOT - HOUR, monkeypatch, kind="short_stop")
    OutageCandidate.objects.filter(plant=plant).update(
        review_status="rejected", reviewed_at=LIVE_SLOT - HOUR, reviewed_by=system.member
    )
    actor = OUTAGE_SHADOW.make_actor(StubBroker())
    assert runtime.dispatch_outage_shadow(actor, now=NOW) == 0

    OutageCandidate.objects.filter(plant=plant).update(reviewed_at=LIVE_SLOT + HOUR)
    assert runtime.dispatch_outage_shadow(actor, now=NOW) == 1


@pytest.mark.parametrize(("retired_at", "admitted"), [(-HOUR / 2, 0), (timedelta(0), 1), (HOUR, 1)])
def test_shadow_admission_counts_a_retired_candidate_only_until_its_retirement(
    monkeypatch: pytest.MonkeyPatch, retired_at: timedelta, admitted: int
) -> None:
    from pyracast.incidents.candidate_retirement import retire_scan_results

    system, plant = make_plant(monkeypatch)
    facts = enroll(system, plant, monkeypatch)
    issue(plant, facts, TARGET, LIVE_SLOT)
    candidate(plant, LIVE_SLOT - HOUR, monkeypatch, kind="short_stop")
    configuration_id = plant.current_configuration_id
    assert configuration_id is not None
    with transaction.atomic():
        retire_scan_results(
            plant.pk,
            configuration_id=configuration_id,
            meter_identity_id=None,
            retired_at=LIVE_SLOT + retired_at,
        )
    actor = OUTAGE_SHADOW.make_actor(StubBroker())
    assert runtime.dispatch_outage_shadow(actor, now=NOW) == admitted
    assert OutageShadowSample.objects.filter(plant=plant).count() == admitted


def test_shadow_yields_to_the_live_window_from_dispatch_through_delivery(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, plant = make_plant(monkeypatch)
    live_slot = LIVE_SLOT + 3 * DAY
    queued_at = live_slot - timedelta(minutes=16)
    row = OutageShadowSample.objects.create(
        plant=plant, target_date=TARGET, next_attempt_at=queued_at
    )
    actor = OUTAGE_SHADOW.make_actor(StubBroker())
    assert runtime.dispatch_outage_shadow(actor, now=queued_at) == 1
    before_live = live_slot - timedelta(minutes=12)
    another = OutageShadowSample.objects.create(
        plant=plant, target_date=TARGET - DAY, next_attempt_at=before_live
    )
    assert runtime.dispatch_outage_shadow(actor, now=before_live) == 0
    another.refresh_from_db()
    assert another.reserved_until is None

    evaluate = Mock(return_value={"summary": {"status": "no_paired_hours"}})
    monkeypatch.setattr(runtime, "evaluate_outage_shadow", evaluate)
    monkeypatch.setattr(timezone, "now", lambda: before_live)
    runtime.deliver_outage_shadow(row.pk)
    evaluate.assert_not_called()
    row.refresh_from_db()
    assert row.attempts == 0
    assert row.reserved_until is not None
    assert row.reserved_until > before_live
    assert row.claimed_until is None

    after_live = live_slot + timedelta(minutes=31)
    assert runtime.dispatch_outage_shadow(actor, now=after_live) == 2
    monkeypatch.setattr(timezone, "now", lambda: after_live)
    runtime.deliver_outage_shadow(row.pk)
    row.refresh_from_db()
    assert row.evaluated_at == after_live
    assert row.attempts == 1


def test_worker_backoff_blocks_stale_messages_and_exhaustion_is_terminal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, plant = make_plant(monkeypatch)
    row = OutageShadowSample.objects.create(plant=plant, target_date=TARGET, next_attempt_at=NOW)
    actor = OUTAGE_SHADOW.make_actor(StubBroker())
    now = NOW
    monkeypatch.setattr(timezone, "now", lambda: now)
    attempts = 0

    def fail(*args: object) -> dict[str, object]:
        nonlocal attempts
        attempts += 1
        raise RuntimeError("Test failure")

    monkeypatch.setattr(runtime, "evaluate_outage_shadow", fail)
    for attempt in range(1, runtime.MAX_ATTEMPTS + 1):
        assert runtime.dispatch_outage_shadow(actor, now=now) == 1
        runtime.deliver_outage_shadow(row.pk)
        runtime.deliver_outage_shadow(row.pk)
        assert runtime.dispatch_outage_shadow(actor, now=now) == 0
        row.refresh_from_db()
        assert row.attempts == attempts == attempt
        now += BACK_OFF
    assert row.evaluated_at == now - BACK_OFF
    assert row.result is not None
    assert row.result["summary"]["status"] == "evaluation_failed"


def test_expired_worker_cannot_publish_over_a_new_lease(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = make_plant(monkeypatch)
    row = OutageShadowSample.objects.create(plant=plant, target_date=TARGET, next_attempt_at=NOW)
    actor = OUTAGE_SHADOW.make_actor(StubBroker())
    assert runtime.dispatch_outage_shadow(actor, now=NOW) == 1
    first = runtime._claim(row.pk, NOW)
    assert first is not None
    later = NOW + LEASE
    assert runtime.dispatch_outage_shadow(actor, now=later) == 1
    second = runtime._claim(row.pk, later)
    assert second is not None
    runtime._finish(first, later, {"worker": "old"})
    row.refresh_from_db()
    assert row.evaluated_at is None
    assert row.claimed_until == second.lease_until
    runtime._finish(second, later, {"worker": "replacement"})
    row.refresh_from_db()
    assert row.result == {"worker": "replacement"}

    pending = OutageShadowSample.objects.create(
        plant=plant, target_date=TARGET + DAY, next_attempt_at=later
    )
    assert runtime.dispatch_outage_shadow(actor, now=later) == 1
    purged = runtime._claim(pending.pk, later)
    assert purged is not None
    trash_region(Member(system.member), system.tenant.pk, system.region.pk)
    runtime._finish(purged, later, {"worker": "trash"})
    pending.refresh_from_db()
    assert pending.evaluated_at is None


def test_two_dispatchers_publish_the_same_due_day_once(monkeypatch: pytest.MonkeyPatch) -> None:
    _, plant = make_plant(monkeypatch)
    OutageShadowSample.objects.create(plant=plant, target_date=TARGET, next_attempt_at=NOW)
    broker = StubBroker()
    actor = OUTAGE_SHADOW.make_actor(broker)
    ready = Barrier(2)

    def reserve_together(execute: Callable[..., object], sql: str, *args: object) -> object:
        if sql.startswith('UPDATE "method_forecasts_outageshadowsample"'):
            ready.wait(timeout=5)
        return execute(sql, *args)

    def dispatch() -> int:
        try:
            with connection.execute_wrapper(reserve_together):
                return runtime.dispatch_outage_shadow(actor, now=NOW)
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=2) as executors:
        jobs = [executors.submit(dispatch) for _ in range(2)]
        assert sorted(job.result(timeout=10) for job in jobs) == [0, 1]
    assert broker.queues["outages"].qsize() == 1


def test_abandoned_last_attempt_is_recorded_after_lease_expiry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, plant = make_plant(monkeypatch)
    row = OutageShadowSample.objects.create(
        plant=plant,
        target_date=TARGET,
        next_attempt_at=NOW,
        claimed_until=NOW,
        attempts=runtime.MAX_ATTEMPTS,
    )
    actor = OUTAGE_SHADOW.make_actor(StubBroker())
    monkeypatch.setattr(timezone, "now", lambda: NOW)
    assert runtime.dispatch_outage_shadow(actor, now=NOW) == 1
    runtime.deliver_outage_shadow(row.pk)
    row.refresh_from_db()
    assert row.result is not None
    assert row.result["summary"]["status"] == "evaluation_failed"
    assert row.evaluated_at == NOW
    assert row.attempts == runtime.MAX_ATTEMPTS


def test_shared_queue_backpressure_keeps_reservation_pending(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, plant = make_plant(monkeypatch)
    row = OutageShadowSample.objects.create(plant=plant, target_date=TARGET, next_attempt_at=NOW)
    actor = OUTAGE_SHADOW.make_actor(StubBroker())
    monkeypatch.setattr(failures, "QUEUE_DEPTH_LIMIT", 1)
    actor.send(row.pk)
    assert runtime.dispatch_outage_shadow(actor, now=NOW) == 0
    row.refresh_from_db()
    assert row.reserved_until is None
    assert row.claimed_until is None


def test_plant_trashed_after_claim_is_never_evaluated(monkeypatch: pytest.MonkeyPatch) -> None:
    system, plant = make_plant(monkeypatch)
    row = OutageShadowSample.objects.create(plant=plant, target_date=TARGET, next_attempt_at=NOW)
    actor = OUTAGE_SHADOW.make_actor(StubBroker())
    assert runtime.dispatch_outage_shadow(actor, now=NOW) == 1

    @contextmanager
    def snapshot_after_trash() -> Iterator[None]:
        trash_region(Member(system.member), system.tenant.pk, system.region.pk)
        with read_snapshot():
            yield

    monkeypatch.setattr(runtime, "read_snapshot", snapshot_after_trash)
    monkeypatch.setattr(timezone, "now", lambda: NOW)
    evaluation = Mock()
    monkeypatch.setattr(runtime, "evaluate_outage_shadow", evaluation)
    runtime.deliver_outage_shadow(row.pk)
    evaluation.assert_not_called()
    row.refresh_from_db()
    assert row.result is None
    assert row.evaluated_at is None


@pytest.mark.parametrize("failed", [("detection",), ("shadow",), ("detection", "shadow")])
def test_outage_phase_isolates_its_independent_dispatchers(
    failed: tuple[str, ...], monkeypatch: pytest.MonkeyPatch
) -> None:
    actors = register_actors(StubBroker())
    detector = Mock(return_value=2, side_effect=ValueError if "detection" in failed else None)
    shadow = Mock(return_value=3, side_effect=RuntimeError if "shadow" in failed else None)
    monkeypatch.setattr(dispatcher, "dispatch_outage_detection", detector)
    monkeypatch.setattr(dispatcher, "dispatch_outage_shadow", shadow)
    operation = dict(dispatcher.phases(actors, NOW))["outage_detection"]

    result = operation()

    detector.assert_called_once_with(actors["detect_outages"], now=NOW)
    shadow.assert_called_once_with(actors["evaluate_outage_shadow"], now=NOW)
    assert result.published == (0 if "detection" in failed else 2) + (
        0 if "shadow" in failed else 3
    )
    assert result.error == ("ValueError" if "detection" in failed else "RuntimeError")
