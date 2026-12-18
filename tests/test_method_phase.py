from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta
from threading import Barrier

import pytest
from django.db import connections
from django.utils import timezone
from dramatiq import Message
from dramatiq.brokers.stub import StubBroker

from pyracast.accounts.authorization import Member
from pyracast.background.failures import PhaseOutcome
from pyracast.connections.models import SiteBinding
from pyracast.orchestration.dispatcher import phases
from pyracast.orchestration.kinds import register_actors
from pyracast.plants.capacity import Values
from pyracast.plants.models import Plant
from pyracast.plants.operations import create_plant
from pyracast.plants.parameters import PlantParameters
from pyracast.regions.models import Region
from pyracast.trash import trash_region
from tests.support.budgets import assert_scale_invariant
from tests.support.domain import NOW, System
from tests.support.method_issues import LIVE_SLOT as SLOT
from tests.support.method_issues import enroll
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

    monkeypatch.setattr(slots, "update_start", unavailable)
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
