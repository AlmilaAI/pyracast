from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, date, datetime, timedelta
from itertools import chain, repeat
from pathlib import Path
from threading import Barrier, Event
from types import SimpleNamespace
from typing import TYPE_CHECKING
from unittest.mock import MagicMock
from uuid import uuid4
from zoneinfo import ZoneInfo

import pytest
from django.conf import LazySettings
from django.core.management import CommandError, call_command
from django.db import IntegrityError, connection, connections, transaction
from django.utils import timezone
from dramatiq import Actor, Message, Worker
from dramatiq.brokers.rabbitmq import RabbitmqBroker
from dramatiq.brokers.stub import StubBroker

from pyracast.accounts.authorization import Member
from pyracast.background.deadlines import ACTORS
from pyracast.db import read_snapshot, violated_constraint
from pyracast.forecasts.models import CollectionJob, DispatcherStatus
from pyracast.metering.market_priority import (
    DIRECTORY,
    DISCOVERY,
    METER,
    due_directory_refreshes,
    leading,
)
from pyracast.metering.models import (
    EpiasCollectionJob,
    EpiasJobStatus,
    MeterRequirement,
    ScheduleDiscoveryJob,
)
from pyracast.method_forecasts import retrospective_runtime
from pyracast.method_forecasts.background_admission import Resource
from pyracast.method_forecasts.background_candidates import ranked_background_candidates
from pyracast.method_forecasts.models import RetrospectiveUnit
from pyracast.method_forecasts.retrospective import due_units, start_retrospective
from pyracast.method_forecasts.retrospective_throttle import live_priority, live_work_open
from pyracast.method_forecasts.scheduler import dispatch_method_issues
from pyracast.orchestration import dispatcher
from pyracast.orchestration.delivery_health import delivery_health
from pyracast.orchestration.kinds import (
    KINDS,
    METER_ACQUISITION,
    METERING,
    MORNING_WEATHER,
    QUEUES,
    RETROSPECTIVE_UNIT,
    WORKER_QUEUES,
    register_actors,
)
from pyracast.plants.approval import decide_review
from pyracast.plants.models import CalibrationRun, MethodIssue, MountingType
from pyracast.trash import trash_region
from pyracast.update_clock import morning_of, update_windows
from tests.support.concurrency import committed_elsewhere, paused_in
from tests.support.domain import System
from tests.support.job_states import (
    complete_meter_requirement,
    complete_meter_requirements,
    succeed_schedule_discovery_job,
)
from tests.support.market_prices import leave_out_prices
from tests.support.meter_acquisition import install_store
from tests.support.metering import connect
from tests.support.method_issues import (
    capacity_of,
    enroll,
    fake_version,
    pending_slot,
    recorded_access,
)
from tests.support.plant_operations import set_plant_mounting
from tests.support.rabbitmq import install_fake_rabbitmq
from tests.support.retrospective import (
    DAY,
    NOW,
    SLOT,
    TIMES,
    held_issue,
    held_run,
    retrospective_plant,
)
from tests.support.trash_operations import sibling_plant
from tests.support.workspace_isolation import sample_meter_horizon

if TYPE_CHECKING:
    from pytest_django.fixtures import DjangoAssertNumQueries

    from pyracast.method_forecasts.models import RetrospectiveRequest
    from pyracast.plants.models import Plant, PlantMethodFacts

pytestmark = pytest.mark.django_db(transaction=True)
STEP = timedelta(seconds=30)
ISTANBUL = ZoneInfo("Europe/Istanbul")


def publish_background(actor: Actor[[int], None]) -> int:
    actors = (
        {kind.actor: actor.broker.get_actor(kind.actor) for kind in KINDS}
        if isinstance(actor, Actor)
        else register_actors(StubBroker())
    )
    actors[RETROSPECTIVE_UNIT.actor] = actor
    outcome = dict(dispatcher.phases(actors, NOW))["background"]()
    assert not outcome.error
    assert outcome.published is not None
    return outcome.published


@pytest.fixture
def site(monkeypatch: pytest.MonkeyPatch) -> tuple[System, Plant, PlantMethodFacts]:
    leave_out_prices(monkeypatch)
    install_store(monkeypatch)
    system, plant, facts = retrospective_plant(monkeypatch)
    CollectionJob.objects.filter(binding=system.binding).update(status="succeeded")
    return system, plant, facts


def request_days(
    system: System,
    facts: PlantMethodFacts,
    *,
    first: date = DAY,
    times: tuple[str, ...] = TIMES,
    now: datetime = NOW,
) -> RetrospectiveRequest:
    return start_retrospective(
        system.admin,
        facts.plant.region_id,
        first,
        DAY,
        times,
        expected_facts=facts.pk,
        expected_capacity=capacity_of(facts.plant).pk,
        now=now,
    )


def local_clock(value: str, zone: ZoneInfo = ISTANBUL) -> datetime:
    return datetime.fromisoformat(value).replace(tzinfo=zone).astimezone(UTC)


def queued(broker: StubBroker, name: str) -> list[int]:
    return [int(Message.decode(payload).args[0]) for payload in broker.queues[name].queue]


def unit_scope(
    system: System, unit: RetrospectiveUnit, plant: Plant
) -> retrospective_runtime.UnitScope:
    return retrospective_runtime.UnitScope(
        unit.pk, unit.request_id, plant.pk, plant.region_id, system.tenant.pk
    )


