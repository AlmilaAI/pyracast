from datetime import datetime, timedelta
from types import SimpleNamespace
from uuid import uuid4

import pytest
from django.conf import LazySettings
from django.core import mail
from django.utils import timezone
from dramatiq import Actor, Message
from dramatiq.brokers.stub import StubBroker

from pyracast.accounts.authorization import Member as WorkspaceMember
from pyracast.background import clock as job_clock
from pyracast.forecast_method.contract import Member
from pyracast.forecasts.models import CollectionJob
from pyracast.method_forecasts.gate import gate_run
from pyracast.method_forecasts.models import MethodSlotJob
from pyracast.method_forecasts.runtime import deliver_method_issue
from pyracast.notifications import runtime as reminders
from pyracast.notifications.jobs import process_notification
from pyracast.notifications.models import NotificationDelivery, ReminderSchedule
from pyracast.notifications.operations import configure_reminders
from pyracast.orchestration.dispatcher import phases
from pyracast.orchestration.kinds import METHOD_ISSUE, REMINDER, register_actors
from pyracast.plants.models import Plant
from tests.support.method_email import issue
from tests.support.method_email import local_mail as local_mail
from tests.support.method_issues import (
    SLOT,
    enroll,
    fake_version,
    neutral_plant,
    pending_slot,
    recorded_access,
    weather_transport,
)
from tests.support.morning import hold_run, weather
from tests.support.notifications import member_set

pytestmark = pytest.mark.django_db(transaction=True)

EARLY = SLOT - timedelta(hours=1)
MORNING = SLOT.replace(hour=5, minute=40)
EARLY_SEND = MORNING - timedelta(minutes=10)
DISPATCH_LAG = timedelta(seconds=5)
TOMORROW = SLOT.date() + timedelta(days=1)
SAVED_FORECAST_LINE = "Newer forecast data was not available."


@pytest.fixture
def morning_plant(monkeypatch: pytest.MonkeyPatch, settings: LazySettings) -> Plant:
    monkeypatch.setattr(job_clock, "time", SimpleNamespace(monotonic=lambda: 0.0))
    system, plant = neutral_plant(monkeypatch)
    facts = enroll(system, plant, monkeypatch)
    recorded_access(monkeypatch, settings)
    weather_transport(monkeypatch, weather)
    fake_version(monkeypatch)
    system.member.email = "default@example.com"
    system.member.save(update_fields=("email",))
    configure_reminders(
        WorkspaceMember(system.member),
        system.tenant.pk,
        system.region.pk,
        expected_member_set=member_set(system.tenant.pk),
        language="en",
        enabled=True,
        recipients=[system.member.email],
        times=["09:00", "10:00"],
        now=EARLY_SEND - timedelta(minutes=1),
    )
    issue(facts, TOMORROW, MORNING - timedelta(days=1), 50)
    return plant


def cycle(
    actors: dict[str, Actor[[int], None]], monkeypatch: pytest.MonkeyPatch, now: datetime
) -> None:
    monkeypatch.setattr(timezone, "now", lambda: now)
    clock = SimpleNamespace(now=lambda _: now)
    monkeypatch.setattr(reminders, "datetime", clock)
    for _, dispatch in phases(actors, now):
        dispatch()


def run_next_slot(broker: StubBroker) -> None:
    queue = broker.queues[METHOD_ISSUE.queue]
    for _ in range(queue.qsize()):
        message = Message.decode(queue.get_nowait())
        broker.get_actor(message.actor_name)(*message.args)


def queued_reminder(broker: StubBroker, slot: datetime, now: datetime) -> NotificationDelivery:
    queue = broker.queues[REMINDER.queue]
    delivery_id = int(Message.decode(queue.get_nowait()).args[0])
    assert NotificationDelivery.objects.get(pk=delivery_id).scheduled_for == slot
    process_notification(delivery_id, now)
    return NotificationDelivery.objects.get(pk=delivery_id)


def test_a_reminder_waits_for_the_next_cycle_when_its_update_time_crosses_the_cutoff(
    morning_plant: Plant, monkeypatch: pytest.MonkeyPatch
) -> None:
    plant = morning_plant
    ReminderSchedule.objects.filter(region=plant.region).update(times=["08:30", "08:40"])
    send = update = MORNING
    cutoff = update - timedelta(seconds=1)
    after = send + timedelta(seconds=1)
    published: list[str] = []

    class RecordingBroker(StubBroker):
        def enqueue[Result](
            self, message: Message[Result], *, delay: int | None = None
        ) -> Message[Result]:
            published.append(message.actor_name)
            return super().enqueue(message, delay=delay)

    broker = RecordingBroker()
    actors = register_actors(broker)
    early_send = EARLY_SEND
    cycle(actors, monkeypatch, early_send)
    run_next_slot(broker)
    assert queued_reminder(broker, early_send, early_send).status == "sent"
    published.clear()

    now = cutoff
    monkeypatch.setattr(timezone, "now", lambda: now)
    monkeypatch.setattr(reminders, "datetime", SimpleNamespace(now=lambda _: now))
    for name, dispatch in phases(actors, cutoff):
        dispatch()
        if name == "method":
            now = after

    assert not NotificationDelivery.objects.filter(scheduled_for=send).exists()
    assert not MethodSlotJob.objects.filter(plant=plant, slot_at=update).exists()
    assert REMINDER.actor not in published

    cycle(actors, monkeypatch, after)
    assert MethodSlotJob.objects.filter(plant=plant, slot_at=update).exists()
    job = MethodSlotJob.objects.get(plant=plant, slot_at=update)
    assert (
        Message.decode(broker.queues[METHOD_ISSUE.queue].get_nowait()).actor_name
        == "collect_morning_weather"
    )
    assert Message.decode(broker.queues[METHOD_ISSUE.queue].get_nowait()).args == (job.pk,)
    assert published.index(METHOD_ISSUE.actor) < published.index(REMINDER.actor)
    delivery = queued_reminder(broker, send, after)
    assert (delivery.status, delivery.attempts, delivery.method_issue_id) == ("pending", 0, None)
    assert delivery.available_at == after + timedelta(seconds=30)
    assert delivery.forecast_kind == ""
    assert len(mail.outbox) == 1
    assert SAVED_FORECAST_LINE not in mail.outbox[0].body


