from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, date, datetime, timedelta
from threading import Barrier
from uuid import uuid4

import pytest
from django.conf import LazySettings
from django.db import connections
from django.utils import timezone
from dramatiq import Message
from dramatiq.brokers.stub import StubBroker

from pyracast.accounts.authorization import Member
from pyracast.background.failures import PhaseOutcome
from pyracast.connections.models import SiteBinding
from pyracast.forecasts.models import CollectionJob
from pyracast.orchestration.dispatcher import phases
from pyracast.orchestration.kinds import METHOD_ISSUE, register_actors
from pyracast.plants.capacity import Values
from pyracast.plants.models import Plant
from pyracast.plants.operations import create_plant
from pyracast.plants.parameters import PlantParameters
from pyracast.regions.models import Region
from pyracast.trash import trash_region
from tests.support.budgets import assert_scale_invariant
from tests.support.domain import NOW, System
from tests.support.method_issues import LIVE_SLOT as SLOT
from tests.support.method_issues import enroll, neutral_plant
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
    binding = SiteBinding.objects.create(
        region=region,
        provider_account=system.account,
        region_revision=1,
        site_id=f"site-{added}",
        capacity_kw=1,
        latitude=region.latitude,
        longitude=region.longitude,
        timezone=region.timezone,
        validated_at=NOW,
        validated_credential_revision=system.account.credential_revision,
    )
    Region.objects.filter(pk=region.pk).update(
        status="approved",
        approved_binding=binding,
        approved_revision=binding.region_revision,
        approved_at=NOW - timedelta(days=100),
    )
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
    CollectionJob.objects.update(status="succeeded")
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
    CollectionJob.objects.update(status="succeeded")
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
    CollectionJob.objects.update(status="succeeded")
    job = pending_slot(plant)
    enrolled_plant(system, monkeypatch)
    monkeypatch.setattr(timezone, "now", lambda: SLOT)

    def unavailable(*args: object) -> None:
        raise RuntimeError("Scheduling was interrupted")

    monkeypatch.setattr(slots, "update_start", unavailable)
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
def test_a_shadow_plant_scheduling_failure_still_schedules_later_plants(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pyracast.forecasts.timing import update_start as original_update_start
    from pyracast.method_forecasts import slots
    from pyracast.method_forecasts.models import MethodSlotJob, SlotPhase, SlotStatus

    morning_ref = datetime(2026, 12, 20, 5, 40, tzinfo=UTC)
    shadow_slot = datetime(2026, 12, 20, 10, 15, tzinfo=UTC)
    shadow_at = datetime(2026, 12, 20, 10, 20, tzinfo=UTC)

    system, _ = make_plant(monkeypatch)
    failing = enrolled_plant(system, monkeypatch)
    following = enrolled_plant(system, monkeypatch)
    CollectionJob.objects.update(status="succeeded")
    for plant in (failing, following):
        MethodSlotJob.objects.create(
            plant=plant,
            slot_at=morning_ref,
            phase=SlotPhase.WINDOW,
            available_at=morning_ref,
            status=SlotStatus.SUCCEEDED,
            finished_at=morning_ref + timedelta(minutes=5),
        )
    monkeypatch.setattr(timezone, "now", lambda: shadow_at)

    def unavailable_for_first(region: Region) -> datetime | None:
        if region.pk == failing.region_id:
            raise RuntimeError("Shadow scheduling was interrupted")
        return original_update_start(region)

    monkeypatch.setattr(slots, "update_start", unavailable_for_first)
    monkeypatch.setitem(connections["default"].settings_dict, "CONN_MAX_AGE", 0)
    connections["default"].close()
    _, dispatch = method_phase()
    first = dispatch()
    assert first.error == "method_shadow_failed:1"
    assert list(
        MethodSlotJob.objects.filter(phase=SlotPhase.SHADOW, slot_at=shadow_slot).values_list(
            "plant_id", flat=True
        )
    ) == [following.pk]
    assert dispatch().error == ""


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
def test_shadow_dispatch_limits_to_one_prioritizes_ordinary_and_yields_to_live_work(
    monkeypatch: pytest.MonkeyPatch,
    settings: LazySettings,
) -> None:
    from pyracast.hosted_weather.contracts import feed_contract_sha256
    from pyracast.hosted_weather.models import MorningOpportunity, MorningOpportunityStatus
    from pyracast.hosted_weather.points import coordinate_decimal
    from pyracast.method_forecasts import issue, scheduler
    from pyracast.method_forecasts.assemble import ZERO_HISTORY_THRESHOLDS
    from pyracast.method_forecasts.models import MethodSlotJob, SlotPhase, SlotStatus
    from pyracast.method_forecasts.morning_opportunities import deliver_morning_opportunity
    from pyracast.method_forecasts.runtime import deliver_method_issue
    from pyracast.method_forecasts.scheduler import pending_shadow_job_ids
    from pyracast.openmeteo.access import Mode
    from pyracast.orchestration.kinds import MORNING_WEATHER
    from tests.support.method_issues import fake_version, recorded_access, weather_transport
    from tests.support.morning import weather

    morning_ref = datetime(2026, 12, 20, 5, 40, tzinfo=UTC)
    shadow_slot = datetime(2026, 12, 20, 10, 15, tzinfo=UTC)
    shadow_at = datetime(2026, 12, 20, 10, 20, tzinfo=UTC)

    ordinary_sys, _ = make_plant(monkeypatch)
    ordinary_a = enrolled_plant(ordinary_sys, monkeypatch)
    ordinary_b = enrolled_plant(ordinary_sys, monkeypatch)
    internal_sys, internal_plant = neutral_plant(monkeypatch, label="internal")
    internal_sys.tenant.is_internal = True
    internal_sys.tenant.save(update_fields=("is_internal",))
    enroll(internal_sys, internal_plant, monkeypatch)
    CollectionJob.objects.update(status="succeeded")

    for plant in (ordinary_a, ordinary_b, internal_plant):
        region = plant.region
        MorningOpportunity.objects.update_or_create(
            latitude=coordinate_decimal(region.latitude),
            longitude=coordinate_decimal(region.longitude),
            mode=Mode.PAID,
            feed_contract_sha256=feed_contract_sha256(Mode.PAID),
            reference_at=morning_ref,
            check_at=morning_ref,
            defaults={
                "timezone": region.timezone,
                "status": MorningOpportunityStatus.SEALED,
                "available_at": morning_ref,
                "started_at": morning_ref,
                "snapshot_at": morning_ref,
                "sealed_at": morning_ref + timedelta(minutes=2),
                "weather_ids": [],
                "runs": [],
                "outcomes": {},
                "all_gates_settled": True,
            },
        )
        MethodSlotJob.objects.create(
            plant=plant,
            slot_at=morning_ref,
            phase=SlotPhase.WINDOW,
            available_at=morning_ref,
            status=SlotStatus.SUCCEEDED,
            finished_at=morning_ref + timedelta(minutes=5),
        )

    monkeypatch.setattr(timezone, "now", lambda: shadow_at)
    broker, dispatch = method_phase()
    outcome = dispatch()
    assert not outcome.error

    shadow_jobs = {
        job.plant_id: job
        for job in MethodSlotJob.objects.filter(phase=SlotPhase.SHADOW, slot_at=shadow_slot)
    }
    assert set(shadow_jobs) == {ordinary_a.pk, ordinary_b.pk, internal_plant.pk}

    queue = broker.queues[METHOD_ISSUE.queue]
    messages = [Message.decode(queue.get_nowait()) for _ in range(queue.qsize())]
    dispatched_ids = [msg.args[0] for msg in messages if msg.actor_name == METHOD_ISSUE.actor]
    assert len(dispatched_ids) == 1
    assert dispatched_ids[0] in {shadow_jobs[ordinary_a.pk].pk, shadow_jobs[ordinary_b.pk].pk}

    # Holding another shadow lease blocks any further shadow dispatch.
    first_job = MethodSlotJob.objects.get(pk=dispatched_ids[0])
    MethodSlotJob.objects.filter(pk=first_job.pk).update(
        status=SlotStatus.RUNNING,
        lease_token=uuid4(),
        lease_expires_at=shadow_at + timedelta(minutes=10),
    )
    assert pending_shadow_job_ids(shadow_at) == []
    MethodSlotJob.objects.filter(pk=first_job.pk).update(
        status=SlotStatus.PENDING, lease_token=None, lease_expires_at=None
    )

    # Open foreground live work produced by the scheduler suppresses shadow dispatch until it ends.
    late_morning_plant = enrolled_plant(ordinary_sys, monkeypatch)
    recorded_access(monkeypatch, settings)
    weather_transport(monkeypatch, weather)
    monkeypatch.setattr(issue, "HISTORY_THRESHOLDS", ZERO_HISTORY_THRESHOLDS)
    fake_version(monkeypatch)
    monkeypatch.setattr(timezone, "now", lambda: shadow_at)
    live_broker, live_dispatch = method_phase()
    live_outcome = live_dispatch()
    assert not live_outcome.error
    live_queue = live_broker.queues[METHOD_ISSUE.queue]
    live_messages = [Message.decode(live_queue.get_nowait()) for _ in range(live_queue.qsize())]
    live_broker.close()

    open_morning = MethodSlotJob.objects.get(plant=late_morning_plant, slot_at=morning_ref)
    assert (open_morning.phase, open_morning.status) == (SlotPhase.WINDOW, SlotStatus.PENDING)
    assert pending_shadow_job_ids(shadow_at) == []
    published_method_ids = [
        msg.args[0] for msg in live_messages if msg.actor_name == METHOD_ISSUE.actor
    ]
    assert set(published_method_ids).isdisjoint(
        MethodSlotJob.objects.filter(phase=SlotPhase.SHADOW).values_list("pk", flat=True)
    )

    for msg in live_messages:
        if msg.actor_name == MORNING_WEATHER.actor:
            deliver_morning_opportunity(msg.args[0])
    deliver_method_issue(open_morning.pk)
    open_morning.refresh_from_db()
    assert open_morning.status == SlotStatus.SUCCEEDED

    resumed_ids = pending_shadow_job_ids(shadow_at)
    ordinary_shadow_ids = set(
        MethodSlotJob.objects.filter(
            plant_id__in=(ordinary_a.pk, ordinary_b.pk, late_morning_plant.pk),
            phase=SlotPhase.SHADOW,
            slot_at=shadow_slot,
        ).values_list("pk", flat=True)
    )
    assert len(resumed_ids) == 1
    assert resumed_ids[0] in ordinary_shadow_ids

    # Morning update windows suppress shadow dispatch completely.
    with monkeypatch.context() as ctx:
        ctx.setattr(
            scheduler,
            "update_windows",
            lambda now, horizon: ((now, now + horizon),),
        )
        assert pending_shadow_job_ids(shadow_at) == []

    # Once ordinary shadow jobs are settled, internal workspace shadow job is dispatched.
    MethodSlotJob.objects.filter(
        plant_id__in=(ordinary_a.pk, ordinary_b.pk, late_morning_plant.pk), phase=SlotPhase.SHADOW
    ).update(status=SlotStatus.SUCCEEDED, finished_at=shadow_at)
    assert pending_shadow_job_ids(shadow_at) == [shadow_jobs[internal_plant.pk].pk]


@pytest.mark.django_db(transaction=True, databases=["default", "auth_cache"])
def test_the_method_phase_does_not_grow_with_plants_whose_shadow_is_settled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pyracast.method_forecasts.models import MethodSlotJob, SlotPhase, SlotStatus

    morning_ref = datetime(2026, 12, 20, 5, 40, tzinfo=UTC)
    shadow_slot = datetime(2026, 12, 20, 10, 15, tzinfo=UTC)
    shadow_at = datetime(2026, 12, 20, 10, 20, tzinfo=UTC)

    system, _ = make_plant(monkeypatch)
    _, dispatch = method_phase()

    def seed(count: int) -> None:
        for _ in range(count):
            plant = enrolled_plant(system, monkeypatch)
            MethodSlotJob.objects.create(
                plant=plant,
                slot_at=morning_ref,
                phase=SlotPhase.WINDOW,
                available_at=morning_ref,
                status=SlotStatus.SUCCEEDED,
                finished_at=morning_ref + timedelta(minutes=5),
            )
            MethodSlotJob.objects.create(
                plant=plant,
                slot_at=shadow_slot,
                phase=SlotPhase.SHADOW,
                available_at=shadow_slot,
                status=SlotStatus.SUCCEEDED,
                finished_at=shadow_slot + timedelta(minutes=5),
            )
        monkeypatch.setattr(timezone, "now", lambda: shadow_at)

    assert_scale_invariant(seed, dispatch, small=2, large=20)
    unscheduled = enrolled_plant(system, monkeypatch)
    MethodSlotJob.objects.create(
        plant=unscheduled,
        slot_at=morning_ref,
        phase=SlotPhase.WINDOW,
        available_at=morning_ref,
        status=SlotStatus.SUCCEEDED,
        finished_at=morning_ref + timedelta(minutes=5),
    )
    monkeypatch.setattr(timezone, "now", lambda: shadow_at)
    dispatch()
    assert MethodSlotJob.objects.filter(
        plant=unscheduled, slot_at=shadow_slot, phase=SlotPhase.SHADOW
    ).exists()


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
    CollectionJob.objects.update(status="succeeded")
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