def test_the_past_day_actor_shares_the_leased_worker_deadline() -> None:
    from pyracast.background.deadlines import ACTORS, DISPATCH_RESERVATION, LEASE, ActorBound
    from pyracast.orchestration.kinds import RETROSPECTIVE_UNIT

    actor = register_actors(StubBroker())[RETROSPECTIVE_UNIT.actor]
    assert (actor.actor_name, actor.queue_name) == ("compute_retrospective_unit", "retrospective")
    assert actor.options["max_retries"] == 0
    assert actor.options["time_limit"] == 210_000
    assert QUEUES.index("method") < QUEUES.index("retrospective")
    assert ACTORS[actor.actor_name] == ActorBound(LEASE, timedelta(seconds=210))
    assert (
        max(ACTORS[kind.actor].longest_run for kind in KINDS if kind.queue in WORKER_QUEUES)
        <= DISPATCH_RESERVATION
    )


def test_dispatch_reserves_the_latest_slot_and_resends_it_when_the_reservation_expires(
    monkeypatch: pytest.MonkeyPatch, site: tuple[System, Plant, PlantMethodFacts]
) -> None:
    from pyracast.background.deadlines import DISPATCH_RESERVATION

    system, _, facts = site
    request = request_days(system, facts, first=DAY - timedelta(days=1), times=TIMES)
    unit = request.units.get(slot_at=SLOT)
    actor = MagicMock()

    def committed_reservation(unit_id: int) -> None:
        reservation = committed_elsewhere(lambda: request.units.get(pk=unit_id).dispatched_at)
        assert reservation == timezone.now()

    actor.send.side_effect = committed_reservation
    assert publish_background(actor) == 1
    actor.send.assert_called_once_with(unit.pk)
    unit.refresh_from_db()
    assert unit.dispatched_at == NOW

    monkeypatch.setattr(timezone, "now", lambda: NOW + STEP)
    assert publish_background(actor) == 0
    actor.send.assert_called_once_with(unit.pk)

    monkeypatch.setattr(timezone, "now", lambda: NOW + DISPATCH_RESERVATION)
    assert publish_background(actor) == 1
    assert [call.args for call in actor.send.call_args_list] == [(unit.pk,), (unit.pk,)]


@pytest.mark.parametrize(
    ("status", "block"),
    [
        ("pending", True),
        ("held", True),
        ("expired", True),
        ("retry_due", True),
        ("retry_later", False),
        ("trashed", False),
    ],
)
def test_the_phase_yields_to_due_or_running_live_forecasts(
    site: tuple[System, Plant, PlantMethodFacts], status: str, block: bool
) -> None:
    system, plant, facts = site
    unit = request_days(system, facts).units.get()
    job_plant = sibling_plant(system) if status == "trashed" else plant
    job = pending_slot(job_plant, NOW)
    if status in {"held", "expired"}:
        job.status = "running"
        job.lease_token = uuid4()
        job.lease_expires_at = NOW + STEP if status == "held" else NOW
        job.save(update_fields=("status", "lease_token", "lease_expires_at"))
    elif status in {"retry_due", "retry_later"}:
        job.status = "retry"
        job.available_at = NOW + timedelta(days=1) if status == "retry_later" else NOW
        job.save(update_fields=("status", "available_at"))
    elif status == "trashed":
        trash_region(Member(system.member), system.tenant.pk, job_plant.region_id)
    actor = MagicMock()

    assert publish_background(actor) == int(not block)
    assert [call.args for call in actor.send.call_args_list] == ([] if block else [(unit.pk,)])


def test_a_due_method_slot_keeps_priority_while_its_collection_is_waiting(
    site: tuple[System, Plant, PlantMethodFacts],
) -> None:
    system, plant, facts = site
    request_days(system, facts)
    job = pending_slot(plant, NOW)
    binding_id = plant.region.approved_binding_id
    assert binding_id is not None
    CollectionJob.objects.create(
        binding_id=binding_id,
        endpoint="forecasts",
        scheduled_for=job.slot_at,
        available_at=NOW + STEP,
        target_date=job.slot_at.date(),
        status="pending",
    )
    actor = MagicMock()

    assert publish_background(actor) == 0
    actor.send.assert_not_called()


@pytest.mark.parametrize(("endpoint", "block"), [("forecasts", True), ("estimated_actuals", False)])
def test_only_live_forecast_collection_blocks_past_day_work(
    site: tuple[System, Plant, PlantMethodFacts], endpoint: str, block: bool
) -> None:
    system, _, facts = site
    unit = request_days(system, facts).units.get()
    CollectionJob.objects.create(
        binding=system.binding,
        endpoint=endpoint,
        scheduled_for=NOW,
        available_at=NOW,
        target_date=NOW.date(),
    )
    actor = MagicMock()

    assert publish_background(actor) == int(not block)
    assert [call.args for call in actor.send.call_args_list] == ([] if block else [(unit.pk,)])


@pytest.mark.parametrize(
    ("state", "blocks"),
    [("due", True), ("expiring", True), ("future", False), ("expired", False)],
)
def test_the_phase_yields_to_metering_that_can_be_published_now(
    site: tuple[System, Plant, PlantMethodFacts], state: str, blocks: bool
) -> None:
    system, plant, facts = site
    unit = request_days(system, facts).units.get()
    with pytest.MonkeyPatch.context() as patch:
        sample_meter_horizon(patch)
        meter = connect(plant, system.admin)
    jobs = MeterRequirement.objects.filter(epiascollectionjob__connection=meter)
    job = jobs.order_by("pk").first()
    assert job is not None
    complete_meter_requirements(
        jobs.exclude(pk=job.pk),
        now=NOW,
        extra_live_due=lambda *_: False,
        competing=(),
        expect_next=None,
    )
    jobs.filter(pk=job.pk).update(
        available_at=NOW + timedelta(days=1) if state == "future" else NOW,
        background=False,
        retry_until={"expired": NOW, "expiring": NOW + STEP}.get(state),
    )
    actor = MagicMock()

    assert publish_background(actor) == int(not blocks)
    assert [call.args for call in actor.send.call_args_list] == ([] if blocks else [(unit.pk,)])
    job.refresh_from_db()
    assert job.status == "pending"


