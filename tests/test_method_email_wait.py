from datetime import timedelta
from types import SimpleNamespace
from uuid import uuid4

import pytest
from django.core import mail
from django.utils import timezone
from dramatiq import Message
from dramatiq.brokers.stub import StubBroker

from pyracast.accounts.authorization import Member
from pyracast.forecasts.models import CollectionJob, CollectionJobStatus
from pyracast.method_forecasts.models import MethodSlotJob, SlotStatus
from pyracast.notifications import runtime
from pyracast.notifications.jobs import process_notification
from pyracast.notifications.models import NotificationDelivery
from pyracast.notifications.preparation import defer_for_morning_forecast
from pyracast.orchestration.dispatcher import phases
from pyracast.orchestration.kinds import REMINDER, register_actors
from pyracast.plants.capacity import Values
from pyracast.plants.models import Plant, PlantMethodFacts
from pyracast.plants.operations import create_plant
from pyracast.plants.parameters import PlantParameters
from tests.support.domain import NOW, System, plant_today
from tests.support.method_email import MORNING, SENDS, TOMORROW, issue, morning_sends
from tests.support.method_email import local_mail as local_mail
from tests.support.method_issues import enroll
from tests.support.notification_report_data import report_delivery
from tests.support.notifications import SLOT, configured, prepare_without_wait

pytestmark = pytest.mark.django_db(transaction=True)


