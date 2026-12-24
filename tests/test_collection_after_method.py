from datetime import datetime, timedelta
from uuid import uuid4

import pytest
from django.core.management import call_command
from django.db import connection
from django.db.models import F
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from dramatiq import Message
from dramatiq.brokers.stub import StubBroker

from pyracast.accounts.authorization import Member
from pyracast.collection_window import INTRADAY_HISTORY_WINDOW
from pyracast.forecasts.jobs import ready as collection_jobs
from pyracast.forecasts.jobs.claim import LEASE_DURATION
from pyracast.forecasts.jobs.ready import pending_job_ids
from pyracast.forecasts.models import CollectionJob
from pyracast.forecasts.scheduler import enqueue_due
from pyracast.method_forecasts.models import MethodSlotJob
from pyracast.method_forecasts.scheduler import awaiting_method_issue
from pyracast.orchestration import dispatcher
from pyracast.orchestration.kinds import COLLECTION, METHOD_ISSUE, register_actors
from pyracast.plants.models import Plant
from pyracast.trash import trash_region
from pyracast.update_clock import catch_up_checks, window_checks
from tests.support.concurrency import behind_open_transaction
from tests.support.method_issues import SLOT, enroll, pending_slot
from tests.support.plant_operations import make_provider_plant
from tests.support.trash_operations import provider_sibling_plant, sibling_plant

pytestmark = pytest.mark.django_db(transaction=True)

MORNING = SLOT.replace(hour=5, minute=40)
AFTER_MORNING = MORNING + timedelta(seconds=5)
LAST_CHECK = window_checks(MORNING)[-1]
FIRST_CATCH_UP = catch_up_checks(MORNING)[0]


def collection_messages(broker: StubBroker) -> set[int]:
    queue = broker.queues[COLLECTION.queue]
    return {int(Message.decode(queue.get_nowait()).args[0]) for _ in range(queue.qsize())}


def collection_cycle(monkeypatch: pytest.MonkeyPatch, at: datetime) -> set[int]:
    monkeypatch.setattr(timezone, "now", lambda: at)
    broker = StubBroker()
    dict(dispatcher.phases(register_actors(broker), at))["collection"]()
    return collection_messages(broker)


def morning_forecast_job(plant: Plant, available_at: datetime, **values: object) -> CollectionJob:
    binding = plant.region.approved_binding
    assert binding is not None
    return CollectionJob.objects.create(
        binding=binding,
        scheduled_for=MORNING,
        available_at=available_at,
        target_date=SLOT.date() + timedelta(days=1),
        **values,
    )


@pytest.mark.parametrize(
    ("status", "phase", "available_late", "lease_minutes", "held"),
    [
        ("pending", "window", False, None, True),
        ("running", "window", False, 5, True),
        ("retry", "window", False, None, True),
        ("retry", "window", True, None, False),
        ("pending", "catch_up", False, None, False),
        ("succeeded", "window", False, None, False),
        ("failed", "window", False, None, False),
        ("stale", "window", False, None, False),
        ("running", "window", False, -1, False),
    ],
    ids=[
        "pending",
        "leased",
        "retry-due",
        "retry-late",
        "catch-up",
        "succeeded",
        "failed",
        "stale",
        "expired",
    ],
)
def test_collection_waits_only_while_the_morning_job_can_finish_in_the_window(
    monkeypatch: pytest.MonkeyPatch,
    status: str,
    phase: str,
    available_late: bool,
    lease_minutes: int | None,
    held: bool,
) -> None:
    system, plant = make_provider_plant(monkeypatch)
    enroll(system, plant, monkeypatch)
    monkeypatch.setattr(timezone, "now", lambda: AFTER_MORNING)
    broker = StubBroker()
    actors = register_actors(broker)
    phases = dict(dispatcher.phases(actors, AFTER_MORNING))
    for operation in phases.values():
        operation()
    provider_jobs = CollectionJob.objects.filter(binding=system.binding, scheduled_for=MORNING)
    assert set(provider_jobs.values_list("endpoint", flat=True)) == {
        "forecasts",
        "estimated_actuals",
    }
    provider_ids = set(provider_jobs.values_list("pk", flat=True))
    assert collection_messages(broker).isdisjoint(provider_ids)
    job = MethodSlotJob.objects.get(plant=plant, slot_at=MORNING)
    assert (
        Message.decode(broker.queues[METHOD_ISSUE.queue].get_nowait()).actor_name
        == "collect_morning_weather"
    )
    assert Message.decode(broker.queues[METHOD_ISSUE.queue].get_nowait()).args == (job.pk,)

    phases["collection"]()
    assert collection_messages(broker).isdisjoint(provider_ids)
    updated = {
        "status": status,
        "available_at": LAST_CHECK + timedelta(seconds=int(available_late))
        if status == "retry"
        else MORNING,
        "lease_token": None if lease_minutes is None else uuid4(),
        "lease_expires_at": (
            None if lease_minutes is None else AFTER_MORNING + timedelta(minutes=lease_minutes)
        ),
    }
    MethodSlotJob.objects.filter(pk=job.pk).update(**updated, phase=phase)
    later_job = CollectionJob.objects.create(
        binding=system.binding,
        endpoint="forecasts",
        scheduled_for=SLOT,
        available_at=SLOT,
        target_date=SLOT.date() + timedelta(days=1),
    )
    held_ids = set(
        CollectionJob.objects.filter(
            awaiting_method_issue(AFTER_MORNING), pk__in=provider_ids | {later_job.pk}
        ).values_list("pk", flat=True)
    )
    assert held_ids == (provider_ids if held else set())
    phases["collection"]()
    assert collection_messages(broker) & provider_ids == (set() if held else provider_ids)
    assert provider_ids <= set(
        pending_job_ids(FIRST_CATCH_UP, held_back=awaiting_method_issue(FIRST_CATCH_UP))
    )