def test_suspension_keeps_public_meter_work_ahead_of_past_days_until_it_finishes(
    site: tuple[System, Plant, PlantMethodFacts],
) -> None:
    system, _, facts = site
    unit = request_days(system, facts).units.get()
    other = sibling_plant(system)
    with pytest.MonkeyPatch.context() as patch:
        sample_meter_horizon(patch)
        meter = connect(other, system.admin)
    jobs = MeterRequirement.objects.filter(epiascollectionjob__connection=meter)
    job = jobs.earliest("pk")
    complete_meter_requirements(
        jobs.exclude(pk=job.pk),
        now=NOW,
        extra_live_due=lambda *_: False,
        competing=(),
        expect_next=None,
    )
    jobs.filter(pk=job.pk).update(available_at=NOW, retry_until=None, background=False)
    for done in jobs.exclude(pk=job.pk).select_related("period"):
        assert done.receipt_id is not None
        assert done.period.coverage_state == "complete"
    winner = leading(NOW)
    assert winner is not None
    assert (winner.kind, winner.work_id) == (METER, job.pk)
    assert live_work_open(NOW)
    assert decide_review(system.admin, other.region_id, "suspend", reason="Verify the meter")

    assert live_work_open(NOW)
    dispatcher.dispatch_epias(register_actors(StubBroker()), now=NOW)
    job.refresh_from_db()
    assert (job.status, job.lease_token, job.lease_expires_at) == ("pending", None, None)
    job = complete_meter_requirement(
        job,
        now=NOW,
        extra_live_due=lambda *_: False,
        competing=(),
        expect_next=None,
    )
    assert job.receipt_id is not None
    assert job.period.coverage_state == "complete"
    assert leading(NOW) is None
    assert not live_work_open(NOW)
    actor = MagicMock()
    assert publish_background(actor) == 1
    actor.send.assert_called_once_with(unit.pk)


def make_live_retry(system: System, plant: Plant, kind: str, due: datetime) -> None:
    if kind == "forecasts":
        type(system.account).objects.filter(pk=system.account.pk).update(request_blocked_until=due)
        CollectionJob.objects.create(
            binding=system.binding,
            endpoint="forecasts",
            scheduled_for=due - timedelta(hours=1),
            available_at=due,
            target_date=due.date(),
            status="retry",
            last_error="provider_throttled",
        )
    elif kind == "method":
        slot = pending_slot(plant, NOW)
        type(slot).objects.filter(pk=slot.pk).update(status="retry", available_at=due)
    else:
        with pytest.MonkeyPatch.context() as patch:
            sample_meter_horizon(patch)
            meter = connect(plant, system.admin)
        jobs = MeterRequirement.objects.filter(epiascollectionjob__connection=meter).order_by("pk")
        job = jobs.first()
        assert job is not None
        complete_meter_requirements(
            jobs.exclude(pk=job.pk),
            now=NOW,
            extra_live_due=lambda *_: False,
            competing=(),
            expect_next=None,
        )
        jobs.filter(pk=job.pk).update(
            attempts=1,
            available_at=due,
            background=False,
            retry_until=None,
            last_error="network",
        )


live_retry_delays = pytest.mark.parametrize(
    ("delay", "blocks"),
    [
        pytest.param(timedelta(seconds=60), True, id="within"),
        pytest.param(
            ACTORS["compute_retrospective_unit"].longest_run + timedelta(seconds=1),
            False,
            id="beyond",
        ),
    ],
)


@pytest.mark.parametrize("kind", ["forecasts", "method", "epias"])
@live_retry_delays
def test_dispatch_respects_the_live_retry_lookahead(
    site: tuple[System, Plant, PlantMethodFacts], kind: str, delay: timedelta, blocks: bool
) -> None:
    system, plant, facts = site
    unit = request_days(system, facts).units.get()
    make_live_retry(system, plant, kind, NOW + delay)
    actor = MagicMock()

    assert publish_background(actor) == int(not blocks)
    assert [call.args for call in actor.send.call_args_list] == ([] if blocks else [(unit.pk,)])
    unit.refresh_from_db()
    assert unit.dispatched_at == (None if blocks else NOW)


@pytest.mark.parametrize("kind", ["forecasts", "method", "epias"])
@live_retry_delays
def test_claim_respects_the_live_retry_lookahead(
    site: tuple[System, Plant, PlantMethodFacts], kind: str, delay: timedelta, blocks: bool
) -> None:
    system, plant, facts = site
    unit = request_days(system, facts).units.get()
    assert publish_background(MagicMock()) == 1
    make_live_retry(system, plant, kind, NOW + delay)

    lease = retrospective_runtime._claim(unit_scope(system, unit, plant))

    unit.refresh_from_db()
    assert unit.dispatched_at is None
    if blocks:
        assert lease is None
        assert (unit.status, unit.attempts, unit.lease_token, unit.lease_expires_at) == (
            "pending",
            0,
            None,
            None,
        )
    else:
        assert lease is not None
        assert (unit.status, unit.attempts, unit.lease_token) == ("running", 1, lease.token)


