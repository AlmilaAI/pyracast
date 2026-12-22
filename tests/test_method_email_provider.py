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
from pyracast.notifications.models import NotificationDelivery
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
SAVED_FORECAST_LINE = "The forecast could not be updated."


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


@pytest.mark.parametrize("fault", ["disabled", "quota-one"])
def test_the_email_sends_the_current_forecast_during_provider_faults(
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
    cycle(actors, monkeypatch, SLOT + DISPATCH_LAG)
    delivery = queued_reminder(broker, SLOT, SLOT + DISPATCH_LAG)

    assert (delivery.status, delivery.forecast_kind) == ("sent", "current")
    assert delivery.method_issue is not None
    assert (delivery.method_issue.slot_at, delivery.method_issue.target_date) == (
        MORNING,
        TOMORROW,
    )
    assert MethodSlotJob.objects.get(plant=plant, slot_at=MORNING).status == "succeeded"
    (message,) = mail.outbox
    assert SAVED_FORECAST_LINE not in message.body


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
    job = pending_slot(plant, MORNING)
    job.status = "running"
    job.lease_token = uuid4()
    job.lease_expires_at = SLOT + timedelta(minutes=10)
    job.save(update_fields=("status", "lease_token", "lease_expires_at"))
    send = SLOT
    send_time = send + DISPATCH_LAG
    cycle(actors, monkeypatch, send_time)
    delivery = queued_reminder(broker, send, send_time)

    assert (delivery.status, delivery.attempts, delivery.available_at) == (
        "pending",
        0,
        send_time + timedelta(seconds=30),
    )
    assert not mail.outbox

    finished = SLOT + timedelta(minutes=10, seconds=5)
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
    (message,) = mail.outbox
    if result == "succeeded":
        assert delivery.forecast_kind == "current"
        assert (delivery.method_issue.slot_at, delivery.method_issue.target_date) == (
            MORNING,
            TOMORROW,
        )
        assert SAVED_FORECAST_LINE not in message.body
    else:
        assert delivery.forecast_kind == "saved_complete"
        assert delivery.method_issue.slot_at == MORNING - timedelta(days=1)
        assert SAVED_FORECAST_LINE in mail.outbox[1].body