def test_a_cycle_that_crosses_the_morning_update_keeps_its_original_cutoff(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = make_provider_plant(monkeypatch)
    enroll(system, plant, monkeypatch)
    cutoff = MORNING - timedelta(seconds=1)
    monkeypatch.setattr(timezone, "now", lambda: cutoff)
    broker = StubBroker()
    phases = dict(dispatcher.phases(register_actors(broker), cutoff))
    after = MORNING + timedelta(seconds=1)
    monkeypatch.setattr(timezone, "now", lambda: after)
    phases["method"]()
    phases["collection"]()

    due_jobs = CollectionJob.objects.filter(binding=system.binding, scheduled_for__gt=cutoff)
    assert not due_jobs.exists()
    assert not MethodSlotJob.objects.filter(plant=plant, slot_at__gt=cutoff).exists()


def test_forecast_and_email_phases_precede_provider_collection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = make_provider_plant(monkeypatch)
    enroll(system, plant, monkeypatch)
    CollectionJob.objects.create(
        binding=system.binding,
        endpoint="forecasts",
        scheduled_for=SLOT,
        available_at=SLOT,
        target_date=SLOT.date() + timedelta(days=1),
        status="succeeded",
    )
    CollectionJob.objects.create(
        binding=system.binding,
        endpoint="estimated_actuals",
        scheduled_for=SLOT - timedelta(hours=1),
        available_at=SLOT,
        target_date=SLOT.date(),
    )
    monkeypatch.setattr(timezone, "now", lambda: SLOT + timedelta(seconds=5))
    sent: list[str] = []

    class RecordingBroker(StubBroker):
        def enqueue[Result](
            self, message: Message[Result], *, delay: int | None = None
        ) -> Message[Result]:
            sent.append(message.actor_name)
            return super().enqueue(message, delay=delay)

    broker = RecordingBroker()
    monkeypatch.setattr(dispatcher, "make_broker", lambda: broker)
    call_command("dispatch")

    assert sent.index(METHOD_ISSUE.actor) < sent.index(COLLECTION.actor), sent


def test_dispatcher_orders_the_forecast_and_email_phases_before_provider_collection() -> None:
    steps = dispatcher.phases(register_actors(StubBroker()), AFTER_MORNING)
    assert tuple(name for name, _ in steps) == (
        "method",
        "notifications",
        "collection",
        "calibration",
        "retention",
        "metering",
        "reconcile",
        "background",
        "outage_detection",
    )


@pytest.mark.parametrize(
    "guard",
    [
        "eligible",
        "unenrolled",
        "earlier-slot",
        "other-region",
        "moved",
        "unqualified",
        "trashed",
    ],
)
def test_only_an_eligible_method_job_of_the_same_region_and_morning_holds_collection(
    monkeypatch: pytest.MonkeyPatch, guard: str
) -> None:
    plant: Plant
    system, plant = make_provider_plant(monkeypatch)
    enqueue_due(AFTER_MORNING)
    provider_jobs = set(
        CollectionJob.objects.filter(binding=system.binding, scheduled_for=MORNING).values_list(
            "pk", flat=True
        )
    )
    assert len(provider_jobs) == 2
    if guard == "other-region":
        plant = sibling_plant(system)
    if guard != "unenrolled":
        enroll(system, plant, monkeypatch)
        pending_slot(plant, MORNING - timedelta(days=1) if guard == "earlier-slot" else MORNING)
    if guard == "moved":
        type(system.region).objects.filter(pk=system.region.pk).update(revision=F("revision") + 1)
    elif guard == "unqualified":
        type(system.region).objects.filter(pk=system.region.pk).update(timezone="Europe/Berlin")
    elif guard == "trashed":
        trash_region(Member(system.member), system.tenant.pk, system.region.pk)
    held = set(
        CollectionJob.objects.filter(
            awaiting_method_issue(AFTER_MORNING), pk__in=provider_jobs
        ).values_list("pk", flat=True)
    )
    assert held == (provider_jobs if guard == "eligible" else set())
    monkeypatch.setattr(timezone, "now", lambda: AFTER_MORNING)
    broker = StubBroker()
    dict(dispatcher.phases(register_actors(broker), AFTER_MORNING))["collection"]()
    assert collection_messages(broker) & provider_jobs == (
        set() if guard in {"trashed", "eligible"} else provider_jobs
    )


@pytest.mark.parametrize("after_midnight", [0, 30])
def test_nightly_history_can_publish_while_the_method_job_is_pending(
    monkeypatch: pytest.MonkeyPatch, after_midnight: int
) -> None:
    system, plant = make_provider_plant(monkeypatch)
    enroll(system, plant, monkeypatch)
    midnight = SLOT.replace(hour=21, minute=0) - timedelta(days=1)
    slot = midnight + timedelta(minutes=after_midnight)
    now = slot + timedelta(seconds=5)
    monkeypatch.setattr(timezone, "now", lambda: now)
    pending_slot(plant, slot)
    broker = StubBroker()
    dict(dispatcher.phases(register_actors(broker), now))["collection"]()

    nightly = CollectionJob.objects.get(
        binding=system.binding, endpoint="estimated_actuals", scheduled_for=midnight
    )
    jobs = CollectionJob.objects.filter(binding=system.binding, scheduled_for=slot).exclude(
        pk=nightly.pk
    )
    assert not jobs.exists()
    assert nightly.pk in collection_messages(broker)


def test_due_nightly_history_is_published_while_the_window_forecast_is_held(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = make_provider_plant(monkeypatch)
    enroll(system, plant, monkeypatch)
    pending_slot(plant, MORNING)
    midnight = SLOT.replace(hour=21, minute=0) - timedelta(days=1)
    nightly = CollectionJob.objects.create(
        binding=system.binding,
        endpoint="estimated_actuals",
        scheduled_for=midnight,
        available_at=AFTER_MORNING,
        retry_until=midnight + timedelta(hours=9),
        target_date=midnight.date(),
        status="retry",
    )
    monkeypatch.setattr(timezone, "now", lambda: AFTER_MORNING)
    broker = StubBroker()
    dict(dispatcher.phases(register_actors(broker), AFTER_MORNING))["collection"]()

    forecast = CollectionJob.objects.get(
        binding=system.binding, endpoint="forecasts", scheduled_for=MORNING
    )
    sent = collection_messages(broker)
    assert nightly.pk in sent
    assert forecast.pk not in sent


@pytest.mark.parametrize("count", [1, 3])
def test_ready_collection_selection_uses_one_statement(
    monkeypatch: pytest.MonkeyPatch, count: int
) -> None:
    system, plant = make_provider_plant(monkeypatch)
    CollectionJob.objects.filter(binding=system.binding).update(status="succeeded")
    plants = [plant, *(provider_sibling_plant(system) for _ in range(count - 1))]
    publishable: set[int] = set()
    for enrolled in plants:
        enroll(system, enrolled, monkeypatch)
        pending_slot(enrolled, MORNING)
        binding = enrolled.region.approved_binding
        assert binding is not None
        for at in (MORNING - timedelta(minutes=5), MORNING):
            forecast = CollectionJob.objects.create(
                binding=binding,
                scheduled_for=at,
                available_at=at,
                target_date=SLOT.date() + timedelta(days=1),
            )
            if at < MORNING:
                publishable.add(forecast.pk)
        history = CollectionJob.objects.create(
            binding=binding,
            endpoint="estimated_actuals",
            scheduled_for=SLOT.replace(hour=21, minute=0) - timedelta(days=1),
            available_at=AFTER_MORNING,
            target_date=SLOT.date() - timedelta(days=1),
        )
        publishable.add(history.pk)
    with CaptureQueriesContext(connection) as queries:
        ids = pending_job_ids(AFTER_MORNING, held_back=awaiting_method_issue(AFTER_MORNING))
        assert len(ids) == count * 2
        assert set(ids) == publishable
    assert len(queries) == 1


def test_a_held_collection_is_due_at_each_cycle_that_holds_it_and_nothing_else_moves(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = make_provider_plant(monkeypatch)
    enroll(system, plant, monkeypatch)
    morning_job = pending_slot(plant, MORNING)
    midnight = SLOT.replace(hour=21, minute=0) - timedelta(days=1)
    nightly = CollectionJob.objects.create(
        binding=system.binding,
        endpoint="estimated_actuals",
        scheduled_for=midnight,
        available_at=MORNING - timedelta(minutes=10),
        retry_until=midnight + timedelta(hours=9),
        target_date=midnight.date(),
        status="retry",
    )
    unheld = morning_forecast_job(provider_sibling_plant(system), MORNING)
    throttled_plant = provider_sibling_plant(system)
    enroll(system, throttled_plant, monkeypatch)
    pending_slot(throttled_plant, MORNING)
    throttled = morning_forecast_job(
        throttled_plant,
        MORNING + timedelta(minutes=12),
        status="retry",
        last_error="provider_throttled",
    )
    assert throttled.binding.provider_account.request_blocked_until is None
    unmoved = {job.pk: job.available_at for job in (nightly, unheld, throttled)}
    held = CollectionJob.objects.filter(binding=system.binding, scheduled_for=MORNING)

    for at in (AFTER_MORNING, MORNING + timedelta(minutes=5), MORNING + timedelta(minutes=10)):
        sent = collection_cycle(monkeypatch, at)
        assert {
            job.endpoint: (job.available_at, job.attempts, job.status, job.last_error)
            for job in held.all()
        } == {
            "forecasts": (at, 0, "pending", ""),
            "estimated_actuals": (at, 0, "pending", ""),
        }
        assert (
            dict(CollectionJob.objects.filter(pk__in=unmoved).values_list("pk", "available_at"))
            == unmoved
        )
        assert sent & {*held.values_list("pk", flat=True), throttled.pk} == set()
        assert {nightly.pk, unheld.pk} <= sent

    MethodSlotJob.objects.filter(pk=morning_job.pk).update(phase="catch_up")
    sent = collection_cycle(monkeypatch, MORNING + timedelta(minutes=10, seconds=30))
    assert set(held.values_list("pk", flat=True)) <= sent
    assert set(held.values_list("available_at", flat=True)) == {MORNING + timedelta(minutes=10)}
    assert throttled.pk not in sent


def test_a_deferral_never_undoes_a_concurrent_claim(monkeypatch: pytest.MonkeyPatch) -> None:
    system, plant = make_provider_plant(monkeypatch)
    enroll(system, plant, monkeypatch)
    pending_slot(plant, MORNING)
    intraday = CollectionJob.objects.create(
        binding=system.binding,
        endpoint="estimated_actuals",
        scheduled_for=MORNING,
        available_at=MORNING,
        retry_until=MORNING + INTRADAY_HISTORY_WINDOW,
        target_date=MORNING.date(),
    )
    claimed_at = MORNING + timedelta(minutes=5)
    claim = {
        "status": "running",
        "lease_token": uuid4(),
        "lease_expires_at": claimed_at + LEASE_DURATION,
        "attempts": 1,
        "available_at": claimed_at + LEASE_DURATION,
    }

    def concurrent_claim() -> None:
        CollectionJob.objects.filter(pk=intraday.pk).update(**claim)

    def deferral() -> int:
        return collection_jobs.defer_held_back_jobs(claimed_at, awaiting_method_issue(claimed_at))

    _, deferred = behind_open_transaction(concurrent_claim, deferral)

    assert deferred == 0
    assert CollectionJob.objects.filter(pk=intraday.pk).values(*claim).get() == claim