@pytest.mark.parametrize("fault", ["disabled", "quota-one"])
def test_both_morning_emails_send_the_current_forecast_during_provider_faults(
    morning_plant: Plant, monkeypatch: pytest.MonkeyPatch, fault: str
) -> None:
    plant = morning_plant
    binding = plant.region.approved_binding
    assert binding is not None
    account = binding.provider_account
    changes = {"enabled": False} if fault == "disabled" else {"daily_quota": 1}
    type(account).objects.filter(pk=account.pk).update(**changes)
    broker = StubBroker()
    actors = register_actors(broker)
    cycle(actors, monkeypatch, MORNING + DISPATCH_LAG)
    assert MethodSlotJob.objects.filter(plant=plant, slot_at=MORNING).exists()
    run_next_slot(broker)
    deliveries = []
    for send in (MORNING + timedelta(minutes=20), MORNING + timedelta(minutes=80)):
        send_time = send + DISPATCH_LAG
        cycle(actors, monkeypatch, send_time)
        deliveries.append(queued_reminder(broker, send, send_time))

    assert [delivery.status for delivery in deliveries] == ["sent", "sent"]
    assert [delivery.forecast_kind for delivery in deliveries] == ["current", "current"]
    for delivery in deliveries:
        assert delivery.method_issue is not None
        assert (delivery.method_issue.slot_at, delivery.method_issue.target_date) == (
            MORNING,
            TOMORROW,
        )
        assert MethodSlotJob.objects.get(plant=plant, slot_at=MORNING).status == "succeeded"
    assert len(mail.outbox) == 2
    assert all(SAVED_FORECAST_LINE not in message.body for message in mail.outbox)


@pytest.mark.parametrize("result", ["succeeded", "failed"])
def test_late_morning_email_waits_for_its_running_forecast_and_uses_the_outcome(
    morning_plant: Plant, monkeypatch: pytest.MonkeyPatch, result: str
) -> None:
    plant = morning_plant
    binding = plant.region.approved_binding
    assert binding is not None
    account = binding.provider_account
    if result == "succeeded":
        type(account).objects.filter(pk=account.pk).update(daily_quota=1)
    else:
        CollectionJob.objects.create(
            binding=binding,
            scheduled_for=EARLY,
            available_at=EARLY,
            target_date=TOMORROW,
            status="succeeded",
        )
    broker = StubBroker()
    actors = register_actors(broker)
    ReminderSchedule.objects.filter(region=plant.region).update(times=["08:30", "08:45"])
    early_send = EARLY_SEND
    early_now = early_send + DISPATCH_LAG
    cycle(actors, monkeypatch, early_now)
    run_next_slot(broker)
    early_delivery = queued_reminder(broker, early_send, early_now)
    assert early_delivery.status == "sent"
    assert early_delivery.method_issue_id is not None
    assert len(mail.outbox) == 1

    job = pending_slot(plant, MORNING)
    job.status = "running"
    job.lease_token = uuid4()
    job.lease_expires_at = MORNING + timedelta(minutes=15)
    job.save(update_fields=("status", "lease_token", "lease_expires_at"))
    send = MORNING + timedelta(minutes=5)
    send_time = send + DISPATCH_LAG
    cycle(actors, monkeypatch, send_time)
    delivery = queued_reminder(broker, send, send_time)

    assert (delivery.status, delivery.attempts, delivery.available_at) == (
        "pending",
        0,
        send_time + timedelta(seconds=30),
    )
    assert len(mail.outbox) == 1

    finished = MORNING + timedelta(minutes=15, seconds=5)
    monkeypatch.setattr(timezone, "now", lambda: finished)
    if result == "succeeded":
        for member in Member:
            hold_run(member, gate_run(member, MORNING), finished)
        deliver_method_issue(job.pk)
    else:
        MethodSlotJob.objects.filter(pk=job.pk).update(
            status=result, finished_at=finished, lease_token=None, lease_expires_at=None
        )
    job.refresh_from_db()
    assert job.status == result
    cycle(actors, monkeypatch, finished)
    delivery = queued_reminder(broker, send, finished)
    assert delivery.status == "sent"
    assert delivery.method_issue is not None
    assert len(mail.outbox) == 2
    if result == "succeeded":
        assert delivery.forecast_kind == "current"
        assert (delivery.method_issue.slot_at, delivery.method_issue.target_date) == (
            MORNING,
            TOMORROW,
        )
        assert SAVED_FORECAST_LINE not in mail.outbox[1].body
    else:
        assert delivery.forecast_kind == "saved_complete"
        assert delivery.method_issue_id == early_delivery.method_issue_id
        assert SAVED_FORECAST_LINE in mail.outbox[1].body
