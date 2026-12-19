from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, timedelta
from threading import Barrier, Event
from types import SimpleNamespace
from typing import cast
from uuid import uuid4

import httpx
import pytest
from django.apps import apps
from django.conf import LazySettings
from django.db import connection, connections
from django.db.models import Manager, Model
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from dramatiq import Actor, Message
from dramatiq.brokers.stub import StubBroker

from pyracast.accounts.authorization import Member as WorkspaceMember
from pyracast.accounts.authorization import Platform
from pyracast.accounts.models import Tenant
from pyracast.background import clock as job_clock
from pyracast.background.deadlines import DISPATCH_RESERVATION, LEASE
from pyracast.background.failures import ItemsFailedError, PhaseOutcome
from pyracast.epias import TIMEZONE, EpiasDay, EpiasPlant
from pyracast.forecast_method.contract import Member
from pyracast.forecasts.models import CollectionJob
from pyracast.hosted_weather.models import HostedRun
from pyracast.hosted_weather.plan import history_plan
from pyracast.metering import acquisition as production_jobs
from pyracast.metering import official_schedules
from pyracast.metering import runtime as production_runtime
from pyracast.metering.models import (
    EpiasCollectionJob,
    EpiasConnection,
    EpiasSnapshot,
    MarketAccount,
    MeterCollection,
    MeterPeriod,
    MeterRequirement,
    OfficialResource,
    OfficialScheduleJob,
    ScheduleDiscoveryJob,
)
from pyracast.metering.official_acquisition import Scope, demand
from pyracast.metering.official_publication_runtime import run_official_publication
from pyracast.metering.scheduler import enqueue_connection, repair_connection
from pyracast.metering.status import get_epias_status
from pyracast.method_forecasts import weather_history_reconcile
from pyracast.method_forecasts.models import MethodSlotJob, RetrospectiveUnit
from pyracast.method_forecasts.retrospective import start_retrospective
from pyracast.orchestration import dispatcher
from pyracast.orchestration.delivery_health import delivery_health
from pyracast.orchestration.kinds import register_actors
from pyracast.plants.models import CalibrationRun, MethodIssueOrigin, Plant, PlantConfiguration
from pyracast.plants.operations import revise_plant
from pyracast.plants.parameters import declared_parameters
from tests.support.concurrency import committed_elsewhere
from tests.support.domain import NOW, System
from tests.support.hosted_weather import seed_hosted_runs
from tests.support.meter_acquisition import install_store
from tests.support.meter_periods import collected, seed_activation
from tests.support.metering import NEXT_NIGHT, PROVIDER_PLANT, FixtureClient, connect
from tests.support.method_issues import (
    capacity_of,
    enroll,
    neutral_plant,
    recorded_access,
    weather_transport,
)
from tests.support.official_schedule_jobs import JobProvider, manual_mapping
from tests.support.plant_operations import make_plant, set_plant_mounting
from tests.support.retrospective import held_issue
from tests.support.trash_operations import sibling_plant

pytestmark = pytest.mark.django_db(transaction=True)
DAY = timedelta(days=1)
STEP = timedelta(seconds=1)
WEATHER_ACTOR = "deliver_weather_feed"
PRODUCTION_ACTOR = "acquire_meter_period"
PAST_DAY_ACTOR = "compute_retrospective_unit"


@dataclass
class DispatchCycle:
    now: datetime
    broker: StubBroker
    actors: dict[str, Actor[[int], None]]

    def phase(self, name: str) -> Callable[[], PhaseOutcome]:
        phases = dict(dispatcher.phases(self.actors, self.now))
        assert name in phases, f"The dispatcher must run the {name} phase."
        return phases[name]

    def messages(self, queue: str) -> list[tuple[str, int]]:
        messages = [Message.decode(payload) for payload in self.broker.queues[queue].queue]
        return [(message.actor_name, int(message.args[0])) for message in messages]

    def deliver(self, actor: str, job_id: int) -> None:
        self.actors[actor](job_id)


@pytest.fixture
def cycle(monkeypatch: pytest.MonkeyPatch) -> DispatchCycle:
    broker = StubBroker()
    install_store(monkeypatch)
    value = DispatchCycle(NOW, broker, register_actors(broker))
    monkeypatch.setattr(timezone, "now", lambda: value.now)
    monkeypatch.setattr(
        job_clock, "time", SimpleNamespace(monotonic=lambda: (value.now - NOW).total_seconds())
    )
    monkeypatch.setattr(production_runtime, "datetime", SimpleNamespace(now=lambda _: value.now))
    if (manager := weather_rows("WeatherHistorySettings")) is not None:
        manager.get_or_create(
            pk=1, defaults={"calls_per_point_entry": 2500, "calls_per_month": 10000}
        )
    return value


def weather_rows(name: str = "WeatherFeed") -> Manager[Model] | None:
    try:
        return cast("Manager[Model]", apps.get_model("hosted_weather", name)._default_manager)
    except LookupError:
        return None


def take_phase(cycle: DispatchCycle, name: str) -> PhaseOutcome:
    return cycle.phase(name)()


def meter(system: System, plant: Plant, *, settlement: bool = False) -> EpiasConnection:
    return EpiasConnection.objects.create(
        plant=plant,
        provider_plant_id=PROVIDER_PLANT.id,
        settlement_plant_id=7001 if settlement else None,
        eic=f"40W{plant.pk:012d}A",
        name=PROVIDER_PLANT.name,
        connected_by=system.admin,
    )


def projection_job(
    linked: EpiasConnection,
    now: datetime,
    *,
    day: date | None = None,
    background: bool = True,
    available_at: datetime | None = None,
    **state: object,
) -> EpiasCollectionJob:
    if any(field.name == "background" for field in EpiasCollectionJob._meta.fields):
        state["background"] = background
    configuration = linked.plant.current_configuration
    assert configuration is not None
    job = EpiasCollectionJob.objects.create(
        connection=linked,
        plant=linked.plant,
        configuration=configuration,
        connection_revision=linked.revision,
        provider_plant={
            "id": linked.provider_plant_id,
            "eic": linked.eic,
            "name": linked.name,
            "short_name": "",
        },
        target_date=day or now.astimezone(TIMEZONE).date() - DAY,
        scheduled_for=now,
        available_at=available_at or now,
        **state,
    )
    if job.status == "succeeded":
        # A job succeeds only with a complete snapshot of its day.
        collected([job], now)
    return job


def tracking_site(monkeypatch: pytest.MonkeyPatch, *, label: str = "") -> tuple[System, Plant]:
    with monkeypatch.context() as clock:
        system, plant = neutral_plant(clock, label=label)
    CollectionJob.objects.filter(binding=system.binding).update(status="succeeded")
    plant.refresh_from_db()
    return system, plant


def fixed_site(monkeypatch: pytest.MonkeyPatch) -> tuple[System, Plant]:
    with monkeypatch.context() as clock:
        system, plant = make_plant(clock)
    CollectionJob.objects.filter(binding=system.binding).update(status="succeeded")
    return system, plant


def other_tracking_plant(system: System) -> Plant:
    plant = sibling_plant(system)
    configuration_id = plant.current_configuration_id
    assert configuration_id is not None
    set_plant_mounting(plant, "tracking")
    CollectionJob.objects.filter(binding_id=plant.region.approved_binding_id).update(
        status="succeeded"
    )
    plant.refresh_from_db()
    return plant


def past_day(system: System, plant: Plant, monkeypatch: pytest.MonkeyPatch) -> RetrospectiveUnit:
    facts = enroll(system, plant, monkeypatch, at=NOW - DAY, with_feed=False)
    target = NOW.date() - DAY
    return start_retrospective(
        system.admin,
        plant.region_id,
        target,
        target,
        ("08:40",),
        expected_facts=facts.pk,
        expected_capacity=capacity_of(plant).pk,
        now=NOW,
    ).units.get()


def queued_for_plant(model: Manager[Model], plant: Plant) -> int:
    from pyracast.hosted_weather.points import coordinate_decimal

    return int(
        model.values_list("pk", flat=True).get(
            latitude=coordinate_decimal(plant.region.latitude),
            longitude=coordinate_decimal(plant.region.longitude),
            status="active",
        )
    )


@pytest.mark.parametrize("initial_at", [NOW, NEXT_NIGHT], ids=["quiet", "nightly"])
def test_initial_production_keeps_only_the_nightly_deadline_in_the_foreground(
    monkeypatch: pytest.MonkeyPatch, initial_at: datetime
) -> None:
    system, plant = make_plant(monkeypatch)
    monkeypatch.setattr(timezone, "now", lambda: initial_at)
    linked = meter(system, plant, settlement=True)
    seed_activation(linked)
    initial_ids = enqueue_connection(linked, initial_at, initial=True)
    rows = EpiasCollectionJob.objects.filter(pk__in=initial_ids)
    assert rows.filter(source_kind="realtime_generation").count() == 90
    assert rows.filter(source_kind="settlement_injection").count() == 12
    live = rows.filter(retry_until__isnull=False)
    if initial_at == NEXT_NIGHT:
        yesterday = live.get()
        assert yesterday.source_kind == "realtime_generation"
        assert yesterday.target_date == initial_at.astimezone(TIMEZONE).date() - DAY
        assert yesterday.retry_until == NEXT_NIGHT + timedelta(hours=6)
    else:
        assert not live.exists()
    assert {row["id"] for row in rows.values() if row.get("background")} == set(
        rows.exclude(pk__in=live.values("pk")).values_list("pk", flat=True)
    )
    assert enqueue_connection(linked, initial_at + STEP, initial=True) == initial_ids
    assert {row["id"] for row in rows.values() if row.get("background")} == set(
        rows.exclude(pk__in=live.values("pk")).values_list("pk", flat=True)
    )