@pytest.mark.parametrize(
    ("status", "block"), [("pending", True), ("running", True), ("ready", False)]
)
def test_the_phase_yields_to_calibration_that_can_use_the_worker(
    site: tuple[System, Plant, PlantMethodFacts], status: str, block: bool
) -> None:
    system, plant, facts = site
    unit = request_days(system, facts).units.get()
    configuration = plant.current_configuration
    assert configuration is not None
    CalibrationRun.objects.create(
        plant=plant,
        configuration=configuration,
        binding=system.binding,
        requested_by=system.member,
        window_start=DAY,
        window_end=DAY,
        cutoff_at=NOW,
        status=status,
        completed_at=NOW if status == "ready" else None,
        lease_token=uuid4() if status == "running" else None,
        lease_expires_at=NOW + STEP if status == "running" else None,
    )
    actor = MagicMock()

    assert publish_background(actor) == int(not block)
    assert [call.args for call in actor.send.call_args_list] == ([] if block else [(unit.pk,)])


@pytest.mark.parametrize("held", [True, False])
def test_only_a_held_past_day_lease_prevents_another_unit_from_being_sent(
    site: tuple[System, Plant, PlantMethodFacts], held: bool
) -> None:
    system, _, facts = site
    request = request_days(system, facts, first=DAY - timedelta(days=1))
    earlier, later = request.units.order_by("slot_at")
    request.units.filter(pk=earlier.pk).update(
        status="running", lease_token=uuid4(), lease_expires_at=NOW + STEP if held else NOW
    )
    actor = MagicMock()

    assert publish_background(actor) == int(not held)
    assert [call.args for call in actor.send.call_args_list] == ([] if held else [(later.pk,)])


@pytest.mark.parametrize(
    ("clock", "publishes"),
    [
        ("08:29:59", True),
        ("08:30:00", False),
        ("09:10:00", False),
        ("09:10:01", True),
        ("09:25:00", True),
    ],
)
def test_the_phase_skips_the_inclusive_morning_window(
    monkeypatch: pytest.MonkeyPatch,
    site: tuple[System, Plant, PlantMethodFacts],
    clock: str,
    publishes: bool,
) -> None:
    system, _, facts = site
    unit = request_days(system, facts).units.get()
    monkeypatch.setattr(timezone, "now", lambda: local_clock(f"2026-12-02T{clock}"))
    actor = MagicMock()

    assert publish_background(actor) == int(publishes)
    assert [call.args for call in actor.send.call_args_list] == ([(unit.pk,)] if publishes else [])


@pytest.mark.parametrize(
    ("first", "later", "publishes"),
    [
        pytest.param("08:29:59", "08:30:00", False, id="entering-window"),
        pytest.param("08:29:58", "08:29:59", True, id="still-quiet"),
    ],
)
def test_dispatch_uses_the_clock_after_selecting_the_head(
    monkeypatch: pytest.MonkeyPatch,
    site: tuple[System, Plant, PlantMethodFacts],
    first: str,
    later: str,
    publishes: bool,
) -> None:
    system, _, facts = site
    unit = request_days(system, facts).units.get()
    selected_at = local_clock(f"2026-12-02T{first}")
    decided_at = local_clock(f"2026-12-02T{later}")
    monkeypatch.setattr(
        timezone, "now", MagicMock(side_effect=chain((selected_at,), repeat(decided_at)))
    )
    actor = MagicMock()

    assert publish_background(actor) == int(publishes)
    assert [call.args for call in actor.send.call_args_list] == ([(unit.pk,)] if publishes else [])
    unit.refresh_from_db()
    assert unit.dispatched_at == (decided_at if publishes else None)


def test_a_past_day_claim_yields_when_the_morning_starts_during_its_identity_check(
    site: tuple[System, Plant, PlantMethodFacts], monkeypatch: pytest.MonkeyPatch
) -> None:
    system, plant, facts = site
    unit = request_days(system, facts).units.get()
    assert publish_background(MagicMock()) == 1
    check_at = local_clock("2026-12-02T08:29:59")
    monkeypatch.setattr(timezone, "now", lambda: check_at)
    check_key = retrospective_runtime._key_held

    def slow_key_check(unit: RetrospectiveUnit) -> bool:
        nonlocal check_at
        result = check_key(unit)
        check_at += timedelta(seconds=1)
        return result

    monkeypatch.setattr(retrospective_runtime, "_key_held", slow_key_check)
    assert retrospective_runtime._claim(unit_scope(system, unit, plant)) is None
    unit.refresh_from_db()
    assert (unit.status, unit.attempts, unit.dispatched_at, unit.lease_token) == (
        "pending",
        0,
        None,
        None,
    )


def newer_request_facts(system: System, monkeypatch: pytest.MonkeyPatch) -> PlantMethodFacts:
    other = sibling_plant(system)
    binding_id = other.region.approved_binding_id
    configuration_id = other.current_configuration_id
    assert binding_id is not None
    assert configuration_id is not None
    CollectionJob.objects.create(
        binding_id=binding_id,
        target_date=NOW.date(),
        scheduled_for=NOW - timedelta(days=1),
        available_at=NOW - timedelta(days=1),
        status="succeeded",
    )
    set_plant_mounting(other, MountingType.TRACKING)
    other.refresh_from_db()
    return enroll(system, other, monkeypatch, at=NOW, with_feed=False)