@pytest.fixture
def method_email(
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[System, Plant, NotificationDelivery, PlantMethodFacts]:
    system, plant, delivery = report_delivery(monkeypatch, with_snapshot=False)
    return system, plant, delivery, enroll(system, plant, monkeypatch)


def test_catch_up_cycle_schedules_method_update_before_publishing_reminder(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(timezone, "now", lambda: NOW)
    system, schedule = configured()
    schedule.times = ["09:00", "10:00"]
    schedule.save(update_fields=("times",))
    plant = create_plant(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        PlantParameters(
            production_start=plant_today(), mounting_type="fixed", name="Electrical plant"
        ),
        Values(100, 130),
    )
    facts = enroll(system, plant, monkeypatch, at=NOW)
    issue(facts, TOMORROW, NOW + timedelta(hours=1), 61)
    assert not MethodSlotJob.objects.exists()
    assert not NotificationDelivery.objects.exists()

    send = SENDS[0]
    now = send + timedelta(seconds=30)
    monkeypatch.setattr(timezone, "now", lambda: now)
    monkeypatch.setattr(runtime, "datetime", SimpleNamespace(now=lambda _: now))
    broker = StubBroker()
    actors = register_actors(broker)
    for name, operation in phases(actors, now):
        operation()
        if name == "notifications":
            break

    delivery = NotificationDelivery.objects.get(schedule=schedule, scheduled_for=send)
    queue = broker.queues[actors[REMINDER.actor].queue_name]
    assert Message.decode(queue.get_nowait()).args == (delivery.pk,)
    monkeypatch.setattr("pyracast.background.clock.time", SimpleNamespace(monotonic=lambda: 0.0))
    process_notification(delivery.pk, now)

    delivery.refresh_from_db()
    assert delivery.prepared_message is None, f"Delivery prepared with {delivery.forecast_kind!r}"
    assert MethodSlotJob.objects.filter(plant=plant, slot_at=MORNING).exists()
    assert delivery.attempts == 0
    assert delivery.available_at == now + timedelta(seconds=30)
    assert mail.outbox == []


@pytest.mark.parametrize("state", [None, "pending", "running", "retry"])
def test_email_waits_for_the_issue_of_its_update_time(
    method_email: tuple[System, Plant, NotificationDelivery, PlantMethodFacts],
    state: str | None,
) -> None:
    _system, plant, delivery, facts = method_email
    slot = MORNING
    delivery.scheduled_for = slot
    delivery.preparation_deadline = slot + timedelta(minutes=15)
    delivery.save(update_fields=("scheduled_for", "preparation_deadline"))
    if state is not None:
        MethodSlotJob.objects.create(
            plant=plant,
            slot_at=slot,
            available_at=slot,
            status=state,
            lease_token=uuid4() if state == "running" else None,
            lease_expires_at=slot + timedelta(minutes=5) if state == "running" else None,
        )
    now = slot + timedelta(minutes=1)
    assert defer_for_morning_forecast(delivery, now)
    delivery.refresh_from_db()
    assert delivery.available_at == now + timedelta(seconds=30)
    assert delivery.prepared_message is None
    assert delivery.attempts == 0
    selected = issue(facts, TOMORROW, slot, 63, delay=timedelta(minutes=2))
    MethodSlotJob.objects.update_or_create(
        plant=plant,
        slot_at=slot,
        defaults={
            "available_at": slot,
            "status": "succeeded",
            "lease_token": None,
            "lease_expires_at": None,
        },
    )
    prepare_without_wait(delivery, selected.issued_at)
    frozen = NotificationDelivery.objects.get(pk=delivery.pk)
    assert frozen.method_issue_id == selected.pk
    assert frozen.forecast_kind == "current"
    assert frozen.prepared_message is not None
    assert "Newer forecast data" not in frozen.prepared_message["body"]


@pytest.mark.parametrize("state", ["failed", "running", "retry", None])
def test_email_uses_older_issue_when_an_update_will_not_finish_in_time(
    method_email: tuple[System, Plant, NotificationDelivery, PlantMethodFacts],
    state: str | None,
) -> None:
    _system, plant, delivery, facts = method_email
    issue(facts, TOMORROW, SLOT - timedelta(hours=1), 63)
    if state is not None:
        MethodSlotJob.objects.create(
            plant=plant,
            slot_at=MORNING,
            available_at=delivery.preparation_deadline,
            status=state,
            lease_token=uuid4() if state == "running" else None,
            lease_expires_at=delivery.preparation_deadline if state == "running" else None,
        )
    if state in ("running", None):
        issue(facts, TOMORROW, MORNING, 94, delay=SLOT - MORNING + timedelta(minutes=16))
        now = delivery.preparation_deadline + timedelta(minutes=2)
    else:
        now = SLOT
    prepare_without_wait(delivery, now)
    assert delivery.forecast_kind == "saved_complete"
    assert delivery.prepared_message is not None
    assert "Newer forecast data was not available." in delivery.prepared_message["body"]
    assert "09:00 (UTC+3)" in delivery.prepared_message["body"]


def test_email_between_update_times_does_not_wait_for_an_update(
    method_email: tuple[System, Plant, NotificationDelivery, PlantMethodFacts],
) -> None:
    _system, _, delivery, facts = method_email
    selected = issue(facts, TOMORROW, MORNING, 63)
    prepare_without_wait(delivery, SLOT)
    assert delivery.forecast_kind == "current"
    assert delivery.method_issue_id == selected.pk


@pytest.mark.parametrize("edition_index", [0, 1])
@pytest.mark.parametrize("status", [SlotStatus.PENDING, SlotStatus.RUNNING, SlotStatus.RETRY])
def test_email_waits_for_the_morning_update_without_spending_an_attempt(
    method_email: tuple[System, Plant, NotificationDelivery, PlantMethodFacts],
    edition_index: int,
    status: SlotStatus,
) -> None:
    system, plant, delivery, facts = method_email
    selected = morning_sends(system, delivery)[edition_index]
    update = MORNING
    send = update + timedelta(minutes=5 * edition_index)
    selected.scheduled_for = send
    selected.preparation_deadline = send + timedelta(minutes=15)
    selected.save(update_fields=("scheduled_for", "preparation_deadline"))
    schedule = selected.schedule
    schedule.times = ["08:40", "08:45"]
    schedule.save(update_fields=("times",))
    issue(facts, TOMORROW, update - timedelta(hours=1), 61)
    now = send + timedelta(minutes=1)
    job = MethodSlotJob.objects.create(
        plant=plant,
        slot_at=update,
        available_at=now,
        status=status,
        lease_token=uuid4() if status == SlotStatus.RUNNING else None,
        lease_expires_at=send + timedelta(minutes=4) if status == SlotStatus.RUNNING else None,
    )

    assert defer_for_morning_forecast(selected, now)
    selected.refresh_from_db()
    assert selected.available_at == now + timedelta(seconds=30)
    assert selected.attempts == 0
    assert selected.prepared_message is None
    finished = send + timedelta(minutes=12)
    current = issue(facts, TOMORROW, update, 73, delay=finished - update)
    MethodSlotJob.objects.filter(pk=job.pk).update(
        status=SlotStatus.SUCCEEDED, finished_at=finished, lease_token=None, lease_expires_at=None
    )
    prepare_without_wait(selected, finished)
    selected = NotificationDelivery.objects.get(pk=selected.pk)
    assert selected.method_issue_id == current.pk
    assert selected.forecast_kind == "current"
    assert selected.prepared_message is not None
    assert "Newer forecast data" not in selected.prepared_message["body"]
    assert "146.00 MWh" in selected.prepared_message["body"]


@pytest.mark.parametrize("edition_index", [0, 1])
@pytest.mark.parametrize(
    "status", [SlotStatus.FAILED, SlotStatus.STALE, SlotStatus.RETRY, SlotStatus.SUCCEEDED, None]
)
def test_email_uses_the_saved_issue_when_the_morning_update_is_unavailable(
    method_email: tuple[System, Plant, NotificationDelivery, PlantMethodFacts],
    edition_index: int,
    status: SlotStatus | None,
) -> None:
    system, plant, delivery, facts = method_email
    selected = morning_sends(system, delivery)[edition_index]
    send = selected.scheduled_for
    update = MORNING
    older = issue(facts, TOMORROW, update - timedelta(hours=1), 61)
    if status is not None:
        MethodSlotJob.objects.create(
            plant=plant,
            slot_at=update,
            available_at=selected.preparation_deadline,
            status=status,
        )
    prepare_without_wait(selected, send + timedelta(minutes=1))
    selected.refresh_from_db()
    assert selected.method_issue_id == older.pk
    assert selected.forecast_kind == "saved_complete"
    assert selected.prepared_message is not None
    assert "Newer forecast data was not available." in selected.prepared_message["body"]


@pytest.mark.parametrize("edition_index", [0, 1])
@pytest.mark.parametrize("status", list(CollectionJobStatus))
def test_provider_job_status_does_not_delay_the_email(
    method_email: tuple[System, Plant, NotificationDelivery, PlantMethodFacts],
    edition_index: int,
    status: CollectionJobStatus,
) -> None:
    system, _, delivery, _ = method_email
    selected = morning_sends(system, delivery)[edition_index]
    send = selected.scheduled_for
    CollectionJob.objects.create(
        binding=system.binding,
        scheduled_for=send,
        available_at=send,
        target_date=TOMORROW,
        status=status,
        lease_token=uuid4() if status == CollectionJobStatus.RUNNING else None,
        lease_expires_at=send + timedelta(minutes=4)
        if status == CollectionJobStatus.RUNNING
        else None,
    )
    prepare_without_wait(selected, send + timedelta(minutes=1))