def test_nightly_rolling_and_repair_preserve_initial_slot_classification(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = make_plant(monkeypatch)
    linked = meter(system, plant, settlement=True)
    configuration = plant.current_configuration
    assert configuration is not None
    PlantConfiguration.objects.filter(pk=configuration.pk).update(created_at=NEXT_NIGHT)
    configuration.refresh_from_db()

    seed_activation(linked)
    initial = enqueue_connection(linked, NEXT_NIGHT, initial=True)
    rows = EpiasCollectionJob.objects.filter(pk__in=initial)
    yesterday = rows.get(retry_until__isnull=False)
    rolled = enqueue_connection(linked, NEXT_NIGHT + STEP)
    assert yesterday.pk in rolled
    assert set(rolled) & set(initial) == {yesterday.pk}
    assert len(rolled) == 9
    assert not EpiasCollectionJob.objects.filter(pk__in=rolled, background=True).exists()
    assert EpiasCollectionJob.objects.get(pk=yesterday.pk).retry_until == NEXT_NIGHT + timedelta(
        hours=6
    )
    MeterRequirement.objects.filter(
        pk__in=rows.exclude(pk=yesterday.pk).values("requirement_id")
    ).update(status="failed")
    rows.exclude(pk=yesterday.pk).update(status="failed")

    rolling_at = NEXT_NIGHT + DAY
    ordinary = enqueue_connection(linked, rolling_at)
    repairs = repair_connection(linked, configuration, rolling_at)
    assert ordinary
    assert repairs
    assert set(ordinary + repairs).isdisjoint(initial)
    later = EpiasCollectionJob.objects.filter(pk__in=ordinary + repairs)
    assert not later.filter(retry_until__isnull=True).exists()
    assert all(not row.get("background") for row in later.values())
    assert {row["id"] for row in rows.values() if row.get("background")} == set(initial) - {
        yesterday.pk
    }
    checks = list(MeterRequirement.objects.order_by("pk").values())
    assert set(enqueue_connection(linked, rolling_at, initial=True)) == set(
        initial + rolled + ordinary + repairs
    )
    assert list(MeterRequirement.objects.order_by("pk").values()) == checks
    assert not EpiasCollectionJob.objects.filter(pk=yesterday.pk).values().get().get("background")


def test_nightly_deadline_promotes_only_the_previous_day_realtime_slot(
    monkeypatch: pytest.MonkeyPatch, cycle: DispatchCycle
) -> None:
    system, plant = fixed_site(monkeypatch)
    linked = meter(system, plant)
    cycle.now = NEXT_NIGHT
    midnight = NEXT_NIGHT - timedelta(hours=3)
    initial = enqueue_connection(linked, midnight, initial=True)
    slots = EpiasCollectionJob.objects.filter(pk__in=initial)
    yesterday = slots.latest("target_date")
    older = slots.get(target_date=yesterday.target_date - DAY)
    assert yesterday.pk in enqueue_connection(linked, cycle.now)
    rows = EpiasCollectionJob.objects.filter(pk__in=(yesterday.pk, older.pk))
    jobs = {row["id"]: row for row in rows.values()}
    assert (jobs[yesterday.pk].get("background"), jobs[yesterday.pk]["retry_until"]) == (
        False,
        NEXT_NIGHT + timedelta(hours=6),
    )
    assert (jobs[older.pk].get("background"), jobs[older.pk]["retry_until"]) == (True, None)

    monkeypatch.setattr(dispatcher, "enqueue_due_epias_jobs", lambda *, now: None)
    assert take_phase(cycle, "metering").published == 1
    published = cycle.messages("epias")
    assert (PRODUCTION_ACTOR, yesterday.requirement_id) in published
    assert (PRODUCTION_ACTOR, older.requirement_id) not in published


def test_production_rows_have_one_publisher_even_if_scheduling_failed(
    monkeypatch: pytest.MonkeyPatch, cycle: DispatchCycle
) -> None:
    system, plant = fixed_site(monkeypatch)
    linked = meter(system, plant)
    past = production_job(linked, NOW, day=NOW.date() - 3 * DAY)
    live = production_job(linked, NOW, background=False, retry_until=NOW + LEASE)
    expired = production_job(
        linked, NOW, day=NOW.date() - 2 * DAY, background=False, retry_until=NOW
    )

    def broken_scheduler(*, now: datetime) -> None:
        assert now == NOW
        raise ItemsFailedError(1)

    monkeypatch.setattr(dispatcher, "enqueue_due_epias_jobs", broken_scheduler)
    with pytest.raises(ItemsFailedError) as failure:
        take_phase(cycle, "metering")
    assert (failure.value.published, failure.value.count) == (1, 1)
    assert cycle.messages("epias") == [(PRODUCTION_ACTOR, live.pk)]
    expired.refresh_from_db()
    assert (expired.status, expired.last_error) == ("failed", "retry_window_expired")
    assert take_phase(cycle, "background") == PhaseOutcome(published=0)

    monkeypatch.setattr(production_jobs, "get_epias_client", FixtureClient)
    cycle.deliver(PRODUCTION_ACTOR, live.pk)
    live.refresh_from_db()
    assert live.status == "completed"
    assert take_phase(cycle, "background") == PhaseOutcome(published=1)
    assert cycle.messages("epias") == [(PRODUCTION_ACTOR, live.pk), (PRODUCTION_ACTOR, past.pk)]


def test_initial_production_can_wait_without_a_delayed_collection_alarm(
    monkeypatch: pytest.MonkeyPatch, cycle: DispatchCycle
) -> None:
    system, plant = fixed_site(monkeypatch)
    linked = connect(plant, system.admin)
    cycle.now += timedelta(minutes=6)

    status = get_epias_status(plant.pk, access=Platform(system.admin))
    assert status.pending_jobs == 90
    assert delivery_health(cycle.now).counts["overdue_metering"] == 0

    projection_job(linked, NOW + STEP, background=False, retry_until=NEXT_NIGHT)
    assert delivery_health(cycle.now).alarms["overdue_metering"] == 1


def test_dispatch_supersedes_only_unclaimed_production_after_a_configuration_change(
    monkeypatch: pytest.MonkeyPatch, cycle: DispatchCycle
) -> None:
    system, plant = fixed_site(monkeypatch)
    linked = meter(system, plant)
    enqueue_connection(linked, cycle.now, initial=True)
    configuration_id = plant.current_configuration_id
    old_rows = EpiasCollectionJob.objects.filter(
        connection=linked, configuration_id=configuration_id
    )
    parameters = declared_parameters(plant)
    assert parameters is not None
    assert take_phase(cycle, "background") == PhaseOutcome(published=1)
    [(actor, job_id)] = cycle.messages("epias")
    entered, release = Event(), Event()

    class PausedMeter(FixtureClient):
        def fetch_day(
            self, plant: EpiasPlant, day: date, *, deadline: float | None = None
        ) -> EpiasDay:
            entered.set()
            assert release.wait(timeout=10)
            return super().fetch_day(plant, day, deadline=deadline)

    monkeypatch.setattr(production_jobs, "get_epias_client", PausedMeter)

    def deliver() -> None:
        try:
            cycle.deliver(actor, job_id)
        finally:
            connections.close_all()

    with ThreadPoolExecutor(1) as pool:
        worker = pool.submit(deliver)
        try:
            assert entered.wait(timeout=10)
            cycle.now += STEP
            revised = revise_plant(
                WorkspaceMember(system.member),
                system.tenant.pk,
                system.region.pk,
                plant.pk,
                replace(parameters, production_start=parameters.production_start - DAY),
            )
            assert revised.current_configuration_id != configuration_id
            assert take_phase(cycle, "metering") == PhaseOutcome(published=0)
            assert old_rows.filter(status="superseded", attempts=0).count() == 90
            assert MeterRequirement.objects.filter(status="running", attempts=1).get().pk == job_id
            assert get_epias_status(plant.pk, access=Platform(system.admin)).pending_jobs == 90
        finally:
            release.set()
        worker.result(timeout=15)

    assert MeterRequirement.objects.get(pk=job_id).status == "completed"
    assert old_rows.filter(status="superseded", requirement_id=job_id).exists()
    assert not EpiasSnapshot.objects.filter(job__requirement_id=job_id).exists()
    assert get_epias_status(plant.pk, access=Platform(system.admin)).pending_jobs == 90
    # Yesterday's ready projection is foreground regardless of its initial purchase, so background
    # history yields until metering delivers that projection for the revised configuration.
    assert take_phase(cycle, "background") == PhaseOutcome(published=0)
    assert take_phase(cycle, "metering") == PhaseOutcome(published=1)
    proj_actor, proj_id = cycle.messages("epias")[-1]
    assert proj_actor == "collect_epias"
    assert (
        EpiasCollectionJob.objects.get(pk=proj_id).configuration_id
        == revised.current_configuration_id
    )
    cycle.deliver(proj_actor, proj_id)
    assert take_phase(cycle, "background") == PhaseOutcome(published=1)
    _, replacement_id = cycle.messages("epias")[-1]
    assert (
        EpiasCollectionJob.objects.get(
            requirement_id=replacement_id, connection=linked, status="pending"
        ).configuration_id
        == revised.current_configuration_id
    )


def test_concurrent_publishers_and_redelivery_share_the_same_background_slot(
    monkeypatch: pytest.MonkeyPatch, cycle: DispatchCycle
) -> None:
    system, plant = fixed_site(monkeypatch)
    linked = meter(system, plant)
    first = production_job(linked, NOW)
    second = production_job(linked, NOW, day=NOW.date() - 2 * DAY)
    gate = Barrier(2)
    enqueue = cycle.broker.enqueue

    def publish_committed(message: Message[None], *, delay: int | None = None) -> Message[None]:
        job_id = int(message.args[0])
        committed = committed_elsewhere(
            lambda: MeterRequirement.objects.values_list("dispatched_at", flat=True).get(pk=job_id)
        )
        assert committed == cycle.now
        return enqueue(message, delay=delay)

    monkeypatch.setattr(cycle.broker, "enqueue", publish_committed)

    def publish() -> PhaseOutcome:
        try:
            gate.wait(timeout=10)
            return take_phase(cycle, "background")
        finally:
            connections.close_all()

    with ThreadPoolExecutor(2) as pool:
        calls = [pool.submit(publish) for _ in range(2)]
        outcomes = [call.result(timeout=15) for call in calls]
    assert sorted(outcome.published for outcome in outcomes if outcome.published is not None) == [
        0,
        1,
    ]
    assert cycle.messages("epias") == [(PRODUCTION_ACTOR, first.pk)]
    assert take_phase(cycle, "background") == PhaseOutcome(published=0)
    cycle.now += DISPATCH_RESERVATION
    assert take_phase(cycle, "background") == PhaseOutcome(published=1)
    assert cycle.messages("epias") == [(PRODUCTION_ACTOR, first.pk)] * 2

    entered, release = Event(), Event()

    class PausedMeter(FixtureClient):
        def fetch_day(
            self, plant: EpiasPlant, day: date, *, deadline: float | None = None
        ) -> EpiasDay:
            entered.set()
            assert release.wait(timeout=10)
            return super().fetch_day(plant, day, deadline=deadline)

    monkeypatch.setattr(production_jobs, "get_epias_client", PausedMeter)

    def deliver() -> None:
        try:
            cycle.deliver(PRODUCTION_ACTOR, first.pk)
        finally:
            connections.close_all()

    with ThreadPoolExecutor(1) as pool:
        worker = pool.submit(deliver)
        try:
            assert entered.wait(timeout=10)
            cycle.deliver(PRODUCTION_ACTOR, first.pk)
            cycle.deliver(PRODUCTION_ACTOR, second.pk)
            assert take_phase(cycle, "background") == PhaseOutcome(published=0)
            first.refresh_from_db()
            second.refresh_from_db()
            assert (first.status, first.attempts, second.attempts) == ("running", 1, 0)
        finally:
            release.set()
        worker.result(timeout=15)

    first.refresh_from_db()
    assert (first.status, first.attempts) == ("completed", 1)
    assert take_phase(cycle, "background") == PhaseOutcome(published=1)
    assert cycle.messages("epias")[-1] == (PRODUCTION_ACTOR, second.pk)


@pytest.mark.parametrize(
    ("at", "blocks"),
    [
        ("05:24:59", False),
        ("05:25:00", True),
        ("05:29:59", True),
        ("05:30:00", True),
        ("06:10:00", True),
        ("06:10:01", False),
    ],
)
def test_background_admission_respects_both_morning_boundaries(
    monkeypatch: pytest.MonkeyPatch, cycle: DispatchCycle, at: str, blocks: bool
) -> None:
    system, plant = fixed_site(monkeypatch)
    cycle.now = datetime.fromisoformat(f"2026-11-10T{at}+00:00")
    job = production_job(meter(system, plant), cycle.now)
    assert take_phase(cycle, "background") == PhaseOutcome(published=int(not blocks))
    assert cycle.messages("epias") == ([] if blocks else [(PRODUCTION_ACTOR, job.pk)])
    if blocks:
        cycle.now = datetime(2026, 11, 10, 6, 10, 1, tzinfo=UTC)
        assert take_phase(cycle, "background") == PhaseOutcome(published=1)


@pytest.mark.parametrize(
    "work", ["catch-up", "running-method", "forecast-lookahead", "foreground", "calibration"]
)
def test_due_running_and_soon_live_work_blocks_publication_and_delayed_claim(
    monkeypatch: pytest.MonkeyPatch, cycle: DispatchCycle, work: str
) -> None:
    system, plant = fixed_site(monkeypatch)
    linked = meter(system, plant)
    background = production_job(linked, NOW, day=NOW.date() - 2 * DAY)
    assert take_phase(cycle, "background") == PhaseOutcome(published=1)
    assert cycle.messages("epias") == [(PRODUCTION_ACTOR, background.pk)]
    if work == "catch-up":
        blocker: Model = MethodSlotJob.objects.create(
            plant=plant,
            slot_at=NOW.replace(hour=5, minute=40),
            phase="catch_up",
            available_at=NOW,
        )
    elif work == "running-method":
        blocker = MethodSlotJob.objects.create(
            plant=plant,
            slot_at=NOW.replace(hour=5, minute=40),
            available_at=NOW - DAY,
            status="running",
            attempts=1,
            lease_token=uuid4(),
            lease_expires_at=NOW + LEASE,
        )
    elif work == "forecast-lookahead":
        blocker, _ = CollectionJob.objects.update_or_create(
            binding=system.binding,
            endpoint="forecasts",
            scheduled_for=NOW,
            defaults={
                "available_at": NOW + timedelta(seconds=60),
                "target_date": NOW.date(),
                "status": "retry",
            },
        )
    elif work == "foreground":
        blocker = production_job(linked, NOW, background=False, retry_until=NOW + LEASE)
    else:
        configuration = plant.current_configuration
        assert configuration is not None
        blocker = CalibrationRun.objects.create(
            plant=plant,
            configuration=configuration,
            binding=system.binding,
            requested_by=system.member,
            window_start=NOW.date() - DAY,
            window_end=NOW.date() - DAY,
            cutoff_at=NOW,
            status="running",
            lease_token=uuid4(),
            lease_expires_at=NOW + LEASE,
        )

    assert take_phase(cycle, "background") == PhaseOutcome(published=0)
    seen: list[date] = []

    class Meter(FixtureClient):
        def fetch_day(
            self, plant: EpiasPlant, day: date, *, deadline: float | None = None
        ) -> EpiasDay:
            seen.append(day)
            return super().fetch_day(plant, day, deadline=deadline)

    monkeypatch.setattr(production_jobs, "get_epias_client", Meter)
    cycle.deliver(PRODUCTION_ACTOR, background.pk)
    background.refresh_from_db()
    assert (background.status, background.attempts, seen) == ("pending", 0, [])
    assert (
        MeterRequirement.objects.values_list("dispatched_at", flat=True).get(pk=background.pk)
        is None
    )
    assert take_phase(cycle, "background") == PhaseOutcome(published=0)
    if isinstance(blocker, MeterRequirement):
        cycle.deliver(PRODUCTION_ACTOR, blocker.pk)
        assert seen == [blocker.period.period_start]
    else:
        blocker.delete()
    assert take_phase(cycle, "background") == PhaseOutcome(published=1)
    assert cycle.messages("epias") == [(PRODUCTION_ACTOR, background.pk)] * 2


def seed_weather_scope(linked: EpiasConnection, now: datetime) -> None:
    jobs = EpiasCollectionJob.objects.filter(pk__in=enqueue_connection(linked, now, initial=True))
    assert jobs.exists()
    collected(jobs, now)
    MeterRequirement.objects.filter(pk__in=jobs.values("requirement_id")).update(status="completed")


def acquisition_scopes(cycle: DispatchCycle) -> list[str]:
    with CaptureQueriesContext(connection) as queries:
        take_phase(cycle, "reconcile")
    return [
        query["sql"].partition(" WHERE ")[2].partition(" ORDER BY ")[0]
        for query in queries.captured_queries
        if 'FROM "hosted_weather_hostedrun"' in query["sql"]
        and '"first_hour" BETWEEN' in query["sql"]
    ]


def test_reconcile_checks_the_current_clock_and_preserves_feeds_during_live_priority(
    monkeypatch: pytest.MonkeyPatch, cycle: DispatchCycle
) -> None:
    system, plant = tracking_site(monkeypatch)
    seed_weather_scope(meter(system, plant, settlement=True), NOW)
    assert len(acquisition_scopes(cycle)) == 1
    loads = weather_rows()
    assert loads is not None
    existing = queued_for_plant(loads, plant)
    new = other_tracking_plant(system)
    seed_weather_scope(meter(system, new, settlement=True), NOW)

    cycle.now = datetime(2026, 11, 10, 5, 26, tzinfo=UTC)
    assert acquisition_scopes(cycle) == []
    assert loads.count() == 1
    assert not loads.filter(longitude=new.region.longitude).exists()

    cycle.now = datetime(2026, 11, 10, 5, 29, 59, tzinfo=UTC)
    captured_phase = cycle.phase("reconcile")
    EpiasConnection.objects.filter(plant=plant).update(enabled=False)
    cycle.now += STEP
    with CaptureQueriesContext(connection) as queries:
        captured_phase()
    assert not any('FROM "hosted_weather_hostedrun"' in item["sql"] for item in queries)
    assert loads.values_list("status", flat=True).get(pk=existing) == "active"
    assert loads.count() == 1
    assert not loads.filter(longitude=new.region.longitude).exists()


def test_reconcile_rotates_and_consolidates_plants_at_the_same_point(
    monkeypatch: pytest.MonkeyPatch, cycle: DispatchCycle
) -> None:
    monkeypatch.setattr(
        weather_history_reconcile, "_admissions", weather_history_reconcile._Rotation()
    )
    system, plant = tracking_site(monkeypatch)
    candidates = (plant, other_tracking_plant(system), other_tracking_plant(system))
    for candidate in candidates:
        seed_weather_scope(meter(system, candidate, settlement=True), NOW)
    loads = weather_rows()
    assert loads is not None
    monkeypatch.setattr(weather_history_reconcile, "BATCH", 1)
    for number, candidate in enumerate(candidates, start=1):
        assert len(acquisition_scopes(cycle)) == 1
        assert queued_for_plant(loads, candidate) > 0
        assert loads.count() == min(number, 2)
    assert queued_for_plant(loads, candidates[1]) == queued_for_plant(loads, candidates[2])
    assert len(acquisition_scopes(cycle)) == 1


def test_reconcile_skips_unchanged_held_history_until_inputs_or_publication_change(
    monkeypatch: pytest.MonkeyPatch, cycle: DispatchCycle
) -> None:
    system, plant = tracking_site(monkeypatch)
    linked = meter(system, plant, settlement=True)
    seed_weather_scope(linked, NOW)
    first = NOW.date() - 365 * DAY
    held = []
    for item in history_plan(first, TIMEZONE, NOW):
        count = 72 if item.kind == "single_run" else 24
        held.append(
            HostedRun(
                latitude=plant.region.latitude,
                longitude=plant.region.longitude,
                mode="paid",
                model=Member(item.model),
                kind=item.kind,
                first_hour=item.window.start,
                run_time=item.run_time,
                hour_count=count,
                cell_latitude=plant.region.latitude,
                cell_longitude=plant.region.longitude,
                elevation_m=1000.0,
                ghi=[400.0] * count,
                dni=[500.0] * count,
                dhi=[100.0] * count,
                temperature_2m=[15.0] * count,
                wind_speed_10m=[2.0] * count,
                fetched_at=NOW,
                request={},
                sha256="f" * 64,
            )
        )
    seed_hosted_runs(held, batch_size=100)
    assert [len(acquisition_scopes(cycle)) for _ in range(3)] == [1, 0, 0]
    loads = weather_rows()
    assert loads is not None
    assert loads.filter(entry_complete_at=NOW).count() == 1

    EpiasConnection.objects.filter(pk=linked.pk).update(revision=2)
    linked.refresh_from_db()
    seed_weather_scope(linked, NOW)
    assert acquisition_scopes(cycle) == []
    assert loads.filter(entry_complete_at=NOW).count() == 1

    cycle.now = datetime(2026, 11, 10, 0, 29, 59, tzinfo=UTC)
    projection_job(linked, cycle.now, day=NOW.date(), status="succeeded")
    assert acquisition_scopes(cycle) == []
    assert loads.filter(entry_complete_at=NOW).count() == 1
    assert acquisition_scopes(cycle) == []
    cycle.now += STEP
    deadline = cycle.now.replace(hour=9, minute=25)
    for hour, minute in ((0, 30), (2, 0), (5, 0), (5, 30), (6, 30), (8, 0), (9, 24)):
        cycle.now = cycle.now.replace(hour=hour, minute=minute)
        assert acquisition_scopes(cycle) == []
        assert loads.values_list("next_work_at", flat=True).get() == deadline
    cycle.now = deadline
    assert len(acquisition_scopes(cycle)) == 1
    assert queued_for_plant(loads, plant) > 0
    assert loads.values_list("next_work_at", flat=True).get() == deadline


def test_recent_weather_and_initial_production_alternate_between_equally_ranked_plants(
    monkeypatch: pytest.MonkeyPatch, cycle: DispatchCycle, settings: LazySettings
) -> None:
    system, weather_plant = tracking_site(monkeypatch)
    producer = sibling_plant(system)
    linked = meter(system, weather_plant, settlement=True)
    seed_weather_scope(linked, NOW)
    same_plant = production_job(
        linked, NOW, day=NOW.date() - 100 * DAY, available_at=NOW + 10 * STEP
    )
    other_link = meter(system, producer)
    second = production_job(other_link, NOW, available_at=NOW - STEP)
    fourth = production_job(other_link, NOW, day=NOW.date() - 2 * DAY)
    take_phase(cycle, "reconcile")
    loads = weather_rows()
    assert loads is not None
    weather_id = queued_for_plant(loads, weather_plant)
    recorded_access(monkeypatch, settings)
    starts = weather_transport(
        monkeypatch, lambda _: httpx.Response(503, headers={"Retry-After": "2"})
    )
    monkeypatch.setattr(production_jobs, "get_epias_client", FixtureClient)
    weather = (WEATHER_ACTOR, weather_id)
    Plant.objects.filter(pk=weather_plant.pk).update(last_background_served_at=NOW - 2 * STEP)
    Plant.objects.filter(pk=producer.pk).update(last_background_served_at=NOW - 3 * STEP)

    assert take_phase(cycle, "background") == PhaseOutcome(published=1)
    assert cycle.messages("retrospective") == [weather]
    assert cycle.messages("epias") == []
    assert loads.values_list("last_served_at", flat=True).get(pk=weather_id) is None
    cycle.deliver(*weather)

    cycle.now += STEP
    assert take_phase(cycle, "background") == PhaseOutcome(published=1)
    assert cycle.messages("epias") == [(PRODUCTION_ACTOR, second.pk)]
    cycle.deliver(PRODUCTION_ACTOR, second.pk)
    served = dict(Plant.objects.values_list("pk", "last_background_served_at"))
    assert served[weather_plant.pk] == NOW - 2 * STEP
    weather_served = loads.values_list("last_served_at", flat=True).get(pk=weather_id)
    producer_served = served[producer.pk]
    assert weather_served is not None
    assert producer_served == NOW - 3 * STEP
    served_feed = MeterCollection.objects.get(pk=second.period.collection_id).last_served_at
    assert served_feed
    assert NOW <= weather_served < served_feed

    cycle.now += 2 * STEP
    assert take_phase(cycle, "background") == PhaseOutcome(published=1)
    assert cycle.messages("retrospective") == [weather, weather]
    cycle.deliver(*weather)
    assert len(starts) == 2
    served_again = dict(Plant.objects.values_list("pk", "last_background_served_at"))
    weather_served_again, producer_served_again = (
        loads.values_list("last_served_at", flat=True).get(pk=weather_id),
        served_again[producer.pk],
    )
    assert weather_served_again is not None
    assert producer_served_again == producer_served == NOW - 3 * STEP
    assert weather_served_again > served_feed

    cycle.now += STEP
    assert take_phase(cycle, "background") == PhaseOutcome(published=1)
    assert cycle.messages("epias") == [(PRODUCTION_ACTOR, second.pk), (PRODUCTION_ACTOR, fourth.pk)]
    cycle.deliver(PRODUCTION_ACTOR, fourth.pk)
    same_plant.refresh_from_db()
    assert (same_plant.status, same_plant.attempts) == ("pending", 0)


def test_initial_production_prefers_the_earlier_feed_even_with_a_current_paid_issue(
    monkeypatch: pytest.MonkeyPatch, cycle: DispatchCycle
) -> None:
    system, issued_plant = tracking_site(monkeypatch)
    unissued = other_tracking_plant(system)
    facts = enroll(system, issued_plant, monkeypatch, at=NOW - 2 * DAY, with_feed=False)
    held_issue(
        facts,
        day=NOW.date() + DAY,
        slot=NOW.replace(hour=5, minute=40),
        issued_at=NOW.replace(hour=5, minute=45),
        origin=MethodIssueOrigin.LIVE,
    )
    preferred = production_job(meter(system, issued_plant), NOW, available_at=NOW - STEP)
    production_job(meter(system, unissued), NOW)

    assert take_phase(cycle, "background") == PhaseOutcome(published=1)
    assert cycle.messages("epias") == [(PRODUCTION_ACTOR, preferred.pk)]


def test_recent_weather_precedes_older_weather_and_older_weather_precedes_past_days(
    monkeypatch: pytest.MonkeyPatch, cycle: DispatchCycle, settings: LazySettings
) -> None:
    system, older = tracking_site(monkeypatch)
    newer = other_tracking_plant(system)
    past = past_day(system, older, monkeypatch)
    projection_job(meter(system, older), NOW, day=NOW.date() - 45 * DAY, status="succeeded")
    projection_job(meter(system, newer), NOW, status="succeeded")
    take_phase(cycle, "reconcile")
    take_phase(cycle, "reconcile")
    loads = weather_rows()
    assert loads is not None
    old_id = queued_for_plant(loads, older)
    new_id = queued_for_plant(loads, newer)
    loads.filter(pk=old_id).update(next_work_tier=1, recent_entry_complete_at=NOW)
    recorded_access(monkeypatch, settings)
    starts = weather_transport(monkeypatch, lambda _: httpx.Response(501))

    assert take_phase(cycle, "background") == PhaseOutcome(published=1)
    assert cycle.messages("retrospective") == [(WEATHER_ACTOR, new_id)]
    cycle.deliver(WEATHER_ACTOR, new_id)
    assert take_phase(cycle, "background") == PhaseOutcome(published=1)
    assert cycle.messages("retrospective")[-1] == (WEATHER_ACTOR, old_id)
    cycle.deliver(WEATHER_ACTOR, old_id)
    assert len(starts) == 2
    assert take_phase(cycle, "background") == PhaseOutcome(published=1)
    assert cycle.messages("retrospective") == [
        (WEATHER_ACTOR, new_id),
        (WEATHER_ACTOR, old_id),
        (PAST_DAY_ACTOR, past.pk),
    ]


@pytest.mark.parametrize(
    "market_work",
    [
        "due",
        "discovery",
        "mapped_discovery_with_backfill",
        "mapped_discovery_with_daily_plan",
        "internal_discovery_with_backfill",
        "future",
        "queued",
        "running",
        "paused",
    ],
)
def test_only_actionable_or_admitted_first_kgup_work_has_priority_over_weather(
    monkeypatch: pytest.MonkeyPatch,
    cycle: DispatchCycle,
    settings: LazySettings,
    market_work: str,
) -> None:
    system, plant = tracking_site(monkeypatch)
    linked = meter(system, plant, settlement=True)
    seed_weather_scope(linked, NOW)
    take_phase(cycle, "reconcile")
    loads = weather_rows()
    assert loads is not None
    weather_id = queued_for_plant(loads, plant)

    if market_work in {
        "discovery",
        "paused",
        "mapped_discovery_with_backfill",
        "mapped_discovery_with_daily_plan",
        "internal_discovery_with_backfill",
    }:
        if market_work == "internal_discovery_with_backfill":
            internal_system, internal_plant = tracking_site(monkeypatch, label="internal")
            Tenant.objects.filter(pk=internal_system.tenant.pk).update(is_internal=True)
            discovery_connection = meter(internal_system, internal_plant, settlement=True)
        else:
            discovery_connection = linked
        revision = seed_activation(
            discovery_connection, NOW, code_run_start=discovery_connection.revision
        )
        discovery = ScheduleDiscoveryJob.objects.create(
            connection_revision=revision,
            available_at=NOW,
            provider_pause_until=NOW + timedelta(hours=7) if market_work == "paused" else None,
        )
    if market_work != "discovery":
        monkeypatch.setattr(official_schedules, "get_epias_client", JobProvider)
        mapping = manual_mapping(system, plant)
        job = OfficialScheduleJob.objects.create(
            mapping=mapping,
            target_date=NOW.date() + DAY if market_work == "future" else NOW.date(),
            available_at=NOW,
            dispatched_at=NOW - STEP if market_work == "queued" else None,
            retry_until=NOW + DAY if market_work == "mapped_discovery_with_daily_plan" else None,
            status="running" if market_work == "running" else "pending",
            lease_token=uuid4() if market_work == "running" else None,
            lease_expires_at=NOW + LEASE if market_work == "running" else None,
        )

    if market_work == "paused":
        MarketAccount.objects.update_or_create(
            pk=1, defaults={"provider_pause_until": discovery.provider_pause_until}
        )
    recorded_access(monkeypatch, settings)
    publishes = market_work in {"future", "paused", "mapped_discovery_with_backfill"}
    assert take_phase(cycle, "background") == PhaseOutcome(published=int(publishes))
    assert cycle.messages("retrospective") == ([(WEATHER_ACTOR, weather_id)] if publishes else [])
    assert cycle.messages("epias") == []
    if market_work == "discovery":
        discovery.refresh_from_db()
        assert discovery.dispatched_at is None
    elif market_work == "paused":
        starts = weather_transport(monkeypatch, lambda _: httpx.Response(401))
        cycle.deliver(WEATHER_ACTOR, weather_id)
        assert len(starts) == 1
        discovery.refresh_from_db()
        job.refresh_from_db()
        assert (discovery.provider_pause_until, discovery.status, discovery.dispatched_at) == (
            NOW + timedelta(hours=7),
            "pending",
            None,
        )
        assert (job.provider_pause_until, job.status, job.dispatched_at) == (None, "pending", None)
        assert take_phase(cycle, "metering") == PhaseOutcome(published=0)
    else:
        job.refresh_from_db()
        assert job.dispatched_at == (NOW - STEP if market_work == "queued" else None)
        if market_work == "internal_discovery_with_backfill":
            discovery.refresh_from_db()
            assert discovery.dispatched_at is None
            stream = OfficialResource.objects.get(subscriptions__mapping=mapping)
            daily_plan = demand(Scope.plan(stream, NOW.astimezone(TIMEZONE).date()), NOW, "daily")
            assert run_official_publication(daily_plan.pk, now=NOW, client=JobProvider())
            assert take_phase(cycle, "metering") == PhaseOutcome(published=1)
            assert cycle.messages("epias") == [("collect_first_kgup", job.pk)]


@pytest.mark.parametrize("with_weather", [True, False], ids=["weather", "past-day"])
@pytest.mark.parametrize("refusal", ["provider_pause_until", "reserved_until"])
def test_a_market_refusal_leaves_the_background_slot_open_for_other_work(
    monkeypatch: pytest.MonkeyPatch,
    cycle: DispatchCycle,
    settings: LazySettings,
    with_weather: bool,
    refusal: str,
) -> None:
    system, work_plant = tracking_site(monkeypatch)
    producer = other_tracking_plant(system)
    past = past_day(system, work_plant, monkeypatch)
    if with_weather:
        recorded_access(monkeypatch, settings)
        projection_job(
            meter(system, work_plant), NOW, day=NOW.date() - 45 * DAY, status="succeeded"
        )
        take_phase(cycle, "reconcile")
        loads = weather_rows()
        assert loads is not None
        expected = WEATHER_ACTOR, queued_for_plant(loads, work_plant)
    else:
        expected = PAST_DAY_ACTOR, past.pk
    job = production_job(meter(system, producer), NOW)
    deadline = NOW + timedelta(minutes=15)
    account, _ = MarketAccount.objects.update_or_create(pk=1, defaults={refusal: deadline})
    before = MarketAccount.objects.values().get(pk=account.pk)

    assert take_phase(cycle, "background") == PhaseOutcome(published=1)
    assert cycle.messages("epias") == []
    assert cycle.messages("retrospective") == [expected]
    job.refresh_from_db()
    assert (job.attempts, job.dispatched_at) == (0, None)
    assert MarketAccount.objects.values().get(pk=account.pk) == before


def test_a_foreground_meter_that_becomes_due_wins_the_market_permit(
    cycle: DispatchCycle, monkeypatch: pytest.MonkeyPatch
) -> None:
    from pyracast.metering.market_admission import reserve
    from pyracast.metering.market_priority import METER

    system, plant = fixed_site(monkeypatch)
    linked = meter(system, plant)
    history = production_job(linked, cycle.now, day=cycle.now.date() - 2 * DAY)
    nightly = production_job(
        linked, cycle.now, day=cycle.now.date() - DAY, background=False, retry_until=NEXT_NIGHT
    )
    assert reserve(cycle.now, METER, background_meter_id=history.pk) is None
    assert reserve(cycle.now, METER) == (METER, nightly.pk)
    history.refresh_from_db()
    assert history.dispatched_at is None


@pytest.mark.parametrize("change", ["unit-rescheduled", "morning-starts"])
def test_background_publication_rechecks_the_selected_unit_and_the_current_window(
    cycle: DispatchCycle, monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    from pyracast.method_forecasts import background_candidates
    from pyracast.method_forecasts.background_admission import quiet

    system, plant = tracking_site(monkeypatch)
    unit = past_day(system, plant, monkeypatch)
    if change == "unit-rescheduled":

        def reschedule_after_ranking(
            candidate: background_candidates.Candidate, now: datetime
        ) -> bool:
            committed_elsewhere(
                lambda: RetrospectiveUnit.objects.filter(pk=unit.pk).update(available_at=now + DAY)
            )
            return background_candidates.reserve_background_candidate(candidate, now)

        monkeypatch.setattr(
            "pyracast.orchestration.background.reserve_background_candidate",
            reschedule_after_ranking,
        )
    else:

        def morning_after_check(now: datetime) -> bool:
            allowed = quiet(now)
            cycle.now = cycle.now.replace(hour=5, minute=30, second=0) + DAY
            return allowed

        monkeypatch.setattr(background_candidates, "quiet", morning_after_check)
    assert take_phase(cycle, "background") == PhaseOutcome(published=0)
    assert cycle.messages("retrospective") == []
    unit.refresh_from_db()
    assert (unit.status, unit.attempts, unit.dispatched_at) == ("pending", 0, None)


def production_job(
    linked: EpiasConnection,
    now: datetime,
    *,
    available_at: datetime | None = None,
    day: date | None = None,
    background: bool = True,
    retry_until: datetime | None = None,
) -> MeterRequirement:
    feed, _ = MeterCollection.objects.get_or_create(
        eic=linked.eic,
        provider_plant_id=linked.provider_plant_id,
        source_kind="realtime_generation",
        defaults={"opened_at": now},
    )
    target = day or now.astimezone(TIMEZONE).date() - DAY
    period = MeterPeriod.objects.create(collection=feed, period_start=target, period_end=target)
    return MeterRequirement.objects.create(
        period=period,
        check_key="initial" if background else "nightly",
        reason="initial" if background else "nightly",
        background=background,
        scheduled_for=now,
        available_at=available_at or now,
        retry_until=retry_until,
    )


def test_background_production_turn_order_ignores_neighbor_live_issue_status(
    monkeypatch: pytest.MonkeyPatch, cycle: DispatchCycle
) -> None:
    system, first = tracking_site(monkeypatch)
    second = other_tracking_plant(system)
    facts = enroll(system, first, monkeypatch, at=NOW - 2 * DAY)
    held_issue(
        facts,
        day=NOW.date() + DAY,
        slot=NOW.replace(hour=5, minute=40),
        issued_at=NOW.replace(hour=5, minute=45),
        origin=MethodIssueOrigin.LIVE,
    )
    earlier = production_job(meter(system, first), NOW, available_at=NOW - STEP)
    production_job(meter(system, second), NOW)
    assert take_phase(cycle, "background") == PhaseOutcome(published=1)
    assert cycle.messages("epias") == [(PRODUCTION_ACTOR, earlier.pk)]


def _seed_held_history_and_missing_yesterday(
    monkeypatch: pytest.MonkeyPatch,
    *,
    now: datetime,
    held_days: int,
) -> tuple[Plant, EpiasConnection, MeterCollection, MeterRequirement]:
    from decimal import Decimal
    from uuid import uuid4

    from pyracast.epias import EpiasDay, EpiasReading
    from pyracast.metering import period_store
    from pyracast.metering.models import MeterRequest
    from pyracast.metering.periods import publish_meter_edition, store_answer
    from pyracast.metering.requirements import seed_collection
    from pyracast.metering.subscriptions import ensure_subscriptions

    # Use the real PlatformMeterStore so held receipts project end-to-end.
    monkeypatch.setattr(period_store, "store", period_store.PlatformMeterStore())
    system, plant = tracking_site(monkeypatch)
    linked = meter(system, plant)
    from tests.support.meter_periods import seed_activation

    seed_activation(linked)
    MarketAccount.objects.get_or_create(pk=1)
    today = now.astimezone(TIMEZONE).date()
    endpoint = (
        "https://seffaflik.epias.com.tr/electricity-service/v1/generation/data/realtime-generation"
    )
    feed = MeterCollection.objects.create(
        source_kind="realtime_generation",
        eic=linked.eic,
        provider_plant_id=linked.provider_plant_id,
        opened_at=now - 100 * DAY,
    )
    # Seed held periods for older days (offset 2 .. held_days + 1); leave yesterday (offset 1) cold.
    for offset in range(2, held_days + 2):
        day = today - offset * DAY
        day_start = datetime.combine(day, datetime.min.time(), TIMEZONE)
        day_end = datetime.combine(day + DAY, datetime.min.time(), TIMEZONE)
        req_row = MeterRequest.objects.create(
            request_uuid=uuid4(),
            product="realtime_generation",
            market_zone=TIMEZONE.key,
            endpoint=endpoint,
            provider_identifier=feed.provider_plant_id,
            wire_start_day=day,
            wire_end_day=day,
            period_start=day_start.astimezone(UTC),
            period_end=day_end.astimezone(UTC),
            normalization_contract="hour-start-istanbul-v1",
            eic=feed.eic,
            directory_matched_at=now - DAY,
            directory_edition_ref="edition:1",
            requested_at=now - DAY,
        )
        readings = tuple(
            EpiasReading(day_start + timedelta(hours=h), f"{h:02}:00", Decimal("1.5"), None)
            for h in range(24)
        )
        receipt = store_answer(
            req_row.pk,
            uuid4(),
            now - DAY,
            EpiasDay(
                EpiasPlant(feed.provider_plant_id, feed.eic, "", ""),
                day,
                readings,
                now - DAY,
                '{"items": []}',
                endpoint,
                "realtime_generation",
            ),
        )
        assert receipt.edition_id is not None
        publish_meter_edition(receipt.edition_id, receipt.pk, now - DAY)
    seed_collection(feed, now)
    ensure_subscriptions([linked], now)
    yesterday_req = MeterRequirement.objects.get(
        period__collection=feed, period__period_start=today - DAY
    )
    return plant, linked, feed, yesterday_req


def test_morning_0837_restart_projects_yesterday_ahead_of_held_history_before_cutoff(
    monkeypatch: pytest.MonkeyPatch, cycle: DispatchCycle
) -> None:
    from pyracast.metering.models import EpiasSnapshot

    # 08:37 Istanbul = 05:37 UTC.
    start_at = datetime(2026, 11, 10, 5, 37, tzinfo=UTC)
    cycle.now = start_at
    _plant, linked, _feed, yesterday_req = _seed_held_history_and_missing_yesterday(
        monkeypatch, now=start_at, held_days=83
    )
    assert (
        EpiasCollectionJob.objects.filter(
            connection=linked, requirement__isnull=True, background=True
        ).count()
        == 83
    )
    yesterday_job = EpiasCollectionJob.objects.get(connection=linked, requirement=yesterday_req)
    assert yesterday_job.background is False

    # At 08:37:00, metering dispatches yesterday's acquisition and zero older held projections.
    monkeypatch.setattr(production_jobs, "get_epias_client", FixtureClient)
    take_phase(cycle, "metering")
    assert cycle.messages("epias") == [(PRODUCTION_ACTOR, yesterday_req.pk)]

    # Yesterday's acquisition finishes at 08:37:05.
    cycle.now = start_at + timedelta(seconds=5)
    actor_name, work_id = cycle.messages("epias")[0]
    cycle.broker.queues["epias"].get_nowait()
    cycle.broker.queues["epias"].task_done()
    cycle.deliver(actor_name, work_id)
    yesterday_req.refresh_from_db()
    assert yesterday_req.status == "completed"

    # At 08:37:30, ONLY yesterday's foreground projection goes out among collect_epias messages
    # (well before 08:40 cutoff), marked dispatched so 08:38:00 does not send a duplicate.
    cycle.now = start_at + timedelta(seconds=30)
    take_phase(cycle, "metering")
    projections = [item for item in cycle.messages("epias") if item[0] == "collect_epias"]
    assert projections == [("collect_epias", yesterday_job.pk)]
    yesterday_job.refresh_from_db()
    assert yesterday_job.dispatched_at == cycle.now

    cycle.now = start_at + timedelta(seconds=60)
    take_phase(cycle, "metering")
    projections_after = [item for item in cycle.messages("epias") if item[0] == "collect_epias"]
    assert projections_after == [("collect_epias", yesterday_job.pk)]

    # Worker drains the real queue in FIFO order and projects yesterday before 08:40.
    monkeypatch.setattr(production_jobs, "get_epias_client", FixtureClient)
    processed = _drain_epias_queue(cycle)
    assert ("collect_epias", yesterday_job.pk) in processed
    refreshed_job = EpiasCollectionJob.objects.get(pk=yesterday_job.pk)
    assert (refreshed_job.status, refreshed_job.dispatched_at) == ("succeeded", None)
    assert EpiasSnapshot.objects.get(job=yesterday_job).complete


def test_held_history_projections_mark_sent_once_and_yield_to_0855_morning_work(
    monkeypatch: pytest.MonkeyPatch, cycle: DispatchCycle
) -> None:
    from pyracast.metering.directory_models import DirectoryRefresh
    from pyracast.metering.models import EpiasSnapshot, ScheduleDiscoveryJob

    # Just before 08:30 Istanbul (05:29:30 UTC): quiet window allows bounded held projections.
    before_morning = datetime(2026, 11, 10, 5, 29, 30, tzinfo=UTC)
    cycle.now = before_morning
    _plant, linked, feed, yesterday_req = _seed_held_history_and_missing_yesterday(
        monkeypatch, now=before_morning, held_days=25
    )
    # Remove unrelated market work so only held projections exist at 08:29:30.
    MeterRequirement.objects.filter(period__collection=feed).update(status="superseded")
    EpiasCollectionJob.objects.filter(connection=linked, requirement__isnull=False).update(
        status="superseded"
    )
    ScheduleDiscoveryJob.objects.all().delete()
    DirectoryRefresh.objects.all().delete()

    from pyracast.orchestration.dispatcher import _publish_market
    from pyracast.orchestration.kinds import MARKET_KINDS

    market_actors = {kind.actor: cycle.actors[kind.actor] for kind in MARKET_KINDS}
    assert _publish_market(market_actors, before_morning, extra_live_due=lambda *_: False) == 10
    first_batch = cycle.messages("epias")
    assert len(first_batch) == 10
    assert all(actor == "collect_epias" for actor, _ in first_batch)
    dispatched_ids = [pk for _, pk in first_batch]
    assert (
        EpiasCollectionJob.objects.filter(
            pk__in=dispatched_ids, dispatched_at=before_morning
        ).count()
        == 10
    )

    # A second cycle 15 seconds later while those 10 are still in flight sends ZERO duplicates
    # and does not stack another history batch ahead of the morning window.
    assert (
        _publish_market(
            market_actors, before_morning + timedelta(seconds=15), extra_live_due=lambda *_: False
        )
        == 0
    )
    assert cycle.messages("epias") == first_batch

    # If a held projection dispatched at 08:29:30 reaches the worker during morning live work
    # (08:31 Istanbul) while dispatched_at is still active, the worker refuses it and clears
    # dispatched_at without writing a snapshot.
    assert EpiasCollectionJob.objects.get(pk=dispatched_ids[0]).dispatched_at == before_morning
    cycle.now = before_morning + timedelta(minutes=2)
    cycle.deliver("collect_epias", dispatched_ids[0])
    refused = EpiasCollectionJob.objects.get(pk=dispatched_ids[0])
    assert (refused.status, refused.dispatched_at) == ("pending", None)
    assert not EpiasSnapshot.objects.filter(job=refused).exists()

    # At 08:55 Istanbul (05:55 UTC) with an urgent market acquisition due:
    # expire clears stale sent marks, zero new held projections are dispatched, and the single
    # worker draining the real queue in FIFO order yields on every queued held projection before
    # completing the urgent acquisition appended behind them.
    morning_0855 = datetime(2026, 11, 10, 5, 55, tzinfo=UTC)
    cycle.now = morning_0855
    urgent_req = MeterRequirement.objects.create(
        period=yesterday_req.period,
        check_key="nightly:urgent-0855",
        reason="nightly",
        background=False,
        scheduled_for=datetime(2026, 11, 10, 0, 0, tzinfo=TIMEZONE),
        available_at=morning_0855,
        retry_until=datetime(2026, 11, 10, 9, 0, tzinfo=TIMEZONE),
    )

    take_phase(cycle, "metering")
    assert cycle.messages("epias") == [*first_batch, (PRODUCTION_ACTOR, urgent_req.pk)]
    assert (
        EpiasCollectionJob.objects.filter(
            pk__in=dispatched_ids, dispatched_at__isnull=False
        ).count()
        == 0
    )

    # Single worker drains the entire epias queue in real FIFO order without clearing it first.
    monkeypatch.setattr(production_jobs, "get_epias_client", FixtureClient)
    processed = _drain_epias_queue(cycle)
    assert processed == [*first_batch, (PRODUCTION_ACTOR, urgent_req.pk)]
    assert (
        EpiasCollectionJob.objects.filter(
            pk__in=dispatched_ids, status="pending", dispatched_at__isnull=True
        ).count()
        == 10
    )
    assert not EpiasSnapshot.objects.filter(job_id__in=dispatched_ids).exists()
    urgent_req.refresh_from_db()
    assert urgent_req.status == "completed"

    # After morning protection ends (09:15 Istanbul = 06:15 UTC), held history resumes and clears
    # dispatched_at on completion.
    after_morning = datetime(2026, 11, 10, 6, 15, tzinfo=UTC)
    cycle.now = after_morning
    # Finish foreground work so the morning quiet guard lifts.
    for fg in EpiasCollectionJob.objects.filter(
        connection=linked, background=False, status="pending"
    ):
        cycle.deliver("collect_epias", fg.pk)
    MeterRequirement.objects.filter(period__collection=feed, status="pending").update(
        status="superseded"
    )
    MeterCollection.objects.filter(pk=feed.pk).update(state_version=2)
    ScheduleDiscoveryJob.objects.all().delete()
    DirectoryRefresh.objects.all().delete()
    while not cycle.broker.queues["epias"].empty():
        cycle.broker.queues["epias"].get_nowait()
        cycle.broker.queues["epias"].task_done()
    assert _publish_market(market_actors, after_morning, extra_live_due=lambda *_: False) == 10
    resumed = cycle.messages("epias")
    assert len(resumed) == 10
    cycle.deliver("collect_epias", resumed[0][1])
    done = EpiasCollectionJob.objects.get(pk=resumed[0][1])
    assert (done.status, done.dispatched_at) == ("succeeded", None)
    assert EpiasSnapshot.objects.get(job=done).complete


def _drain_epias_queue(cycle: DispatchCycle) -> list[tuple[str, int]]:
    processed: list[tuple[str, int]] = []
    queue = cycle.broker.queues["epias"]
    while not queue.empty():
        message = Message.decode(queue.get_nowait())
        queue.task_done()
        processed.append((message.actor_name, message.args[0]))
        cycle.deliver(message.actor_name, message.args[0])
    return processed


def test_config_change_older_nightly_days_are_background_behind_yesterday_and_yield_in_queue_order(
    monkeypatch: pytest.MonkeyPatch, cycle: DispatchCycle
) -> None:
    from datetime import time
    from decimal import Decimal
    from uuid import uuid4

    from pyracast.epias import EpiasDay, EpiasReading
    from pyracast.metering import period_store
    from pyracast.metering.directory_models import DirectoryRefresh
    from pyracast.metering.models import (
        EpiasSnapshot,
        MeterPeriod,
        MeterRequest,
        MeterSubscription,
        ScheduleDiscoveryJob,
    )
    from pyracast.metering.periods import publish_meter_edition, store_answer
    from pyracast.metering.subscriptions import ensure_subscriptions
    from pyracast.orchestration.dispatcher import _publish_market
    from pyracast.orchestration.kinds import MARKET_KINDS
    from pyracast.plants.models import PlantConfiguration
    from tests.support.meter_periods import seed_activation
    from tests.support.method_issues import enroll

    monkeypatch.setattr(period_store, "store", period_store.PlatformMeterStore())
    # 08:37 Istanbul = 05:37 UTC.
    start_at = datetime(2026, 11, 10, 5, 37, tzinfo=UTC)
    cycle.now = start_at
    today = start_at.astimezone(TIMEZONE).date()
    system, plant = tracking_site(monkeypatch)
    enroll(system, plant, monkeypatch, at=start_at - 100 * DAY, with_feed=False)
    linked = meter(system, plant)
    seed_activation(linked)
    MarketAccount.objects.get_or_create(pk=1)

    endpoint = (
        "https://seffaflik.epias.com.tr/electricity-service/v1/generation/data/realtime-generation"
    )
    feed = MeterCollection.objects.create(
        source_kind="realtime_generation",
        eic=linked.eic,
        provider_plant_id=linked.provider_plant_id,
        opened_at=start_at - 100 * DAY,
    )
    config1 = plant.current_configuration
    assert config1 is not None

    # Seed 83 older days acquired by earlier NIGHTLY requirements (background=False,
    # expired retry_until) already projected onto config1.
    older_days = [today - offset * DAY for offset in range(2, 85)]
    sub = MeterSubscription.objects.create(
        plant=plant,
        connection=linked,
        collection=feed,
        meter_period_start=1,
        source_kind="realtime_generation",
        entry_market_day=today - 90 * DAY,
        entry_floor_day=today - 180 * DAY,
        entered_at=start_at - 90 * DAY,
    )
    for day in older_days:
        acquired_at = datetime.combine(day + DAY, time(1, 0), TIMEZONE)
        expired_deadline = datetime.combine(day + DAY, time(9, 0), TIMEZONE)
        day_start = datetime.combine(day, time.min, TIMEZONE)
        day_end = datetime.combine(day + DAY, time.min, TIMEZONE)
        req_row = MeterRequest.objects.create(
            request_uuid=uuid4(),
            product="realtime_generation",
            market_zone=TIMEZONE.key,
            endpoint=endpoint,
            provider_identifier=feed.provider_plant_id,
            wire_start_day=day,
            wire_end_day=day,
            period_start=day_start.astimezone(UTC),
            period_end=day_end.astimezone(UTC),
            normalization_contract="hour-start-istanbul-v1",
            eic=feed.eic,
            directory_matched_at=acquired_at,
            directory_edition_ref="edition:1",
            requested_at=acquired_at,
        )
        readings = tuple(
            EpiasReading(day_start + timedelta(hours=h), f"{h:02}:00", Decimal("1.5"), None)
            for h in range(24)
        )
        receipt = store_answer(
            req_row.pk,
            uuid4(),
            acquired_at,
            EpiasDay(
                EpiasPlant(feed.provider_plant_id, feed.eic, "", ""),
                day,
                readings,
                acquired_at,
                '{"items": []}',
                endpoint,
                "realtime_generation",
            ),
        )
        assert receipt.edition_id is not None
        pub = publish_meter_edition(receipt.edition_id, receipt.pk, acquired_at)
        period = MeterPeriod.objects.create(
            collection=feed,
            period_start=day,
            period_end=day,
            coverage_state="complete",
            latest_receipt=receipt,
            latest_complete_at=acquired_at,
            latest_checked_at=acquired_at,
            next_generation=2,
        )
        nightly_req = MeterRequirement.objects.create(
            period=period,
            check_key=f"nightly:{(day + DAY).isoformat()}",
            reason="nightly",
            background=False,
            status="completed",
            scheduled_for=datetime.combine(day + DAY, time(0, 0), TIMEZONE),
            available_at=acquired_at,
            retry_until=expired_deadline,
            generation=1,
            receipt=receipt,
            attempt_ended_at=acquired_at,
        )
        old_job = EpiasCollectionJob.objects.create(
            subscription=sub,
            requirement=nightly_req,
            receipt=receipt,
            plant=plant,
            connection=linked,
            connection_revision=linked.revision,
            configuration=config1,
            source_kind="realtime_generation",
            target_date=day,
            scheduled_for=acquired_at,
            available_at=acquired_at,
            status="succeeded",
            background=False,
            retry_until=expired_deadline,
            provider_plant={"id": linked.provider_plant_id, "eic": linked.eic},
        )
        EpiasSnapshot.objects.create(
            job=old_job,
            attempt=1,
            target_date=day,
            connection=linked,
            configuration=config1,
            source_kind="realtime_generation",
            provider_plant=old_job.provider_plant,
            endpoint=endpoint,
            meter_publication=pub,
            collected_at=acquired_at,
            available_at=acquired_at,
            raw_payload={"items": []},
            readings=[
                {
                    "hour": f"{h:02}:00",
                    "period_start": (day_start + timedelta(hours=h)).astimezone(UTC).isoformat(),
                    "period_end": (day_start + timedelta(hours=h + 1)).astimezone(UTC).isoformat(),
                    "total_mwh": "1.5",
                    "sun_mwh": None,
                }
                for h in range(24)
            ],
            content_sha256="a" * 64,
            complete=True,
        )

    # Yesterday is cold and waiting for acquisition.
    yesterday = today - DAY
    yesterday_period = MeterPeriod.objects.create(
        collection=feed, period_start=yesterday, period_end=yesterday
    )
    yesterday_req = MeterRequirement.objects.create(
        period=yesterday_period,
        check_key=f"nightly:{today.isoformat()}",
        reason="nightly",
        background=False,
        status="pending",
        scheduled_for=datetime.combine(today, time(0, 0), TIMEZONE),
        available_at=start_at,
        retry_until=datetime.combine(today, time(9, 0), TIMEZONE),
    )

    # Config change creates config2 and queues 83 older nightly-bought projections + yesterday.
    config2 = PlantConfiguration.objects.create(
        plant=plant,
        region=plant.region,
        binding=config1.binding,
        region_revision=config1.region_revision,
        revision=config1.revision + 1,
        latitude=config1.latitude,
        longitude=config1.longitude,
        timezone=config1.timezone,
        production_start=config1.production_start,
        eic=config1.eic,
        code_run=config1.code_run,
        measurement_basis=config1.measurement_basis,
        created_by=system.admin,
    )
    plant.current_configuration = config2
    plant.save(update_fields=("current_configuration",))
    ensure_subscriptions([linked], start_at)
    assert (
        EpiasCollectionJob.objects.filter(
            connection=linked, configuration=config2, status="pending"
        ).count()
        == 84
    )
    yesterday_job = EpiasCollectionJob.objects.get(
        connection=linked, configuration=config2, requirement=yesterday_req
    )

    # At 08:37:00, metering dispatches ONLY yesterday's acquisition and ZERO of the 83 older
    # nightly-bought projections (they must be classed background despite req.background=False).
    monkeypatch.setattr(production_jobs, "get_epias_client", FixtureClient)
    take_phase(cycle, "metering")
    assert cycle.messages("epias") == [(PRODUCTION_ACTOR, yesterday_req.pk)]

    # Worker drains the real queue in order at 08:37:05 -> yesterday acquisition completes.
    cycle.now = start_at + timedelta(seconds=5)
    assert _drain_epias_queue(cycle) == [(PRODUCTION_ACTOR, yesterday_req.pk)]
    yesterday_req.refresh_from_db()
    assert yesterday_req.status == "completed"

    # At 08:37:30, dispatcher sends ONLY yesterday's projection among collect_epias messages
    # (ahead of all 83 older days with expired deadlines), and worker consumes the real queue
    # in FIFO order to project yesterday before 08:40.
    cycle.now = start_at + timedelta(seconds=30)
    take_phase(cycle, "metering")
    projections = [item for item in cycle.messages("epias") if item[0] == "collect_epias"]
    assert projections == [("collect_epias", yesterday_job.pk)]
    processed_0837 = _drain_epias_queue(cycle)
    assert ("collect_epias", yesterday_job.pk) in processed_0837
    assert EpiasSnapshot.objects.get(job=yesterday_job).complete
    assert (
        EpiasSnapshot.objects.filter(configuration=config2).exclude(job=yesterday_job).count() == 0
    )

    # In a quiet window (08:29:30), those 83 nightly-bought older projections obey the 10-slot
    # background in-flight cap; then at 08:55 WITHOUT clearing the queue, the single worker
    # processes the queue in FIFO order, refuses all 10 queued history projections, and completes
    # an urgent 08:55 acquisition appended behind them.
    before_morning = datetime(2026, 11, 10, 5, 29, 30, tzinfo=UTC)
    cycle.now = before_morning
    EpiasCollectionJob.objects.filter(
        connection=linked, configuration=config2, status="pending"
    ).update(available_at=before_morning)
    MeterRequirement.objects.filter(period__collection=feed, status="pending").update(
        status="superseded"
    )
    MeterCollection.objects.filter(pk=feed.pk).update(state_version=2)
    ScheduleDiscoveryJob.objects.all().delete()
    DirectoryRefresh.objects.all().delete()
    market_actors = {kind.actor: cycle.actors[kind.actor] for kind in MARKET_KINDS}
    assert _publish_market(market_actors, before_morning, extra_live_due=lambda *_: False) == 10
    assert (
        _publish_market(
            market_actors,
            before_morning + timedelta(seconds=15),
            extra_live_due=lambda *_: False,
        )
        == 0
    )
    queued_history = cycle.messages("epias")
    assert len(queued_history) == 10

    # Advance to 08:55 with urgent acquisition due and DO NOT clear the epias queue.
    morning_0855 = datetime(2026, 11, 10, 5, 55, tzinfo=UTC)
    cycle.now = morning_0855
    urgent_req = MeterRequirement.objects.create(
        period=yesterday_period,
        check_key="nightly:urgent-0855-fifo",
        reason="nightly",
        background=False,
        scheduled_for=datetime(2026, 11, 10, 0, 0, tzinfo=TIMEZONE),
        available_at=morning_0855,
        retry_until=datetime(2026, 11, 10, 9, 0, tzinfo=TIMEZONE),
    )
    take_phase(cycle, "metering")
    assert cycle.messages("epias") == [*queued_history, (PRODUCTION_ACTOR, urgent_req.pk)]

    # Single worker drains the real queue in FIFO order without emptying it.
    processed = _drain_epias_queue(cycle)
    assert processed == [*queued_history, (PRODUCTION_ACTOR, urgent_req.pk)]
    urgent_req.refresh_from_db()
    assert urgent_req.status == "completed"
    # Zero older history snapshots were written during 08:55 morning protection.
    assert (
        EpiasSnapshot.objects.filter(configuration=config2).exclude(target_date=yesterday).count()
        == 0
    )


def test_held_correction_inside_forecast_input_window_projects_foreground_before_0840(
    monkeypatch: pytest.MonkeyPatch, cycle: DispatchCycle
) -> None:
    from datetime import time
    from decimal import Decimal
    from uuid import uuid4

    from pyracast.epias import EpiasDay, EpiasReading
    from pyracast.metering import period_store
    from pyracast.metering.models import (
        EpiasSnapshot,
        MeterPeriod,
        MeterPublication,
        MeterReceipt,
        MeterRequest,
        MeterSubscription,
    )
    from pyracast.metering.periods import publish_meter_edition, store_answer
    from pyracast.metering.subscriptions import ensure_subscriptions
    from pyracast.plants.models import PlantMethodFacts
    from tests.support.meter_periods import seed_activation
    from tests.support.method_issues import enroll

    monkeypatch.setattr(period_store, "store", period_store.PlatformMeterStore())
    # 08:37 Istanbul = 05:37 UTC (inside 08:30-09:10 morning protection).
    at_0837 = datetime(2026, 11, 10, 5, 37, tzinfo=UTC)
    cycle.now = at_0837
    today = at_0837.astimezone(TIMEZONE).date()
    system, plant = tracking_site(monkeypatch)
    facts = enroll(system, plant, monkeypatch, at=at_0837 - 60 * DAY, with_feed=False)
    # Forecast input window covers [today - 30d, today]; D-8 and D-10 are inside, D-45 is outside.
    PlantMethodFacts.objects.create(
        latitude=facts.latitude,
        longitude=facts.longitude,
        plant=plant,
        revision=facts.revision + 1,
        altitude_m=facts.altitude_m,
        history_from=today - 30 * DAY,
        recorded_at=at_0837 - 50 * DAY,
        actor=system.admin,
        reason="Narrow forecast history window",
    )
    linked = meter(system, plant)
    seed_activation(linked)
    MarketAccount.objects.get_or_create(pk=1)
    config = plant.current_configuration
    assert config is not None

    endpoint = (
        "https://seffaflik.epias.com.tr/electricity-service/v1/generation/data/realtime-generation"
    )
    feed = MeterCollection.objects.create(
        source_kind="realtime_generation",
        eic=linked.eic,
        provider_plant_id=linked.provider_plant_id,
        opened_at=at_0837 - 60 * DAY,
    )
    sub = MeterSubscription.objects.create(
        plant=plant,
        connection=linked,
        collection=feed,
        meter_period_start=1,
        source_kind="realtime_generation",
        entry_market_day=today - 60 * DAY,
        entry_floor_day=today - 150 * DAY,
        entered_at=at_0837 - 60 * DAY,
    )

    def store_day(day: date, mwh: str, at: datetime) -> tuple[MeterReceipt, MeterPublication]:
        day_start = datetime.combine(day, time.min, TIMEZONE)
        day_end = datetime.combine(day + DAY, time.min, TIMEZONE)
        req_row = MeterRequest.objects.create(
            request_uuid=uuid4(),
            product="realtime_generation",
            market_zone=TIMEZONE.key,
            endpoint=endpoint,
            provider_identifier=feed.provider_plant_id,
            wire_start_day=day,
            wire_end_day=day,
            period_start=day_start.astimezone(UTC),
            period_end=day_end.astimezone(UTC),
            normalization_contract="hour-start-istanbul-v1",
            eic=feed.eic,
            directory_matched_at=at,
            directory_edition_ref="edition:1",
            requested_at=at,
        )
        readings = tuple(
            EpiasReading(day_start + timedelta(hours=h), f"{h:02}:00", Decimal(mwh), None)
            for h in range(24)
        )
        receipt = store_answer(
            req_row.pk,
            uuid4(),
            at,
            EpiasDay(
                EpiasPlant(feed.provider_plant_id, feed.eic, "", ""),
                day,
                readings,
                at,
                '{"items": []}',
                endpoint,
                "realtime_generation",
            ),
        )
        assert receipt.edition_id is not None
        pub = publish_meter_edition(receipt.edition_id, receipt.pk, at)
        return receipt, pub

    d8 = today - 8 * DAY
    d10 = today - 10 * DAY
    d45 = today - 45 * DAY
    for day in (d8, d10, d45):
        t_old = at_0837 - 5 * DAY
        old_receipt, old_pub = store_day(day, "1.0", t_old)
        day_start = datetime.combine(day, time.min, TIMEZONE)
        prior_job = EpiasCollectionJob.objects.create(
            subscription=sub,
            requirement=None,
            receipt=old_receipt,
            plant=plant,
            connection=linked,
            connection_revision=linked.revision,
            configuration=config,
            source_kind="realtime_generation",
            target_date=day,
            scheduled_for=t_old,
            available_at=t_old,
            status="succeeded",
            provider_plant={"id": linked.provider_plant_id, "eic": linked.eic},
        )
        EpiasSnapshot.objects.create(
            job=prior_job,
            attempt=1,
            target_date=day,
            connection=linked,
            configuration=config,
            source_kind="realtime_generation",
            provider_plant=prior_job.provider_plant,
            endpoint=endpoint,
            meter_publication=old_pub,
            collected_at=t_old,
            available_at=t_old,
            raw_payload={"items": []},
            readings=[
                {
                    "hour": f"{h:02}:00",
                    "period_start": (day_start + timedelta(hours=h)).astimezone(UTC).isoformat(),
                    "period_end": (day_start + timedelta(hours=h + 1)).astimezone(UTC).isoformat(),
                    "total_mwh": "1",
                    "sun_mwh": None,
                }
                for h in range(24)
            ],
            content_sha256="b" * 64,
            complete=True,
        )
        # Held replacement: D-8 (in window, changed), D-10 (in window, identical),
        # D-45 (outside window, changed).
        t_new = at_0837 - timedelta(minutes=10)
        new_mwh = "1.0" if day == d10 else "2.5"
        new_receipt, _ = store_day(day, new_mwh, t_new)
        MeterPeriod.objects.create(
            collection=feed,
            period_start=day,
            period_end=day,
            coverage_state="complete",
            latest_receipt=new_receipt,
            latest_complete_at=t_new,
            latest_checked_at=t_new,
        )

    ensure_subscriptions([linked], at_0837)
    d8_job = EpiasCollectionJob.objects.get(connection=linked, target_date=d8, status="pending")
    d10_job = EpiasCollectionJob.objects.get(connection=linked, target_date=d10, status="pending")
    d45_job = EpiasCollectionJob.objects.get(connection=linked, target_date=d45, status="pending")

    # At 08:37 (during morning protection), ONLY D-8 (actionable correction inside meter_window)
    # is dispatched and delivered before 08:40; D-10 (unchanged) and D-45 (outside window) wait.
    from pyracast.orchestration.dispatcher import _publish_market
    from pyracast.orchestration.kinds import MARKET_KINDS

    market_actors = {kind.actor: cycle.actors[kind.actor] for kind in MARKET_KINDS}
    assert _publish_market(market_actors, at_0837) == 1
    assert cycle.messages("epias") == [("collect_epias", d8_job.pk)]
    assert _drain_epias_queue(cycle) == [("collect_epias", d8_job.pk)]
    d8_job.refresh_from_db()
    d10_job.refresh_from_db()
    d45_job.refresh_from_db()
    assert d8_job.status == "succeeded"
    assert EpiasSnapshot.objects.get(job=d8_job).readings[0]["total_mwh"] == "2.5"
    assert (d10_job.status, d45_job.status) == ("pending", "pending")


def _settlement_month_rows(
    start_day: date,
    end_day: date,
    provider_id: int,
    default_mwh: float,
    *,
    overrides: dict[date, float] | None = None,
    missing: set[tuple[date, int]] | None = None,
) -> list[dict[str, object]]:
    day_values = overrides or {}
    omitted = missing or set()
    rows: list[dict[str, object]] = []
    cur = start_day
    while cur <= end_day:
        val = day_values.get(cur, default_mwh)
        for hour in range(24):
            if (cur, hour) in omitted:
                continue
            stamp = datetime.combine(cur, datetime.min.time(), TIMEZONE).replace(hour=hour)
            rows.append(
                {
                    "date": stamp.isoformat(),
                    "hour": hour,
                    "powerplantId": provider_id,
                    "total": val,
                }
            )
        cur += DAY
    return rows


def _install_paginated_epias(
    monkeypatch: pytest.MonkeyPatch,
    cycle: DispatchCycle,
    batches: list[list[dict[str, object]]],
) -> None:
    import json
    from datetime import tzinfo
    from typing import Self

    from pyracast.epias import AUTH_URL, EpiasClient
    from tests.support.epias import PASSWORD, TICKET, USERNAME

    class CycleDateTime(datetime):
        @classmethod
        def now(cls, tz: tzinfo | None = None) -> Self:
            return cls.fromtimestamp(cycle.now.timestamp(), tz)

    monkeypatch.setattr("pyracast.epias.datetime", CycleDateTime)
    monotonic = SimpleNamespace(monotonic=lambda: (cycle.now - NOW).total_seconds())
    monkeypatch.setattr("pyracast.epias.time", monotonic)
    monkeypatch.setattr("pyracast.outbound.time", monotonic)
    queue = list(batches)
    active: list[dict[str, object]] | None = None

    def handle(request: httpx.Request) -> httpx.Response:
        nonlocal active
        if str(request.url) == AUTH_URL:
            return httpx.Response(201, text=TICKET)
        path = request.url.path.rsplit("/", 1)[1]
        if path == "power-plant-list-by-organization-id":
            return httpx.Response(200, json={"items": []})
        body = json.loads(request.content)
        page = body["page"]
        number = int(page["number"])
        size = int(page["size"])
        if number == 1:
            active = queue.pop(0)
        assert active is not None
        first = (number - 1) * size
        chunk = active[first : first + size]
        return httpx.Response(
            200,
            json={"items": chunk, "page": {"number": number, "size": size, "total": len(active)}},
        )

    client = EpiasClient(
        httpx.Client(transport=httpx.MockTransport(handle)), username=USERNAME, password=PASSWORD
    )
    monkeypatch.setattr(production_jobs, "get_epias_client", lambda: client)
    monkeypatch.setattr("pyracast.metering.client._cached_client", lambda: client)


def test_complete_settlement_correction_in_incomplete_month_runs_before_0840(
    monkeypatch: pytest.MonkeyPatch, cycle: DispatchCycle
) -> None:
    from pyracast.irradiance import local_day_bounds
    from pyracast.metering import period_store
    from pyracast.metering.jobs import run_epias_job
    from pyracast.metering.models import MeterSubscription
    from pyracast.metering.requirements import schedule_night
    from pyracast.orchestration.dispatcher import _publish_market
    from pyracast.orchestration.kinds import MARKET_KINDS
    from pyracast.plants.measurements import select_plant_meter
    from pyracast.plants.models import PlantMethodFacts
    from tests.support.metering_settlement import SettlementClient

    monkeypatch.setattr(period_store, "store", period_store.PlatformMeterStore())
    # 08:37 Istanbul on 2026-11-10 (inside 08:30-09:10 morning protection).
    at_0837 = datetime(2026, 11, 10, 5, 37, tzinfo=UTC)
    today = at_0837.astimezone(TIMEZONE).date()
    cycle.now = NOW
    system, plant = tracking_site(monkeypatch)
    facts = enroll(system, plant, monkeypatch, at=at_0837 - 60 * DAY, with_feed=False)
    # Forecast input window covers [2026-10-11, 2026-11-10]: 2026-10-01/02 are outside,
    # while 2026-10-31 (D-10) and 2026-10-29 (D-12) are inside.
    PlantMethodFacts.objects.create(
        latitude=facts.latitude,
        longitude=facts.longitude,
        plant=plant,
        revision=facts.revision + 1,
        altitude_m=facts.altitude_m,
        history_from=today - 30 * DAY,
        recorded_at=at_0837 - 50 * DAY,
        actor=system.admin,
        reason="Window starting mid-October",
    )
    linked = connect(plant, system.admin, SettlementClient())
    st_sub = MeterSubscription.objects.get(connection=linked, source_kind="settlement_injection")
    rt_sub = MeterSubscription.objects.get(connection=linked, source_kind="realtime_generation")
    st_feed = st_sub.collection
    rt_feed = rt_sub.collection

    month_start = date(2026, 10, 1)
    month_end = date(2026, 10, 31)
    d_in_change = date(2026, 10, 31)
    d_in_same = date(2026, 10, 29)
    d_out_change = date(2026, 10, 2)
    missing_day1_h0 = {(month_start, 0)}

    # Acquire & project October edition 1 (missing day 1 hour 00:00 -> period_complete=False).
    t1 = NOW + timedelta(minutes=10)
    cycle.now = t1
    oct_period = MeterPeriod.objects.get(
        collection=st_feed, period_start=month_start, period_end=month_end
    )
    req1 = MeterRequirement.objects.get(period=oct_period, status="pending")
    _install_paginated_epias(
        monkeypatch,
        cycle,
        [
            _settlement_month_rows(
                month_start, month_end, st_feed.provider_plant_id, 1.0, missing=missing_day1_h0
            )
        ],
    )
    production_jobs.acquire_meter_period(req1.pk, now=t1, admit=lambda *_: True)
    req1.refresh_from_db()
    assert req1.receipt is not None
    assert req1.receipt.edition is not None
    assert not req1.receipt.edition.period_complete
    job1 = EpiasCollectionJob.objects.get(connection=linked, requirement=req1)
    run_epias_job(job1.pk, now=t1)
    assert EpiasSnapshot.objects.get(job=job1, target_date=d_in_change).complete

    # Nightly run for 2026-11-10 (03:05 Istanbul): acquire yesterday's realtime and October ed 2.
    t2 = datetime(2026, 11, 10, 0, 5, tzinfo=UTC)
    cycle.now = t2
    schedule_night(rt_feed.pk, t2)
    schedule_night(st_feed.pk, t2)
    yesterday = today - DAY
    rt_yday_req = MeterRequirement.objects.get(
        period__collection=rt_feed, period__period_start=yesterday, status="pending"
    )
    req2 = MeterRequirement.objects.get(period=oct_period, status="pending")
    rt_yday_rows: list[dict[str, object]] = [
        {
            "date": datetime.combine(yesterday, datetime.min.time(), TIMEZONE)
            .replace(hour=h)
            .isoformat(),
            "hour": f"{h:02}:00",
            "total": 1.0,
        }
        for h in range(24)
    ]
    ed2_rows = _settlement_month_rows(
        month_start,
        month_end,
        st_feed.provider_plant_id,
        1.0,
        overrides={d_in_change: 2.5},
        missing=missing_day1_h0,
    )
    _install_paginated_epias(monkeypatch, cycle, [rt_yday_rows, ed2_rows])
    production_jobs.acquire_meter_period(rt_yday_req.pk, now=t2, admit=lambda *_: True)
    rt_yday_job = EpiasCollectionJob.objects.get(connection=linked, requirement=rt_yday_req)
    assert run_epias_job(rt_yday_job.pk, now=t2)
    production_jobs.acquire_meter_period(req2.pk, now=t2, admit=lambda *_: True)
    req2.refresh_from_db()
    assert req2.receipt is not None
    assert req2.receipt.edition is not None
    assert not req2.receipt.edition.period_complete
    job2 = EpiasCollectionJob.objects.get(connection=linked, requirement=req2)
    assert job2.status == "pending"

    # At 08:37 Istanbul (morning protection), edition 2 must project foreground despite
    # period_complete=False because d_in_change is complete and changed inside meter_window.
    cycle.now = at_0837
    market_actors = {kind.actor: cycle.actors[kind.actor] for kind in MARKET_KINDS}
    _publish_market(market_actors, at_0837)
    projections = [item for item in cycle.messages("epias") if item[0] == "collect_epias"]
    assert projections == [("collect_epias", job2.pk)]
    _drain_epias_queue(cycle)
    job2.refresh_from_db()
    assert job2.status == "awaiting_publication"
    d_start, d_end = local_day_bounds(d_in_change, TIMEZONE.key)
    same_start, same_end = local_day_bounds(d_in_same, TIMEZONE.key)
    rows_chg, dropped_chg = select_plant_meter(
        plant, d_start, d_end, at_0837 + timedelta(minutes=1)
    )
    rows_same, dropped_same = select_plant_meter(
        plant, same_start, same_end, at_0837 + timedelta(minutes=1)
    )
    assert (dropped_chg, dropped_same) == (0, 0)
    assert len(rows_chg) == 24
    assert all(r.energy_mwh == pytest.approx(2.5) for r in rows_chg)
    assert len(rows_same) == 24
    assert all(r.energy_mwh == pytest.approx(1.0) for r in rows_same)

    # Control: next night's edition 3 differing ONLY on out-of-window d_out_change stays background.
    t3 = datetime(2026, 11, 11, 0, 5, tzinfo=UTC)
    cycle.now = t3
    schedule_night(rt_feed.pk, t3)
    schedule_night(st_feed.pk, t3)
    rt_next_yday_req = MeterRequirement.objects.get(
        period__collection=rt_feed, period__period_start=today, status="pending"
    )
    req3 = MeterRequirement.objects.get(period=oct_period, status="pending")
    rt_next_rows: list[dict[str, object]] = [
        {
            "date": datetime.combine(today, datetime.min.time(), TIMEZONE)
            .replace(hour=h)
            .isoformat(),
            "hour": f"{h:02}:00",
            "total": 1.0,
        }
        for h in range(24)
    ]
    ed3_rows = _settlement_month_rows(
        month_start,
        month_end,
        st_feed.provider_plant_id,
        1.0,
        overrides={d_in_change: 2.5, d_out_change: 9.0},
        missing=missing_day1_h0,
    )
    _install_paginated_epias(monkeypatch, cycle, [rt_next_rows, ed3_rows])
    production_jobs.acquire_meter_period(rt_next_yday_req.pk, now=t3, admit=lambda *_: True)
    rt_next_job = EpiasCollectionJob.objects.get(connection=linked, requirement=rt_next_yday_req)
    assert run_epias_job(rt_next_job.pk, now=t3)
    production_jobs.acquire_meter_period(req3.pk, now=t3, admit=lambda *_: True)
    job3 = EpiasCollectionJob.objects.get(connection=linked, requirement=req3)
    assert job3.status == "pending"

    next_0837 = at_0837 + DAY
    cycle.now = next_0837
    _publish_market(market_actors, next_0837)
    next_projections = [item for item in cycle.messages("epias") if item[0] == "collect_epias"]
    assert ("collect_epias", job3.pk) not in next_projections
    job3.refresh_from_db()
    assert job3.status == "pending"


def test_settlement_restores_precedence_across_configurations_before_0840(
    monkeypatch: pytest.MonkeyPatch, cycle: DispatchCycle
) -> None:
    from pyracast.irradiance import local_day_bounds
    from pyracast.metering import period_store
    from pyracast.metering.jobs import run_epias_job
    from pyracast.metering.models import MeterSubscription
    from pyracast.metering.requirements import schedule_night
    from pyracast.orchestration.dispatcher import _publish_market
    from pyracast.orchestration.kinds import MARKET_KINDS
    from pyracast.plants.measurements import select_plant_meter
    from pyracast.plants.models import PlantMethodFacts
    from pyracast.plants.parameters import PlantParameters
    from tests.support.metering_settlement import SettlementClient

    monkeypatch.setattr(period_store, "store", period_store.PlatformMeterStore())
    # 08:37 Istanbul on 2026-12-02: November 2026 is a completed settlement month and
    # target_day = 2026-11-30 is inside the forecast input window (and D-2, not yesterday).
    at_0837 = datetime(2026, 12, 2, 5, 37, tzinfo=UTC)
    today = at_0837.astimezone(TIMEZONE).date()
    cycle.now = NOW
    system, plant = tracking_site(monkeypatch, label="override-plant")
    ctrl_system, ctrl_plant = tracking_site(monkeypatch, label="control-plant")
    for site_sys, site_plant in ((system, plant), (ctrl_system, ctrl_plant)):
        facts = enroll(site_sys, site_plant, monkeypatch, at=NOW - 10 * DAY, with_feed=False)
        PlantMethodFacts.objects.create(
            latitude=facts.latitude,
            longitude=facts.longitude,
            plant=site_plant,
            revision=facts.revision + 1,
            altitude_m=facts.altitude_m,
            history_from=today - 30 * DAY,
            recorded_at=NOW - 5 * DAY,
            actor=site_sys.admin,
            reason="Window covering November settlement",
        )
    linked = connect(plant, system.admin, SettlementClient())
    ctrl_linked = connect(ctrl_plant, ctrl_system.admin, SettlementClient())
    st_sub = MeterSubscription.objects.get(connection=linked, source_kind="settlement_injection")
    rt_sub = MeterSubscription.objects.get(connection=linked, source_kind="realtime_generation")
    st_feed = st_sub.collection
    rt_feed = rt_sub.collection

    month_start = date(2026, 11, 1)
    month_end = date(2026, 11, 30)
    target_day = date(2026, 11, 30)
    yesterday = today - DAY

    # Night of 2026-12-01 (03:05 Istanbul): target_day (2026-11-30) is yesterday's realtime (#1)
    # and November 2026 is the newest completed settlement month. Acquire & project both onto C1.
    t1 = datetime(2026, 12, 1, 0, 5, tzinfo=UTC)
    cycle.now = t1
    schedule_night(rt_feed.pk, t1)
    schedule_night(st_feed.pk, t1)
    rt_day_req = MeterRequirement.objects.get(
        period__collection=rt_feed, period__period_start=target_day, status="pending"
    )
    st_nov_req = MeterRequirement.objects.get(
        period__collection=st_feed, period__period_start=month_start, status="pending"
    )
    rt_day_rows: list[dict[str, object]] = [
        {
            "date": datetime.combine(target_day, datetime.min.time(), TIMEZONE)
            .replace(hour=h)
            .isoformat(),
            "hour": f"{h:02}:00",
            "total": 2.0,
        }
        for h in range(24)
    ]
    st_nov_rows = _settlement_month_rows(month_start, month_end, st_feed.provider_plant_id, 2.5)
    _install_paginated_epias(monkeypatch, cycle, [rt_day_rows, st_nov_rows])
    production_jobs.acquire_meter_period(rt_day_req.pk, now=t1, admit=lambda *_: True)
    rt_day_req.refresh_from_db()
    assert rt_day_req.status == "completed"
    # Complete settlement on the same night once yesterday realtime is done.
    production_jobs.acquire_meter_period(st_nov_req.pk, now=t1, admit=lambda *_: True)
    st_nov_req.refresh_from_db()
    assert st_nov_req.status == "completed"
    t1_proj = t1 + timedelta(seconds=5)
    cycle.now = t1_proj
    for conn in (linked, ctrl_linked):
        for req in (rt_day_req, st_nov_req):
            job = EpiasCollectionJob.objects.get(connection=conn, requirement=req)
            assert run_epias_job(job.pk, now=t1_proj)

    d_start, d_end = local_day_bounds(target_day, TIMEZONE.key)
    c1_rows, _ = select_plant_meter(plant, d_start, d_end, t1_proj + timedelta(minutes=1))
    assert len(c1_rows) == 24
    assert all(r.energy_mwh == pytest.approx(2.5) for r in c1_rows)

    # Night of 2026-12-02 (03:05 Istanbul): acquire yesterday (2026-12-01) so yesterday is done.
    t2 = datetime(2026, 12, 2, 0, 5, tzinfo=UTC)
    cycle.now = t2
    schedule_night(rt_feed.pk, t2)
    rt_yday_req = MeterRequirement.objects.get(
        period__collection=rt_feed, period__period_start=yesterday, status="pending"
    )
    rt_yday_rows: list[dict[str, object]] = [
        {
            "date": datetime.combine(yesterday, datetime.min.time(), TIMEZONE)
            .replace(hour=h)
            .isoformat(),
            "hour": f"{h:02}:00",
            "total": 1.0,
        }
        for h in range(24)
    ]
    _install_paginated_epias(monkeypatch, cycle, [rt_yday_rows])
    production_jobs.acquire_meter_period(rt_yday_req.pk, now=t2, admit=lambda *_: True)
    rt_yday_req.refresh_from_db()
    assert rt_yday_req.status == "completed"

    # Revise both plants through real product transitions (C1 -> C2, same code_run, NET_EXPORT)
    # at 07:00 Istanbul before morning protection.
    t_rev = datetime(2026, 12, 2, 4, 0, tzinfo=UTC)
    cycle.now = t_rev
    for site_sys, site_plant in ((system, plant), (ctrl_system, ctrl_plant)):
        site_plant.refresh_from_db()
        current_cfg = site_plant.current_configuration
        assert current_cfg is not None
        params = PlantParameters.of(site_plant.name, current_cfg)
        revise_plant(
            WorkspaceMember(site_sys.member),
            site_sys.tenant.pk,
            site_sys.region.pk,
            site_plant.pk,
            PlantParameters(
                name=params.name,
                production_start=params.production_start - DAY,
                measurement_basis=params.measurement_basis,
            ),
            expected_revision=site_plant.parameters_revision,
        )
        site_plant.refresh_from_db()
        assert site_plant.current_configuration is not None
        assert site_plant.current_configuration.revision == current_cfg.revision + 1
        assert site_plant.current_configuration.code_run == current_cfg.code_run

    # Project yesterday realtime on C2 for both plants so yesterday is not pending at 08:37;
    # project target_day realtime (2.0 MWh) onto C2 ONLY for `plant` (not `ctrl_plant`),
    # leaving November settlement (same pub1) pending on C2 for both plants.
    t_rt_c2 = t_rev + timedelta(minutes=5)
    cycle.now = t_rt_c2
    for conn, site_plant in ((linked, plant), (ctrl_linked, ctrl_plant)):
        yday_c2 = EpiasCollectionJob.objects.get(
            connection=conn,
            configuration=site_plant.current_configuration,
            requirement=rt_yday_req,
        )
        assert run_epias_job(yday_c2.pk, now=t_rt_c2)
    rt_day_c2 = EpiasCollectionJob.objects.get(
        connection=linked,
        configuration=plant.current_configuration,
        requirement=rt_day_req,
    )
    assert run_epias_job(rt_day_c2.pk, now=t_rt_c2)
    st_nov_c2 = EpiasCollectionJob.objects.get(
        connection=linked,
        configuration=plant.current_configuration,
        requirement=st_nov_req,
    )
    ctrl_st_nov_c2 = EpiasCollectionJob.objects.get(
        connection=ctrl_linked,
        configuration=ctrl_plant.current_configuration,
        requirement=st_nov_req,
    )
    assert (st_nov_c2.status, ctrl_st_nov_c2.status) == ("pending", "pending")

    # Prove select_plant_meter currently returns provisional 2.0 MWh on `plant`
    # while `ctrl_plant` still reads settled 2.5 MWh from C1.
    provisional_rows, _ = select_plant_meter(plant, d_start, d_end, t_rt_c2 + timedelta(minutes=1))
    assert len(provisional_rows) == 24
    assert all(r.energy_mwh == pytest.approx(2.0) for r in provisional_rows)
    ctrl_rows, _ = select_plant_meter(ctrl_plant, d_start, d_end, t_rt_c2 + timedelta(minutes=1))
    assert len(ctrl_rows) == 24
    assert all(r.energy_mwh == pytest.approx(2.5) for r in ctrl_rows)

    # At 08:37 Istanbul (morning protection), `plant`'s settlement job runs foreground before 08:40
    # and restores 2.5 MWh on C2, while `ctrl_plant`'s unchanged settlement copy stays background.
    cycle.now = at_0837
    market_actors = {kind.actor: cycle.actors[kind.actor] for kind in MARKET_KINDS}
    _publish_market(market_actors, at_0837)
    projections = [item for item in cycle.messages("epias") if item[0] == "collect_epias"]
    assert ("collect_epias", st_nov_c2.pk) in projections
    assert ("collect_epias", ctrl_st_nov_c2.pk) not in projections
    _drain_epias_queue(cycle)
    st_nov_c2.refresh_from_db()
    ctrl_st_nov_c2.refresh_from_db()
    assert st_nov_c2.status == "succeeded"
    assert ctrl_st_nov_c2.status == "pending"
    restored_rows, dropped = select_plant_meter(
        plant, d_start, d_end, at_0837 + timedelta(minutes=1)
    )
    assert dropped == 0
    assert len(restored_rows) == 24
    assert all(r.energy_mwh == pytest.approx(2.5) for r in restored_rows)


def test_projection_priority_matches_reader_provider_selection_across_code_runs(
    monkeypatch: pytest.MonkeyPatch, cycle: DispatchCycle
) -> None:
    from pyracast.irradiance import local_day_bounds
    from pyracast.metering import period_store
    from pyracast.metering.jobs import run_epias_job
    from pyracast.metering.models import MeterSubscription
    from pyracast.metering.requirements import schedule_night
    from pyracast.method_forecasts.projection_priority import projection_priorities
    from pyracast.plants.measurements import (
        meter_configurations_at,
        select_configuration_meter,
        select_configuration_provider_hours,
    )
    from pyracast.plants.models import MeasurementBasis, PlantMethodFacts
    from pyracast.plants.parameters import PlantParameters
    from tests.support.meter_periods import OTHER_CODE, Meter, attach
    from tests.support.metering_settlement import SettlementClient

    monkeypatch.setattr(period_store, "store", period_store.PlatformMeterStore())
    at_0837 = datetime(2026, 12, 2, 5, 37, tzinfo=UTC)
    today = at_0837.astimezone(TIMEZONE).date()
    cycle.now = NOW
    system, plant = tracking_site(monkeypatch, label="code-run-parity")
    facts = enroll(system, plant, monkeypatch, at=NOW - 10 * DAY, with_feed=False)
    PlantMethodFacts.objects.create(
        latitude=facts.latitude,
        longitude=facts.longitude,
        plant=plant,
        revision=facts.revision + 1,
        altitude_m=facts.altitude_m,
        history_from=today - 30 * DAY,
        recorded_at=NOW - 5 * DAY,
        actor=system.admin,
        reason="Window covering November settlement across code runs",
    )

    # Code run 1: connect first meter and project provisional realtime (1.5 MWh) onto C1 on Nov 8.
    link1 = connect(plant, system.admin, SettlementClient())
    plant.refresh_from_db()
    c1 = plant.current_configuration
    assert c1 is not None
    assert c1.code_run == 1
    rt_sub_1 = MeterSubscription.objects.get(connection=link1, source_kind="realtime_generation")
    c1_day = date(2026, 11, 9)
    target_day = date(2026, 11, 30)
    month_start = date(2026, 11, 1)
    month_end = date(2026, 11, 30)
    c1_start, c1_end = local_day_bounds(c1_day, TIMEZONE.key)
    d_start, d_end = local_day_bounds(target_day, TIMEZONE.key)

    t1 = datetime(2026, 11, 10, 0, 5, tzinfo=UTC)
    cycle.now = t1
    schedule_night(rt_sub_1.collection_id, t1)
    rt1_req = MeterRequirement.objects.get(
        period__collection=rt_sub_1.collection, period__period_start=c1_day, status="pending"
    )
    rt1_rows: list[dict[str, object]] = [
        {
            "date": datetime.combine(c1_day, datetime.min.time(), TIMEZONE)
            .replace(hour=h)
            .isoformat(),
            "hour": f"{h:02}:00",
            "total": 1.5,
        }
        for h in range(24)
    ]
    _install_paginated_epias(monkeypatch, cycle, [rt1_rows])
    production_jobs.acquire_meter_period(rt1_req.pk, now=t1, admit=lambda *_: True)
    t1_proj = t1 + timedelta(seconds=5)
    cycle.now = t1_proj
    rt1_job = EpiasCollectionJob.objects.get(connection=link1, requirement=rt1_req)
    assert run_epias_job(rt1_job.pk, now=t1_proj)

    # Switch to code run 2 (new EIC/IDs) on Nov 25: C1 (code_run=1) stays in plant history.
    t_switch = datetime(2026, 11, 25, 1, 0, tzinfo=UTC)
    cycle.now = t_switch
    link2 = attach(
        monkeypatch,
        plant,
        system.admin,
        t_switch,
        Meter(realtime=8801, settlement=8802, code=OTHER_CODE),
    )
    plant.refresh_from_db()
    c2 = plant.current_configuration
    assert c2 is not None
    assert c2.code_run == 2
    assert c2.revision == c1.revision + 1
    rt_sub_2 = MeterSubscription.objects.get(
        connection=link2, source_kind="realtime_generation", active=True
    )
    st_sub_2 = MeterSubscription.objects.get(
        connection=link2, source_kind="settlement_injection", active=True
    )

    # Night of Dec 1: acquire target_day realtime and November settlement in code run 2.
    t2 = datetime(2026, 12, 1, 0, 5, tzinfo=UTC)
    cycle.now = t2
    schedule_night(rt_sub_2.collection_id, t2)
    schedule_night(st_sub_2.collection_id, t2)
    rt2_req = MeterRequirement.objects.get(
        period__collection=rt_sub_2.collection, period__period_start=target_day, status="pending"
    )
    st2_req = MeterRequirement.objects.get(
        period__collection=st_sub_2.collection, period__period_start=month_start, status="pending"
    )
    rt2_rows: list[dict[str, object]] = [
        {
            "date": datetime.combine(target_day, datetime.min.time(), TIMEZONE)
            .replace(hour=h)
            .isoformat(),
            "hour": f"{h:02}:00",
            "total": 2.0,
        }
        for h in range(24)
    ]
    st2_rows = _settlement_month_rows(month_start, month_end, 8802, 2.5)
    _install_paginated_epias(monkeypatch, cycle, [rt2_rows, st2_rows])
    production_jobs.acquire_meter_period(rt2_req.pk, now=t2, admit=lambda *_: True)
    production_jobs.acquire_meter_period(st2_req.pk, now=t2, admit=lambda *_: True)

    # Before any projection in code run 2 (on Dec 2, so November does not include yesterday),
    # C1's earlier code run (Nov 9) is excluded by both reader and classifier.
    t2_check = datetime(2026, 12, 2, 3, 0, tzinfo=UTC)
    cycle.now = t2_check
    configs_t2 = meter_configurations_at(plant, t2_check)
    assert [cfg.code_run for cfg in configs_t2] == [1, 2]
    reader_c1_day, _ = select_configuration_meter(configs_t2, c1_start, c1_end, t2_check)
    provider_c1_day = select_configuration_provider_hours(configs_t2, c1_start, c1_end, t2_check)
    assert reader_c1_day == provider_c1_day == []
    reader_t2, _ = select_configuration_meter(configs_t2, d_start, d_end, t2_check)
    provider_t2 = select_configuration_provider_hours(configs_t2, d_start, d_end, t2_check)
    assert reader_t2 == provider_t2 == []
    st2_job_c2 = EpiasCollectionJob.objects.select_related(
        "subscription__collection", "connection", "configuration", "plant__region", "requirement"
    ).get(connection=link2, configuration=c2, requirement=st2_req)
    assert not projection_priorities([st2_job_c2], t2_check)[st2_job_c2.pk].foreground

    # Project settlement (2.5 MWh) on C2, revise to C3 (code run 2), project realtime on C3.
    assert run_epias_job(st2_job_c2.pk, now=t2_check)
    t_rev = datetime(2026, 12, 2, 4, 0, tzinfo=UTC)
    cycle.now = t_rev
    plant.refresh_from_db()
    params = PlantParameters.of(plant.name, c2)
    revise_plant(
        WorkspaceMember(system.member),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        PlantParameters(
            name=params.name,
            production_start=params.production_start - DAY,
            measurement_basis=MeasurementBasis.NET_EXPORT,
        ),
        expected_revision=plant.parameters_revision,
    )
    plant.refresh_from_db()
    c3 = plant.current_configuration
    assert c3 is not None
    assert c3.code_run == 2
    t_rt_c3 = t_rev + timedelta(minutes=5)
    cycle.now = t_rt_c3
    rt2_job_c3 = EpiasCollectionJob.objects.get(
        connection=link2, configuration=c3, requirement=rt2_req
    )
    assert run_epias_job(rt2_job_c3.pk, now=t_rt_c3)

    # With [C1(code_run=1), C2(code_run=2), C3(code_run=2)], reader and provider selection match,
    # and the classifier promotes C3's settlement job foreground.
    configs_t3 = meter_configurations_at(plant, at_0837)
    assert [cfg.code_run for cfg in configs_t3] == [1, 2, 2]
    reader_t3, _ = select_configuration_meter(configs_t3, d_start, d_end, at_0837)
    provider_t3 = select_configuration_provider_hours(configs_t3, d_start, d_end, at_0837)
    assert [(r.starts_at, r.source, r.energy_mwh) for r in provider_t3] == [
        (r.starts_at, r.source, r.energy_mwh) for r in reader_t3
    ]
    assert all(
        r.source == "realtime_generation" and r.energy_mwh == pytest.approx(2.0)
        for r in provider_t3
    )
    st2_job_c3 = EpiasCollectionJob.objects.select_related(
        "subscription__collection", "connection", "configuration", "plant__region", "requirement"
    ).get(connection=link2, configuration=c3, requirement=st2_req)
    assert projection_priorities([st2_job_c3], at_0837)[st2_job_c3.pk].foreground
    assert select_configuration_provider_hours([], d_start, d_end, at_0837) == []


def test_projection_dispatch_marks_each_sent_message_and_clears_on_failure_contention_or_supersede(
    monkeypatch: pytest.MonkeyPatch, cycle: DispatchCycle
) -> None:
    from psycopg.errors import LockNotAvailable

    from pyracast.metering import jobs as metering_jobs
    from pyracast.metering.directory_models import DirectoryRefresh
    from pyracast.metering.models import ScheduleDiscoveryJob
    from pyracast.orchestration.dispatcher import _publish_market
    from pyracast.orchestration.kinds import MARKET_KINDS

    before_morning = datetime(2026, 11, 10, 5, 29, 30, tzinfo=UTC)
    cycle.now = before_morning
    _plant, linked, feed, _yesterday_req = _seed_held_history_and_missing_yesterday(
        monkeypatch, now=before_morning, held_days=3
    )
    MeterRequirement.objects.filter(period__collection=feed).update(status="superseded")
    EpiasCollectionJob.objects.filter(connection=linked, requirement__isnull=False).update(
        status="superseded"
    )
    ScheduleDiscoveryJob.objects.all().delete()
    DirectoryRefresh.objects.all().delete()

    three = list(
        EpiasCollectionJob.objects.filter(connection=linked, status="pending").order_by(
            "available_at", "pk"
        )
    )
    assert len(three) == 3

    # 1. Broker failure on message 2 leaves message 1 marked, clears message 2, and never marks 3.
    market_actors = {kind.actor: cycle.actors[kind.actor] for kind in MARKET_KINDS}
    original_send = market_actors["collect_epias"].send
    attempts = 0

    def fail_second(job_id: int) -> object:
        nonlocal attempts
        attempts += 1
        if attempts == 2:
            raise RuntimeError("broker down")
        return original_send(job_id)

    monkeypatch.setattr(market_actors["collect_epias"], "send", fail_second)
    with pytest.raises(RuntimeError, match="broker down"):
        _publish_market(market_actors, before_morning, extra_live_due=lambda *_: False)
    marks = list(
        EpiasCollectionJob.objects.filter(pk__in=[j.pk for j in three])
        .order_by("available_at", "pk")
        .values_list("pk", "dispatched_at")
    )
    assert marks == [
        (three[0].pk, before_morning),
        (three[1].pk, None),
        (three[2].pk, None),
    ]

    # 2. Claim-lock timeout clears the job's own dispatch mark immediately without blocking for 5m.
    from django.db import OperationalError

    def lock_timeout(_job_id: int) -> EpiasCollectionJob | None:
        err = OperationalError("lock timeout")
        err.__cause__ = LockNotAvailable("lock not available")
        raise err

    with monkeypatch.context() as lock_patch:
        lock_patch.setattr(metering_jobs, "_locked_job", lock_timeout)
        assert not metering_jobs.run_epias_job(three[0].pk, now=before_morning)
    three[0].refresh_from_db()
    assert three[0].dispatched_at is None

    # Conditional release never clears a newer dispatch stamp; already-reserved jobs are skipped.
    newer = before_morning + timedelta(seconds=30)
    EpiasCollectionJob.objects.filter(pk=three[0].pk).update(dispatched_at=newer)
    metering_jobs.release_epias_dispatch(three[0].pk, before_morning)
    three[0].refresh_from_db()
    assert three[0].dispatched_at == newer
    assert not metering_jobs.reserve_epias_dispatch(three[0].pk, before_morning)
    with monkeypatch.context() as skip_patch:
        skip_patch.setattr(
            "pyracast.orchestration.dispatcher.reserve_epias_dispatch", lambda *_: False
        )
        skip_patch.setattr(market_actors["collect_epias"], "send", original_send)
        assert _publish_market(market_actors, before_morning, extra_live_due=lambda *_: False) == 0

    # Deferred availability and unanswered requirements also clear stale dispatch marks on claim.
    EpiasCollectionJob.objects.filter(pk=three[0].pk).update(
        available_at=before_morning + timedelta(minutes=1), dispatched_at=before_morning
    )
    assert metering_jobs.claim_epias_job(three[0].pk, before_morning) is None
    three[0].refresh_from_db()
    assert three[0].dispatched_at is None
    pending_req = MeterRequirement.objects.filter(period__collection=feed).first()
    assert pending_req is not None
    MeterRequirement.objects.filter(pk=pending_req.pk).update(status="pending")
    req_job = EpiasCollectionJob.objects.get(connection=linked, requirement=pending_req)
    EpiasCollectionJob.objects.filter(pk=req_job.pk).update(
        status="pending", available_at=before_morning, dispatched_at=before_morning
    )
    assert metering_jobs.claim_epias_job(req_job.pk, before_morning) is None
    req_job.refresh_from_db()
    assert req_job.dispatched_at is None
    EpiasCollectionJob.objects.filter(pk=req_job.pk).update(status="superseded")
    MeterRequirement.objects.filter(pk=pending_req.pk).update(status="superseded")
    EpiasCollectionJob.objects.filter(pk=three[0].pk).update(available_at=before_morning)

    # 3. Superseded rows carry no dispatch mark across both supersede helpers.
    EpiasCollectionJob.objects.filter(pk__in=[three[1].pk, three[2].pk]).update(
        dispatched_at=before_morning
    )
    EpiasCollectionJob.supersede_configuration(three[1].configuration_id)
    assert (
        EpiasCollectionJob.objects.filter(
            pk__in=[three[1].pk, three[2].pk],
            status="superseded",
            dispatched_at__isnull=True,
        ).count()
        == 2
    )
    EpiasCollectionJob.objects.filter(pk=three[0].pk).update(
        status="pending", dispatched_at=before_morning
    )
    linked.supersede_open_jobs()
    three[0].refresh_from_db()
    assert (three[0].status, three[0].dispatched_at) == ("superseded", None)


def test_projection_priority_covers_settlement_dominance_withdrawals_completeness_and_legacy_store(
    monkeypatch: pytest.MonkeyPatch, cycle: DispatchCycle
) -> None:
    from datetime import time
    from decimal import Decimal
    from uuid import uuid4

    from pyracast.epias import EpiasDay, EpiasReading
    from pyracast.metering import period_store
    from pyracast.metering.models import (
        EpiasSnapshot,
        MeterPeriod,
        MeterPublication,
        MeterReceipt,
        MeterRequest,
        MeterSubscription,
        MeterWithdrawal,
    )
    from pyracast.metering.periods import publish_meter_edition, store_answer
    from pyracast.method_forecasts.projection_priority import projection_priorities
    from pyracast.plants.models import PlantMethodFacts
    from tests.support.meter_acquisition import install_store, ready_projection
    from tests.support.meter_periods import seed_activation
    from tests.support.method_issues import enroll

    at = datetime(2026, 11, 10, 5, 37, tzinfo=UTC)
    cycle.now = at
    assert projection_priorities([], at) == {}

    today = at.astimezone(TIMEZONE).date()
    system, plant = tracking_site(monkeypatch)
    facts = enroll(system, plant, monkeypatch, at=at - 60 * DAY, with_feed=False)
    PlantMethodFacts.objects.create(
        latitude=facts.latitude,
        longitude=facts.longitude,
        plant=plant,
        revision=facts.revision + 1,
        altitude_m=facts.altitude_m,
        history_from=today - 40 * DAY,
        recorded_at=at - 50 * DAY,
        actor=system.admin,
        reason="Window covering prior month and rolling days",
    )
    linked = meter(system, plant)
    linked.settlement_plant_id = 77
    linked.save(update_fields=("settlement_plant_id",))
    seed_activation(linked)
    MarketAccount.objects.get_or_create(pk=1)
    config = plant.current_configuration
    assert config is not None

    rt_endpoint = (
        "https://seffaflik.epias.com.tr/electricity-service/v1/generation/data/realtime-generation"
    )
    st_endpoint = (
        "https://seffaflik.epias.com.tr/electricity-service/v1/generation/data/injection-quantity"
    )
    rt_feed = MeterCollection.objects.create(
        source_kind="realtime_generation",
        eic=linked.eic,
        provider_plant_id=linked.provider_plant_id,
        opened_at=at - 60 * DAY,
    )
    st_feed = MeterCollection.objects.create(
        source_kind="settlement_injection",
        eic=linked.eic,
        provider_plant_id=77,
        opened_at=at - 60 * DAY,
    )
    rt_sub = MeterSubscription.objects.create(
        plant=plant,
        connection=linked,
        collection=rt_feed,
        meter_period_start=1,
        source_kind="realtime_generation",
        entry_market_day=today - 60 * DAY,
        entry_floor_day=today - 150 * DAY,
        entered_at=at - 60 * DAY,
    )
    st_sub = MeterSubscription.objects.create(
        plant=plant,
        connection=linked,
        collection=st_feed,
        meter_period_start=1,
        source_kind="settlement_injection",
        entry_market_day=today - 60 * DAY,
        entry_floor_day=today - 400 * DAY,
        entered_at=at - 60 * DAY,
    )

    def store_period(
        kind: str,
        start_day: date,
        end_day: date,
        mwh: str,
        when: datetime,
        *,
        hours: int | None = None,
    ) -> tuple[MeterReceipt, MeterPublication]:
        p_start = datetime.combine(start_day, time.min, TIMEZONE)
        p_end = datetime.combine(end_day + DAY, time.min, TIMEZONE)
        total_hours = ((end_day - start_day).days + 1) * 24
        count = total_hours if hours is None else hours
        req_row = MeterRequest.objects.create(
            request_uuid=uuid4(),
            product=kind,
            market_zone=TIMEZONE.key,
            endpoint=st_endpoint if kind == "settlement_injection" else rt_endpoint,
            provider_identifier=77 if kind == "settlement_injection" else linked.provider_plant_id,
            wire_start_day=start_day,
            wire_end_day=end_day,
            period_start=p_start.astimezone(UTC),
            period_end=p_end.astimezone(UTC),
            normalization_contract="hour-start-istanbul-v1",
            eic=linked.eic,
            directory_matched_at=when,
            directory_edition_ref="edition:1",
            requested_at=when,
        )
        readings = tuple(
            EpiasReading(p_start + timedelta(hours=h), f"{(h % 24):02}:00", Decimal(mwh), None)
            for h in range(count)
        )
        receipt = store_answer(
            req_row.pk,
            uuid4(),
            when,
            EpiasDay(
                EpiasPlant(req_row.provider_identifier, linked.eic, "", ""),
                start_day,
                readings,
                when,
                '{"items": []}',
                req_row.endpoint,
                "settlement_injection" if kind == "settlement_injection" else "realtime_generation",
                end_day if kind == "settlement_injection" else None,
            ),
        )
        assert receipt.edition_id is not None
        pub = publish_meter_edition(receipt.edition_id, receipt.pk, when)
        return receipt, pub

    def make_snap(
        day: date,
        kind: str,
        mwh: str,
        when: datetime,
        *,
        complete: bool = True,
        pub: MeterPublication | None = None,
    ) -> EpiasSnapshot:
        day_start = datetime.combine(day, time.min, TIMEZONE)
        prior_job = EpiasCollectionJob.objects.create(
            subscription=st_sub if kind == "settlement_injection" else rt_sub,
            plant=plant,
            connection=linked,
            connection_revision=linked.revision,
            configuration=config,
            source_kind=kind,
            target_date=day,
            scheduled_for=when,
            available_at=when,
            status="succeeded",
            provider_plant={"id": linked.provider_plant_id, "eic": linked.eic},
        )
        return EpiasSnapshot.objects.create(
            job=prior_job,
            attempt=1,
            target_date=day,
            connection=linked,
            configuration=config,
            source_kind=kind,
            provider_plant=prior_job.provider_plant,
            endpoint=st_endpoint if kind == "settlement_injection" else rt_endpoint,
            normalization_policy="hour-start-istanbul-v1",
            meter_publication=pub,
            collected_at=when,
            available_at=when,
            raw_payload={"items": []},
            readings=[
                {
                    "hour": f"{h:02}:00",
                    "period_start": (day_start + timedelta(hours=h)).isoformat(),
                    "period_end": (day_start + timedelta(hours=h + 1)).isoformat(),
                    "total_mwh": mwh,
                    "sun_mwh": None,
                }
                for h in range(24 if complete else 12)
            ],
            content_sha256="a" * 64,
            complete=complete,
        )

    def make_pending(
        sub: MeterSubscription | None,
        day: date,
        *,
        end_day: date | None = None,
        receipt: MeterReceipt | None = None,
        req: MeterRequirement | None = None,
    ) -> EpiasCollectionJob:
        return EpiasCollectionJob.objects.create(
            subscription=sub,
            requirement=req,
            receipt=receipt,
            plant=plant,
            connection=linked,
            connection_revision=linked.revision,
            configuration=config,
            source_kind=sub.source_kind if sub else "realtime_generation",
            target_date=day,
            period_end_day=end_day,
            scheduled_for=at,
            available_at=at,
            status="pending",
            provider_plant={"id": linked.provider_plant_id, "eic": linked.eic},
        )

    t_old = at - 5 * DAY
    t_mid = at - 3 * DAY
    t_new = at - timedelta(hours=1)
    # 1. Unbound job + no-prior day + shadowed realtime (complete settlement covers day).
    unbound = make_pending(None, today - 4 * DAY)
    no_prior_r, _ = store_period(
        "realtime_generation", today - 5 * DAY, today - 5 * DAY, "1.0", t_new
    )
    no_prior = make_pending(rt_sub, today - 5 * DAY, receipt=no_prior_r)
    assert not projection_priorities([no_prior], at)[no_prior.pk].foreground

    d_shadow = today - 6 * DAY
    _, st_shadow_pub = store_period("settlement_injection", d_shadow, d_shadow, "4.0", t_old)
    make_snap(d_shadow, "settlement_injection", "4.0", t_old, pub=st_shadow_pub)
    rt_shadow_r, _ = store_period("realtime_generation", d_shadow, d_shadow, "5.0", t_new)
    shadowed_rt = make_pending(rt_sub, d_shadow, receipt=rt_shadow_r)

    # 2. Complete prior vs incomplete incoming (background), older collected_at (background),
    # incomplete prior -> complete incoming (foreground), legacy snap (pub=None) equal vs changed.
    d_incomp = today - 7 * DAY
    make_snap(d_incomp, "realtime_generation", "2.0", t_mid, pub=None)
    r_partial, _ = store_period("realtime_generation", d_incomp, d_incomp, "3.0", t_new, hours=12)
    partial_over_complete = make_pending(rt_sub, d_incomp, receipt=r_partial)

    d_older = today - 8 * DAY
    _, p_newer = store_period("realtime_generation", d_older, d_older, "2.0", t_mid)
    make_snap(d_older, "realtime_generation", "2.0", t_mid, pub=p_newer)
    r_older, _ = store_period("realtime_generation", d_older, d_older, "3.0", t_old)
    older_over_newer = make_pending(rt_sub, d_older, receipt=r_older)

    d_upgrade = today - 9 * DAY
    _, p_part = store_period("realtime_generation", d_upgrade, d_upgrade, "2.0", t_old, hours=12)
    make_snap(d_upgrade, "realtime_generation", "2.0", t_old, complete=False, pub=p_part)
    r_full, _ = store_period("realtime_generation", d_upgrade, d_upgrade, "2.0", t_new)
    complete_over_partial = make_pending(rt_sub, d_upgrade, receipt=r_full)

    d_legacy_eq = today - 11 * DAY
    make_snap(d_legacy_eq, "realtime_generation", "2.0", t_old, pub=None)
    r_leg_eq, _ = store_period("realtime_generation", d_legacy_eq, d_legacy_eq, "2.0", t_new)
    legacy_equal = make_pending(rt_sub, d_legacy_eq, receipt=r_leg_eq)

    d_legacy_chg = today - 12 * DAY
    make_snap(d_legacy_chg, "realtime_generation", "2.0", t_old, pub=None)
    r_leg_chg, _ = store_period("realtime_generation", d_legacy_chg, d_legacy_chg, "3.5", t_new)
    legacy_changed = make_pending(rt_sub, d_legacy_chg, receipt=r_leg_chg)

    # 3. Withdrawn prior snapshot -> replacement edition (foreground) vs same edition (background).
    d_withdrawn = today - 13 * DAY
    r_w_old, p_w_old = store_period("realtime_generation", d_withdrawn, d_withdrawn, "2.0", t_old)
    make_snap(d_withdrawn, "realtime_generation", "2.0", t_old, pub=p_w_old)
    assert r_w_old.edition is not None
    MeterWithdrawal.objects.create(
        edition=r_w_old.edition,
        starts_at=r_w_old.edition.period_start,
        ends_at=r_w_old.edition.period_end,
        notice_reference="priority-withdrawn",
        notice_sha256="a" * 64,
        reason="Recalled",
        effective_at=t_mid,
        recorded_by=system.admin,
    )
    r_w_new, _ = store_period("realtime_generation", d_withdrawn, d_withdrawn, "4.5", t_new)
    withdrawn_same = make_pending(rt_sub, d_withdrawn, receipt=r_w_old)
    withdrawn_replaced = make_pending(rt_sub, d_withdrawn, receipt=r_w_new)

    # 4. Settlement replacing realtime (foreground) and settlement replacing older settlement.
    d_st_rt = today - 14 * DAY
    make_snap(d_st_rt, "realtime_generation", "2.0", t_old)
    r_st_rt, _ = store_period("settlement_injection", d_st_rt, d_st_rt, "2.1", t_new)
    st_over_rt = make_pending(st_sub, d_st_rt, end_day=d_st_rt, receipt=r_st_rt)

    d_st_st = today - 15 * DAY
    _, p_st_old = store_period("settlement_injection", d_st_st, d_st_st, "2.0", t_old)
    make_snap(d_st_st, "settlement_injection", "2.0", t_old, pub=p_st_old)
    r_st_new, _ = store_period("settlement_injection", d_st_st, d_st_st, "2.8", t_new)
    st_over_st = make_pending(st_sub, d_st_st, end_day=d_st_st, receipt=r_st_new)

    # Multi-day settlement against legacy snapshots (edition_cache reuse), unchanged settlement,
    # empty settlement over realtime, and settlement over an unrecorded day stay accurately classed.
    d_st_span_1 = today - 19 * DAY
    d_st_span_2 = today - 18 * DAY
    make_snap(d_st_span_1, "settlement_injection", "2.0", t_old, pub=None)
    make_snap(d_st_span_2, "settlement_injection", "3.0", t_old, pub=None)
    r_st_span, _ = store_period("settlement_injection", d_st_span_1, d_st_span_2, "2.0", t_new)
    st_span_changed = make_pending(st_sub, d_st_span_1, end_day=d_st_span_2, receipt=r_st_span)

    d_st_same = today - 20 * DAY
    make_snap(d_st_same, "settlement_injection", "2.0", t_old, pub=None)
    r_st_same, _ = store_period("settlement_injection", d_st_same, d_st_same, "2.0", t_new)
    st_same = make_pending(st_sub, d_st_same, end_day=d_st_same, receipt=r_st_same)

    d_st_empty = today - 21 * DAY
    make_snap(d_st_empty, "realtime_generation", "2.0", t_old)
    r_st_empty, _ = store_period(
        "settlement_injection", d_st_empty, d_st_empty, "2.0", t_new, hours=0
    )
    st_empty_over_rt = make_pending(st_sub, d_st_empty, end_day=d_st_empty, receipt=r_st_empty)

    d_st_unrecorded = today - 22 * DAY
    r_st_unrec, _ = store_period(
        "settlement_injection", d_st_unrecorded, d_st_unrecorded, "2.0", t_new
    )
    st_unrecorded = make_pending(
        st_sub, d_st_unrecorded, end_day=d_st_unrecorded, receipt=r_st_unrec
    )

    # 5. MemoryPeriods store fallback (receipt_id is None).
    store = install_store(monkeypatch)
    d_mem = today - 16 * DAY
    make_snap(d_mem, "realtime_generation", "2.0", t_old, pub=None)
    p_mem = MeterPeriod.objects.create(collection=rt_feed, period_start=d_mem, period_end=d_mem)
    req_mem = MeterRequirement.objects.create(
        period=p_mem,
        reason="nightly",
        check_key=f"nightly:{d_mem.isoformat()}",
        scheduled_for=at,
        available_at=at,
    )
    mem_job = make_pending(rt_sub, d_mem, req=req_mem)
    mem_start = datetime.combine(d_mem, time.min, TIMEZONE)
    ready_projection(
        store,
        mem_job,
        EpiasDay(
            EpiasPlant(linked.provider_plant_id, linked.eic, "", ""),
            d_mem,
            tuple(
                EpiasReading(mem_start + timedelta(hours=h), f"{h:02}:00", Decimal("6.0"), None)
                for h in range(24)
            ),
            t_new,
            '{"items": []}',
            rt_endpoint,
            "realtime_generation",
        ),
        at,
    )
    d_mem_missing = today - 17 * DAY
    p_miss = MeterPeriod.objects.create(
        collection=rt_feed, period_start=d_mem_missing, period_end=d_mem_missing
    )
    req_miss = MeterRequirement.objects.create(
        period=p_miss,
        reason="nightly",
        check_key=f"nightly:{d_mem_missing.isoformat()}",
        scheduled_for=at,
        available_at=at,
    )
    mem_missing = make_pending(rt_sub, d_mem_missing, req=req_miss)

    all_jobs = list(
        EpiasCollectionJob.objects.filter(
            pk__in=[
                unbound.pk,
                no_prior.pk,
                shadowed_rt.pk,
                partial_over_complete.pk,
                older_over_newer.pk,
                complete_over_partial.pk,
                legacy_equal.pk,
                legacy_changed.pk,
                withdrawn_same.pk,
                withdrawn_replaced.pk,
                st_over_rt.pk,
                st_over_st.pk,
                st_span_changed.pk,
                st_same.pk,
                st_empty_over_rt.pk,
                st_unrecorded.pk,
                mem_job.pk,
                mem_missing.pk,
            ]
        ).select_related(
            "subscription__collection",
            "connection",
            "configuration",
            "plant__region",
            "requirement",
        )
    )
    monkeypatch.setattr(period_store, "store", store)
    result = projection_priorities(all_jobs, at)
    assert not result[unbound.pk].foreground
    assert not result[no_prior.pk].foreground
    assert not result[shadowed_rt.pk].foreground
    assert not result[partial_over_complete.pk].foreground
    assert not result[older_over_newer.pk].foreground
    assert result[complete_over_partial.pk].foreground
    assert not result[legacy_equal.pk].foreground
    assert result[legacy_changed.pk].foreground
    assert not result[withdrawn_same.pk].foreground
    assert result[withdrawn_replaced.pk].foreground
    assert result[st_over_rt.pk].foreground
    assert result[st_over_st.pk].foreground
    assert result[st_span_changed.pk].foreground
    assert not result[st_same.pk].foreground
    assert not result[st_empty_over_rt.pk].foreground
    assert not result[st_unrecorded.pk].foreground
    assert result[mem_job.pk].foreground
    assert not result[mem_missing.pk].foreground

    monkeypatch.setattr(period_store, "store", None)
    assert not projection_priorities([mem_job], at)[mem_job.pk].foreground


def test_projection_priority_excludes_withdrawn_and_null_incoming_and_clips_private_start(
    monkeypatch: pytest.MonkeyPatch, cycle: DispatchCycle
) -> None:
    from collections.abc import Sequence
    from datetime import time
    from decimal import Decimal

    from pyracast.epias import EpiasReading
    from pyracast.metering import period_store
    from pyracast.metering.models import (
        EpiasConnection,
        MeterPublication,
        MeterReceipt,
        MeterRequest,
        MeterSubscription,
        MeterWithdrawal,
    )
    from pyracast.metering.periods import publish_meter_edition, store_answer
    from pyracast.method_forecasts.projection_priority import projection_priorities
    from pyracast.plants.models import PlantMethodFacts
    from tests.support.meter_periods import seed_revision
    from tests.support.method_issues import enroll

    monkeypatch.setattr(period_store, "store", period_store.PlatformMeterStore())
    at = datetime(2026, 11, 10, 5, 37, tzinfo=UTC)
    cycle.now = at
    today = at.astimezone(TIMEZONE).date()
    system, plant = tracking_site(monkeypatch, label="priority-edges")
    facts = enroll(system, plant, monkeypatch, at=at - 60 * DAY, with_feed=False)
    PlantMethodFacts.objects.create(
        latitude=facts.latitude,
        longitude=facts.longitude,
        plant=plant,
        revision=facts.revision + 1,
        altitude_m=facts.altitude_m,
        history_from=today - 30 * DAY,
        recorded_at=at - 50 * DAY,
        actor=system.admin,
        reason="Window for edge cases",
    )
    linked = meter(system, plant, settlement=True)
    d_clip = today - 8 * DAY
    day_clip_start = datetime.combine(d_clip, time.min, TIMEZONE)
    clip_cut = day_clip_start + timedelta(hours=12)
    orig_eic = linked.eic
    EpiasConnection.objects.filter(pk=linked.pk).update(eic="40W0000000009999")
    linked.refresh_from_db()
    seed_revision(
        connection=linked,
        revision=1,
        meter_period_start=1,
        code_run_start=1,
        provider_plant_id=linked.provider_plant_id,
        eic="40W0000000009999",
        connected_at=at - 60 * DAY,
    )
    EpiasConnection.objects.filter(pk=linked.pk).update(revision=2, eic=orig_eic)
    linked.refresh_from_db()
    seed_revision(
        connection=linked,
        revision=2,
        meter_period_start=2,
        code_run_start=2,
        provider_plant_id=linked.provider_plant_id,
        eic=orig_eic,
        connected_at=clip_cut,
    )
    MarketAccount.objects.get_or_create(pk=1)
    config = plant.current_configuration
    assert config is not None

    rt_endpoint = (
        "https://seffaflik.epias.com.tr/electricity-service/v1/generation/data/realtime-generation"
    )
    st_endpoint = (
        "https://seffaflik.epias.com.tr/electricity-service/v1/generation/data/injection-quantity"
    )
    rt_feed = MeterCollection.objects.create(
        source_kind="realtime_generation",
        eic=linked.eic,
        provider_plant_id=linked.provider_plant_id,
        opened_at=at - 60 * DAY,
    )
    st_feed = MeterCollection.objects.create(
        source_kind="settlement_injection",
        eic=linked.eic,
        provider_plant_id=7001,
        opened_at=at - 60 * DAY,
    )
    rt_sub = MeterSubscription.objects.create(
        plant=plant,
        connection=linked,
        collection=rt_feed,
        meter_period_start=2,
        source_kind="realtime_generation",
        entry_market_day=today - 60 * DAY,
        entry_floor_day=today - 150 * DAY,
        entered_at=at - 60 * DAY,
    )
    st_sub = MeterSubscription.objects.create(
        plant=plant,
        connection=linked,
        collection=st_feed,
        meter_period_start=2,
        source_kind="settlement_injection",
        entry_market_day=today - 60 * DAY,
        entry_floor_day=today - 400 * DAY,
        entered_at=at - 60 * DAY,
    )

    def admit_day(
        kind: str, day: date, values: Sequence[Decimal | None], when: datetime
    ) -> tuple[MeterReceipt, MeterPublication]:
        day_start = datetime.combine(day, time.min, TIMEZONE)
        day_end = datetime.combine(day + DAY, time.min, TIMEZONE)
        req_row = MeterRequest.objects.create(
            request_uuid=uuid4(),
            product=kind,
            market_zone=TIMEZONE.key,
            endpoint=st_endpoint if kind == "settlement_injection" else rt_endpoint,
            provider_identifier=7001
            if kind == "settlement_injection"
            else linked.provider_plant_id,
            wire_start_day=day,
            wire_end_day=day,
            period_start=day_start.astimezone(UTC),
            period_end=day_end.astimezone(UTC),
            normalization_contract="hour-start-istanbul-v1",
            eic=linked.eic,
            directory_matched_at=when,
            directory_edition_ref="edition:1",
            requested_at=when,
        )
        readings = tuple(
            EpiasReading(day_start + timedelta(hours=h), f"{h:02}:00", val, None)
            for h, val in enumerate(values)
        )
        receipt = store_answer(
            req_row.pk,
            uuid4(),
            when,
            EpiasDay(
                EpiasPlant(req_row.provider_identifier, linked.eic, "", ""),
                day,
                readings,
                when,
                '{"items": []}',
                req_row.endpoint,
                "settlement_injection" if kind == "settlement_injection" else "realtime_generation",
                day if kind == "settlement_injection" else None,
            ),
        )
        assert receipt.edition_id is not None
        return receipt, publish_meter_edition(receipt.edition_id, receipt.pk, when)

    def make_snap(
        day: date,
        kind: str,
        mwh: str,
        when: datetime,
        *,
        pub: MeterPublication | None = None,
        null_first_hour: bool = False,
    ) -> EpiasSnapshot:
        day_start = datetime.combine(day, time.min, TIMEZONE)
        prior_job = EpiasCollectionJob.objects.create(
            subscription=st_sub if kind == "settlement_injection" else rt_sub,
            plant=plant,
            connection=linked,
            connection_revision=linked.revision,
            configuration=config,
            source_kind=kind,
            target_date=day,
            scheduled_for=when,
            available_at=when,
            status="succeeded",
            provider_plant={"id": linked.provider_plant_id, "eic": linked.eic},
        )
        return EpiasSnapshot.objects.create(
            job=prior_job,
            attempt=1,
            target_date=day,
            connection=linked,
            configuration=config,
            source_kind=kind,
            provider_plant=prior_job.provider_plant,
            endpoint=st_endpoint if kind == "settlement_injection" else rt_endpoint,
            normalization_policy="hour-start-istanbul-v1",
            meter_publication=pub,
            collected_at=when,
            available_at=when,
            raw_payload={"items": []},
            readings=[
                {
                    "hour": f"{h:02}:00",
                    "period_start": (day_start + timedelta(hours=h)).isoformat(),
                    "period_end": (day_start + timedelta(hours=h + 1)).isoformat(),
                    "total_mwh": None if null_first_hour and h == 0 else mwh,
                    "sun_mwh": None,
                }
                for h in range(24)
            ],
            content_sha256="c" * 64,
            complete=not null_first_hour,
        )

    t_old = at - 5 * DAY
    t_new = at - timedelta(hours=1)

    d_in_w = today - 6 * DAY
    make_snap(d_in_w, "realtime_generation", "2.0", t_old, null_first_hour=True)
    st_vals: list[Decimal | None] = [None] + [Decimal("2.5")] * 23
    r_st_w, _ = admit_day("settlement_injection", d_in_w, st_vals, t_new)
    assert r_st_w.edition is not None
    MeterWithdrawal.objects.create(
        edition=r_st_w.edition,
        starts_at=r_st_w.edition.period_start,
        ends_at=r_st_w.edition.period_end,
        notice_reference="incoming-st-withdrawn",
        notice_sha256="a" * 64,
        reason="Cancelled",
        effective_at=t_new,
        recorded_by=system.admin,
    )
    job_st_w = EpiasCollectionJob.objects.create(
        subscription=st_sub,
        receipt=r_st_w,
        plant=plant,
        connection=linked,
        connection_revision=linked.revision,
        configuration=config,
        source_kind="settlement_injection",
        target_date=d_in_w,
        period_end_day=d_in_w,
        scheduled_for=at,
        available_at=at,
        status="pending",
        provider_plant={"id": 7001, "eic": linked.eic},
    )

    d_rt_w = today - 7 * DAY
    r_rt_w, p_rt_w = admit_day("realtime_generation", d_rt_w, [Decimal("2.0")] * 24, t_old)
    make_snap(d_rt_w, "realtime_generation", "2.0", t_old, pub=p_rt_w)
    assert r_rt_w.edition is not None
    MeterWithdrawal.objects.create(
        edition=r_rt_w.edition,
        starts_at=r_rt_w.edition.period_start,
        ends_at=r_rt_w.edition.period_end,
        notice_reference="rt-fully-withdrawn",
        notice_sha256="b" * 64,
        reason="Cancelled",
        effective_at=t_old + timedelta(hours=1),
        recorded_by=system.admin,
    )
    r_st_ok, _ = admit_day("settlement_injection", d_rt_w, [Decimal("3.0")] * 24, t_new)
    job_st_over_w_rt = EpiasCollectionJob.objects.create(
        subscription=st_sub,
        receipt=r_st_ok,
        plant=plant,
        connection=linked,
        connection_revision=linked.revision,
        configuration=config,
        source_kind="settlement_injection",
        target_date=d_rt_w,
        period_end_day=d_rt_w,
        scheduled_for=at,
        available_at=at,
        status="pending",
        provider_plant={"id": 7001, "eic": linked.eic},
    )

    prior_clip_job = EpiasCollectionJob.objects.create(
        subscription=rt_sub,
        plant=plant,
        connection=linked,
        connection_revision=linked.revision,
        configuration=config,
        source_kind="realtime_generation",
        target_date=d_clip,
        scheduled_for=t_old,
        available_at=t_old,
        status="succeeded",
        provider_plant={"id": linked.provider_plant_id, "eic": linked.eic},
    )
    EpiasSnapshot.objects.create(
        job=prior_clip_job,
        attempt=1,
        target_date=d_clip,
        connection=linked,
        configuration=config,
        source_kind="realtime_generation",
        provider_plant=prior_clip_job.provider_plant,
        endpoint=rt_endpoint,
        normalization_policy="hour-start-istanbul-v1",
        collected_at=t_old,
        available_at=t_old,
        raw_payload={"items": []},
        readings=[
            {
                "hour": f"{h:02}:00",
                "period_start": (day_clip_start + timedelta(hours=h)).isoformat(),
                "period_end": (day_clip_start + timedelta(hours=h + 1)).isoformat(),
                "total_mwh": "2",
                "sun_mwh": None,
            }
            for h in range(12, 24)
        ],
        content_sha256="d" * 64,
        complete=True,
    )
    clip_vals: Sequence[Decimal | None] = [Decimal("9.0")] * 12 + [Decimal("2.0")] * 12
    r_clip, _ = admit_day("realtime_generation", d_clip, clip_vals, t_new)
    job_clip_eq = EpiasCollectionJob.objects.create(
        subscription=rt_sub,
        receipt=r_clip,
        plant=plant,
        connection=linked,
        connection_revision=linked.revision,
        configuration=config,
        source_kind="realtime_generation",
        target_date=d_clip,
        scheduled_for=at,
        available_at=at,
        status="pending",
        provider_plant={"id": linked.provider_plant_id, "eic": linked.eic},
    )

    jobs = list(
        EpiasCollectionJob.objects.filter(
            pk__in=[job_st_w.pk, job_st_over_w_rt.pk, job_clip_eq.pk]
        ).select_related(
            "subscription__collection",
            "connection",
            "configuration",
            "plant__region",
            "requirement",
        )
    )
    priorities = projection_priorities(jobs, at)
    assert not priorities[job_st_w.pk].foreground
    assert priorities[job_st_over_w_rt.pk].foreground
    assert not priorities[job_clip_eq.pk].foreground