@pytest.mark.parametrize(
    "first_state", ["pending", "trashed", "unapproved", "future", "expired", "all_future"]
)
def test_the_oldest_request_with_eligible_work_goes_first(
    monkeypatch: pytest.MonkeyPatch,
    site: tuple[System, Plant, PlantMethodFacts],
    first_state: str,
) -> None:
    system, _, facts = site
    newer = request_days(
        system, newer_request_facts(system, monkeypatch), now=NOW + STEP
    ).units.get()
    older = request_days(system, facts).units.get()
    if first_state == "trashed":
        trash_region(Member(system.member), system.tenant.pk, system.region.pk)
    if first_state == "unapproved":
        type(system.region).objects.filter(pk=system.region.pk).update(
            status="pending", approved_binding=None
        )
    if first_state in {"future", "all_future"}:
        RetrospectiveUnit.objects.filter(pk=older.pk).update(
            status="retry", available_at=NOW + 3 * STEP
        )
    if first_state == "all_future":
        RetrospectiveUnit.objects.filter(pk=newer.pk).update(available_at=NOW + 3 * STEP)
    if first_state == "expired":
        RetrospectiveUnit.objects.filter(pk=older.pk).update(
            status="running", available_at=NOW + 3 * STEP, lease_token=uuid4(), lease_expires_at=NOW
        )
    monkeypatch.setattr(timezone, "now", lambda: NOW + 2 * STEP)
    actor = MagicMock()

    if first_state == "all_future":
        assert publish_background(actor) == 0
        actor.send.assert_not_called()
    else:
        assert publish_background(actor) == 1
        actor.send.assert_called_once_with(
            newer.pk if first_state in {"trashed", "unapproved", "future"} else older.pk
        )


@pytest.mark.parametrize(
    "state",
    ["pending", "leased", "expired", "retry_due", "retry_later", "unapproved", "closed", "trashed"],
)
def test_the_console_and_dispatcher_agree_on_the_first_due_unit(
    monkeypatch: pytest.MonkeyPatch,
    site: tuple[System, Plant, PlantMethodFacts],
    state: str,
) -> None:
    system, _, facts = site
    older = request_days(system, facts).units.get()
    newer = request_days(
        system, newer_request_facts(system, monkeypatch), now=NOW + STEP
    ).units.get()
    sample = NOW + 2 * STEP
    expected = older.pk
    if state in {"leased", "expired"}:
        older.lease_token = uuid4()
        older.lease_expires_at = sample + STEP if state == "leased" else sample
        older.status = "running"
        older.save(update_fields=("lease_token", "lease_expires_at", "status"))
    if state in {"retry_due", "retry_later"}:
        older.available_at = sample + STEP if state == "retry_later" else sample
        older.status = "retry"
        older.save(update_fields=("available_at", "status"))
    if state == "unapproved":
        type(system.region).objects.filter(pk=system.region.pk).update(
            status="pending", approved_binding=None
        )
    if state == "closed":
        request = older.request
        request.status = "finished"
        request.finished_at = sample
        request.save(update_fields=("status", "finished_at"))
    if state == "trashed":
        trash_region(Member(system.member), system.tenant.pk, system.region.pk)
    if state in {"leased", "retry_later", "unapproved", "closed", "trashed"}:
        expected = newer.pk
    candidate = next(ranked_background_candidates(sample, Resource.COMPUTATION))
    assert candidate.job_id == expected
    with read_snapshot():
        head = due_units(sample).first()
    assert head is not None
    assert head.pk == expected


def test_protected_windows_clip_at_inclusive_bounds() -> None:
    sample = datetime(2026, 12, 2, 5, 0, tzinfo=UTC)
    assert update_windows(sample, timedelta(minutes=60)) == (
        (datetime(2026, 12, 2, 5, 30, tzinfo=UTC), datetime(2026, 12, 2, 6, 0, tzinfo=UTC)),
    )
    inside = datetime(2026, 12, 2, 5, 45, tzinfo=UTC)
    assert update_windows(inside, timedelta(days=1)) == (
        (inside, datetime(2026, 12, 2, 6, 10, tzinfo=UTC)),
        (datetime(2026, 12, 3, 5, 30, tzinfo=UTC), datetime(2026, 12, 3, 5, 45, tzinfo=UTC)),
    )
    end = datetime(2026, 12, 2, 6, 10, tzinfo=UTC)
    assert update_windows(end, STEP) == ((end, end),)


def test_overlapping_dispatchers_publish_and_reserve_only_one_unit(
    site: tuple[System, Plant, PlantMethodFacts],
) -> None:
    system, _, facts = site
    request = request_days(system, facts, first=DAY - timedelta(days=1))
    broker = StubBroker()
    actor = register_actors(broker)["compute_retrospective_unit"]
    together = Barrier(2, timeout=10)

    def dispatch() -> int:
        try:
            connection.ensure_connection()
            together.wait()
            return publish_background(actor)
        finally:
            connections.close_all()

    with ThreadPoolExecutor(2) as pool:
        first, second = pool.submit(dispatch), pool.submit(dispatch)
        assert sorted((first.result(timeout=20), second.result(timeout=20))) == [0, 1]

    unit = request.units.get(slot_at=SLOT)
    assert queued(broker, actor.queue_name) == [unit.pk]
    assert list(request.units.exclude(dispatched_at=None).values_list("pk", "dispatched_at")) == [
        (unit.pk, NOW)
    ]


def test_stale_delivery_yields_to_a_reserved_unit_from_an_older_request(
    monkeypatch: pytest.MonkeyPatch, site: tuple[System, Plant, PlantMethodFacts]
) -> None:
    from pyracast.background.deadlines import DISPATCH_RESERVATION

    system, _, facts = site
    newer_facts = newer_request_facts(system, monkeypatch)
    older = request_days(system, facts).units.get()
    newer = request_days(system, newer_facts, now=NOW + STEP).units.get()
    redispatch_at = NOW + DISPATCH_RESERVATION + STEP
    RetrospectiveUnit.objects.filter(pk=older.pk).update(status="retry", available_at=redispatch_at)
    actor = MagicMock()
    monkeypatch.setattr(timezone, "now", lambda: NOW + STEP)
    assert publish_background(actor) == 1
    actor.send.assert_called_once_with(newer.pk)

    redispatch_at += STEP
    monkeypatch.setattr(timezone, "now", lambda: redispatch_at)
    assert publish_background(actor) == 1
    assert [call.args for call in actor.send.call_args_list] == [(newer.pk,), (older.pk,)]

    assert retrospective_runtime._claim(unit_scope(system, newer, newer_facts.plant)) is None
    newer.refresh_from_db()
    older.refresh_from_db()
    assert (newer.status, newer.attempts, newer.lease_token, newer.lease_expires_at) == (
        "pending",
        0,
        None,
        None,
    )
    assert newer.dispatched_at is None
    assert older.dispatched_at == redispatch_at


def test_two_concurrent_claims_with_expired_reservations_take_only_one_lease(
    site: tuple[System, Plant, PlantMethodFacts],
) -> None:
    from pyracast.background.deadlines import DISPATCH_RESERVATION

    system, plant, facts = site
    request = request_days(system, facts, first=DAY - timedelta(days=1))
    request.units.update(dispatched_at=NOW - DISPATCH_RESERVATION)
    scopes = [unit_scope(system, unit, plant) for unit in request.units.all()]
    together = Barrier(2, timeout=10)

    def claim(scope: retrospective_runtime.UnitScope) -> retrospective_runtime.UnitLease | None:
        try:
            connection.ensure_connection()
            together.wait()
            return retrospective_runtime._claim(scope)
        finally:
            connections.close_all()

    with ThreadPoolExecutor(2) as pool:
        leases = [lease for lease in pool.map(claim, scopes) if lease is not None]

    assert len(leases) == 1
    winner = request.units.get(status="running")
    assert (winner.pk, winner.attempts, winner.lease_token) == (
        leases[0].unit.pk,
        1,
        leases[0].token,
    )
    loser = request.units.get(status="pending")
    assert (loser.attempts, loser.lease_token, loser.lease_expires_at) == (0, None, None)
    assert not request.units.exclude(dispatched_at=None).exists()


def test_claim_does_not_lock_the_tenant_during_the_live_priority_read(
    monkeypatch: pytest.MonkeyPatch, site: tuple[System, Plant, PlantMethodFacts]
) -> None:
    system, plant, facts = site
    unit = request_days(system, facts).units.get()

    def lock_tenant() -> int:
        with transaction.atomic():
            return (
                type(system.tenant)
                .objects.select_for_update(nowait=True)
                .get(pk=system.tenant.pk)
                .pk
            )

    lease, locked_tenant = paused_in(
        monkeypatch,
        retrospective_runtime,
        "live_priority",
        holder=lambda: retrospective_runtime._claim(unit_scope(system, unit, plant)),
        other=lock_tenant,
    )

    assert locked_tenant == system.tenant.pk
    assert lease is not None


def test_dispatch_returns_without_reserving_while_a_claim_holds_the_publish_lock(
    monkeypatch: pytest.MonkeyPatch, site: tuple[System, Plant, PlantMethodFacts]
) -> None:
    from pyracast.background.deadlines import DISPATCH_RESERVATION

    system, plant, facts = site
    request = request_days(system, facts, first=DAY - timedelta(days=1))
    earlier, head = request.units.order_by("slot_at")
    first_actor = MagicMock()
    assert publish_background(first_actor) == 1
    first_actor.send.assert_called_once_with(head.pk)
    monkeypatch.setattr(timezone, "now", lambda: NOW + DISPATCH_RESERVATION + STEP)
    scope = retrospective_runtime.UnitScope(
        head.pk, request.pk, plant.pk, system.region.pk, system.tenant.pk
    )
    actor = MagicMock()
    dispatch_finished = Event()

    def check_live_priority(now: datetime) -> bool:
        assert dispatch_finished.is_set(), "Dispatch blocked while the claim was still paused."
        return live_priority(now)

    def dispatch() -> int:
        published = publish_background(actor)
        dispatch_finished.set()
        return published

    monkeypatch.setattr(retrospective_runtime, "live_priority", check_live_priority)
    lease, published = paused_in(
        monkeypatch,
        retrospective_runtime,
        "live_priority",
        holder=lambda: retrospective_runtime._claim(scope),
        other=dispatch,
        require_blocking=False,
    )

    assert lease is not None
    assert published == 0
    actor.send.assert_not_called()
    earlier.refresh_from_db()
    assert earlier.dispatched_at is None
    assert list(request.units.filter(status="running").values_list("pk", "lease_token")) == [
        (head.pk, lease.token)
    ]


@pytest.mark.parametrize("blocker", ["live_job", "window"])
def test_the_worker_yields_at_claim_without_spending_an_attempt(
    monkeypatch: pytest.MonkeyPatch, site: tuple[System, Plant, PlantMethodFacts], blocker: str
) -> None:
    system, plant, facts = site
    request = request_days(system, facts)
    unit = request.units.get()
    if blocker == "live_job":
        pending_slot(plant, NOW)
    else:
        monkeypatch.setattr(timezone, "now", lambda: local_clock("2026-12-02T08:40:00"))
    scope = retrospective_runtime.UnitScope(
        unit.pk, request.pk, plant.pk, system.region.pk, system.tenant.pk
    )

    assert retrospective_runtime._claim(scope) is None
    unit.refresh_from_db()
    assert (unit.status, unit.attempts, unit.lease_token, unit.lease_expires_at) == (
        "pending",
        0,
        None,
        None,
    )
    assert unit.dispatched_at is None
    assert not MethodIssue.objects.filter(plant=plant).exists()


def test_a_claim_crossing_into_the_morning_window_releases_its_reservation(
    monkeypatch: pytest.MonkeyPatch, site: tuple[System, Plant, PlantMethodFacts]
) -> None:
    system, plant, facts = site
    request = request_days(system, facts)
    assert publish_background(MagicMock()) == 1
    unit = request.units.get()
    assert unit.dispatched_at == NOW
    before = local_clock("2026-12-02T08:29:59")
    after = local_clock("2026-12-02T08:30:01")
    clock = chain((before,), repeat(after))
    monkeypatch.setattr(timezone, "now", lambda: next(clock))

    lease = retrospective_runtime._claim(unit_scope(system, unit, plant))

    saved = request.units.get()
    assert (lease, saved.status, saved.attempts, saved.dispatched_at) == (None, "pending", 0, None)


@pytest.mark.parametrize("live_arrives", [True, False])
def test_claim_releases_the_reservation_whether_it_yields_or_takes_a_lease(
    site: tuple[System, Plant, PlantMethodFacts], live_arrives: bool
) -> None:
    system, plant, facts = site
    request = request_days(system, facts)
    unit = request.units.get()
    assert publish_background(MagicMock()) == 1
    if live_arrives:
        pending_slot(plant, NOW)
    scope = retrospective_runtime.UnitScope(
        unit.pk, request.pk, plant.pk, system.region.pk, system.tenant.pk
    )
    lease = retrospective_runtime._claim(scope)

    unit.refresh_from_db()
    assert unit.dispatched_at is None
    if live_arrives:
        assert lease is None
        assert (unit.status, unit.attempts, unit.lease_token) == ("pending", 0, None)
    else:
        assert lease is not None
        assert (unit.status, unit.attempts, unit.lease_token) == ("running", 1, lease.token)
        assert unit.lease_expires_at is not None
        assert unit.lease_expires_at > NOW


@pytest.mark.parametrize(
    ("outcome", "reason"), [("not_computed", "attempts_exhausted"), ("already_there", "")]
)
def test_claim_clears_the_reservation_when_it_finishes_without_a_lease(
    site: tuple[System, Plant, PlantMethodFacts], outcome: str, reason: str
) -> None:
    system, plant, facts = site
    request = request_days(system, facts)
    unit = request.units.get()
    if reason == "attempts_exhausted":
        request.units.update(
            status="running", attempts=3, lease_token=uuid4(), lease_expires_at=NOW
        )
    else:
        held_issue(facts, slot=unit.slot_at, day=unit.target_date)
    assert publish_background(MagicMock()) == 1
    assert request.units.get().dispatched_at == NOW
    scope = retrospective_runtime.UnitScope(
        unit.pk, request.pk, plant.pk, system.region.pk, system.tenant.pk
    )

    assert retrospective_runtime._claim(scope) is None

    unit.refresh_from_db()
    assert (unit.status, unit.outcome, unit.reason, unit.finished_at) == (
        "done",
        outcome,
        reason,
        NOW,
    )
    assert (unit.dispatched_at, unit.lease_token, unit.lease_expires_at) == (None, None, None)


def test_postgresql_refuses_a_reservation_on_a_completed_unit(
    site: tuple[System, Plant, PlantMethodFacts],
) -> None:
    system, _, facts = site
    unit = request_days(system, facts).units.get()
    assert publish_background(MagicMock()) == 1

    with pytest.raises(IntegrityError) as error, connection.cursor() as cursor:
        cursor.execute(
            "UPDATE method_forecasts_retrospectiveunit SET status = 'done', "
            "outcome = 'already_there', finished_at = %s WHERE id = %s",
            [NOW, unit.pk],
        )
    assert violated_constraint(error.value) == "retrospectiveunit_dispatch_chk"


def test_a_past_day_phase_failure_leaves_the_live_phase_healthy(
    monkeypatch: pytest.MonkeyPatch, site: tuple[System, Plant, PlantMethodFacts]
) -> None:
    _, plant, _ = site
    job = pending_slot(plant, NOW)
    broker = StubBroker()
    monkeypatch.setattr(dispatcher, "make_broker", lambda: broker)
    monkeypatch.setattr(dispatcher, "dispatch_background", MagicMock(side_effect=RuntimeError))

    with pytest.raises(CommandError, match=r"Failed dispatch phase\(s\): background$"):
        call_command("dispatch")

    assert queued(broker, "method") == [job.pk]
    assert list(
        DispatcherStatus.objects.exclude(last_error="").values_list("phase", "last_error")
    ) == [("background", "RuntimeError")]
    assert delivery_health(NOW).unhealthy_phases == ["background"]


def test_cycle_publishes_newly_due_epias_jobs_before_considering_retrospective_work(
    monkeypatch: pytest.MonkeyPatch, site: tuple[System, Plant, PlantMethodFacts], tmp_path: Path
) -> None:
    system, plant, facts = site
    unit = request_days(system, facts).units.get()
    meter = connect(plant, system.admin)
    EpiasCollectionJob.objects.filter(connection=meter).delete()
    assert meter.enabled
    assert not EpiasCollectionJob.objects.exists()
    now = local_clock("2026-12-02T00:00:00")
    morning = morning_of(now)
    CollectionJob.objects.create(
        binding=system.binding,
        endpoint="forecasts",
        scheduled_for=morning,
        available_at=morning,
        target_date=date(2026, 12, 2),
        status="succeeded",
    )
    CollectionJob.objects.create(
        binding=system.binding,
        endpoint="estimated_actuals",
        scheduled_for=now,
        available_at=now,
        target_date=date(2026, 12, 1),
        retry_until=local_clock("2026-12-02T09:00:00"),
        status="succeeded",
    )
    monkeypatch.setattr(timezone, "now", lambda: now)
    monkeypatch.setattr("pyracast.forecasts.runtime.datetime", SimpleNamespace(now=lambda _: now))
    broker = StubBroker()
    monkeypatch.setattr(dispatcher, "make_broker", lambda: broker)
    heartbeat = tmp_path / "dispatcher-heartbeat"

    assert not live_priority(now)
    call_command("dispatch", heartbeat_file=heartbeat)

    assert heartbeat.is_file()
    sent = [Message.decode(payload) for payload in broker.queues[METERING.queue].queue]
    production = EpiasCollectionJob.objects.filter(connection=meter)
    foreground_ids = list(production.filter(background=False).values_list("pk", flat=True))
    assert foreground_ids
    assert production.filter(background=True).exists()
    discovery = ScheduleDiscoveryJob.objects.get(connection_revision__connection=meter)
    daily = EpiasCollectionJob.objects.get(
        connection=meter, target_date=date(2026, 12, 1), retry_until__isnull=False
    )
    assert [(message.actor_name, message.args) for message in sent] == [
        (METER_ACQUISITION.actor, (daily.requirement_id,))
    ]
    assert discovery.dispatched_at is None
    assert queued(broker, "default") == []
    assert DispatcherStatus.objects.get(phase="background").published == 0
    assert queued(broker, "retrospective") == []
    unit.refresh_from_db()
    assert unit.dispatched_at is None

    complete_meter_requirements(
        MeterRequirement.objects.filter(status="pending", background=False),
        now=now,
        extra_live_due=lambda *_: False,
        competing=[(DISCOVERY, discovery.pk)],
        expect_next=(DISCOVERY, discovery.pk),
    )
    due_dirs = list(due_directory_refreshes(now).order_by("available_at", "pk"))
    succeed_schedule_discovery_job(
        discovery,
        now=now,
        extra_live_due=lambda *_: False,
        competing=[(DIRECTORY, item.pk) for item in due_dirs],
        expect_next=(DIRECTORY, due_dirs[0].pk) if due_dirs else None,
    )
    production.update(status=EpiasJobStatus.SUCCEEDED)
    actor = broker.get_actor(RETROSPECTIVE_UNIT.actor)
    assert publish_background(actor) == 1
    assert queued(broker, "retrospective") == [unit.pk]


def test_live_forecasts_still_publish_while_a_past_day_unit_is_running(
    site: tuple[System, Plant, PlantMethodFacts],
) -> None:
    system, plant, facts = site
    request = request_days(system, facts)
    request.units.update(status="running", lease_token=uuid4(), lease_expires_at=NOW + STEP)
    job = pending_slot(plant, NOW)
    broker = StubBroker()
    actor = register_actors(broker)["issue_method_forecast"]

    point_actor = broker.get_actor(MORNING_WEATHER.actor)
    assert dispatch_method_issues(point_actor, actor, now=NOW).published == 1
    assert queued(broker, "method") == [job.pk]


def test_past_day_dispatch_does_not_ask_the_broker_for_queue_counts(
    monkeypatch: pytest.MonkeyPatch, site: tuple[System, Plant, PlantMethodFacts]
) -> None:
    system, _, facts = site
    unit = request_days(system, facts).units.get()
    rabbitmq = install_fake_rabbitmq(monkeypatch)
    broker = RabbitmqBroker(url="amqp://broker.invalid/", confirm_delivery=True)
    actor = register_actors(broker)["compute_retrospective_unit"]
    counts = MagicMock(side_effect=RuntimeError("Queue counts are unavailable"))
    monkeypatch.setattr(broker, "get_queue_message_counts", counts)

    try:
        assert publish_background(actor) == 1
        messages = rabbitmq.queues[actor.queue_name]
        assert [Message.decode(payload).args for payload in messages] == [(unit.pk,)]
        counts.assert_not_called()
    finally:
        broker.close()


def test_the_shared_worker_computes_the_reserved_unit_before_the_next_is_sent(
    monkeypatch: pytest.MonkeyPatch,
    settings: LazySettings,
    site: tuple[System, Plant, PlantMethodFacts],
) -> None:
    system, _, facts = site
    request = request_days(system, facts, first=DAY - timedelta(days=1))
    recorded_access(monkeypatch, settings)
    fake_version(monkeypatch)
    midnight = SLOT.replace(hour=0, minute=0)
    for offset in (-1, 0, 1):
        held_run(midnight + timedelta(days=offset), fetched_at=NOW)
    earlier, later = request.units.order_by("slot_at")
    broker = StubBroker()
    actor = register_actors(broker)["compute_retrospective_unit"]
    assert publish_background(actor) == 1
    assert queued(broker, actor.queue_name) == [later.pk]

    worker = Worker(broker, queues=set(WORKER_QUEUES), worker_threads=1)
    worker.start()
    try:
        broker.join(actor.queue_name, timeout=10000, fail_fast=True)
        worker.join()
    finally:
        worker.stop()

    later.refresh_from_db()
    assert (later.status, later.outcome, later.dispatched_at, later.attempts) == (
        "done",
        "computed",
        None,
        1,
    )
    assert publish_background(actor) == 1
    assert queued(broker, actor.queue_name) == [earlier.pk]


def test_the_phase_without_open_requests_uses_at_most_two_queries(
    django_assert_max_num_queries: DjangoAssertNumQueries,
) -> None:
    actor = MagicMock()
    with django_assert_max_num_queries(2, info="Publishing without open requests"):
        assert publish_background(actor) == 0
    actor.send.assert_not_called()
