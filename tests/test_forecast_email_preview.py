from datetime import timedelta
from io import StringIO
from types import SimpleNamespace
from uuid import uuid4

import pytest
from allauth.account.models import EmailAddress
from django.core import mail
from django.core.mail import EmailMultiAlternatives
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import Client
from django.utils import timezone
from dramatiq import Worker
from dramatiq.brokers.stub import StubBroker

from pyracast.method_forecasts.models import MethodSlotJob, SlotStatus
from pyracast.notifications import runtime
from pyracast.notifications.models import (
    DeliveryRecipient,
    NotificationDelivery,
    PreparedMessageKind,
    ReminderSchedule,
)
from pyracast.notifications.send_window import REGULAR_WAIT
from pyracast.notifications.stops import forecast_stop_url
from pyracast.orchestration import dispatcher
from pyracast.orchestration.kinds import REMINDER
from pyracast.plants.models import MethodIssue, Plant, PlantMethodFacts
from pyracast.regions.models import Region, RegionStatus
from tests.support.domain import System
from tests.support.method_email import METHOD, MORNING, TODAY, TOMORROW, issue
from tests.support.method_email import local_mail as local_mail
from tests.support.method_email import method_email as method_email
from tests.support.notifications import SLOT, attached_sheet

pytestmark = pytest.mark.django_db(transaction=True)
ADDRESS = "operator@example.com"


def assert_preview_matches(
    preview: EmailMultiAlternatives,
    expected: EmailMultiAlternatives,
    delivery: NotificationDelivery,
) -> None:
    stop_url = forecast_stop_url(delivery)
    preview_url = stop_url.rsplit("=", 1)[0] + "=preview"
    assert preview.subject == expected.subject
    assert preview_url in preview.body
    assert preview.body.replace(preview_url, stop_url) == expected.body
    [(html, mime)] = preview.alternatives
    [(expected_html, expected_mime)] = expected.alternatives
    assert preview_url in str(html)
    assert (str(html).replace(preview_url, stop_url), mime) == (expected_html, expected_mime)


@pytest.mark.parametrize(
    ("reason", "code"),
    [
        ("user", 2),
        ("member", 2),
        ("address", 2),
        ("unverified", 2),
        ("secondary", 2),
        ("malformed", 2),
        ("schedule", 1),
        ("plant", 1),
        ("trashed", 1),
        ("approval", 1),
        ("future", 2),
        ("naive", 2),
        ("date", 2),
    ],
)
def test_preview_refuses_invalid_inputs_before_sending(
    method_email: tuple[System, Plant, NotificationDelivery, PlantMethodFacts],
    reason: str,
    code: int,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pyracast.notifications.management.commands.preview_forecast_email import Command

    system, plant, _, _ = method_email
    monkeypatch.setattr(timezone, "now", lambda: SLOT)
    address = "Operator <operator@example.com>" if reason == "malformed" else ADDRESS
    EmailAddress.objects.create(
        user=system.admin,
        email=address,
        primary=reason != "secondary",
        verified=reason != "unverified",
    )
    if reason == "schedule":
        ReminderSchedule.objects.filter(region=system.region).delete()
    if reason == "trashed":
        Region.objects.filter(pk=plant.region_id).update(deleted_at=SLOT)
    if reason == "approval":
        Region.objects.filter(pk=plant.region_id).update(status=RegionStatus.PENDING)
    at = {
        "future": (SLOT + timedelta(seconds=1)).isoformat(),
        "naive": SLOT.replace(tzinfo=None).isoformat(),
        "date": "not-a-date",
    }.get(reason, SLOT.isoformat())
    username = {"user": "no-user", "member": system.member.username}.get(
        reason, system.admin.username
    )
    with pytest.raises(CommandError) as rejected:
        call_command(
            Command(),
            "--username",
            username,
            "--plant-id",
            str(-1 if reason == "plant" else plant.pk),
            "--to",
            "elsewhere@example.com" if reason == "address" else address,
            "--at",
            at,
        )
    assert rejected.value.returncode == code
    if reason in {"plant", "trashed"}:
        assert str(rejected.value) == "Plant not found."
    assert not getattr(mail, "outbox", [])


@pytest.mark.parametrize("given_at", [False, True])
def test_preview_composes_the_same_mail_to_one_verified_address_without_writes(
    method_email: tuple[System, Plant, NotificationDelivery, PlantMethodFacts],
    given_at: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from django.db import connection
    from django.test.utils import CaptureQueriesContext

    from pyracast.notifications.mail import render_message
    from pyracast.notifications.management.commands.preview_forecast_email import Command
    from pyracast.notifications.preparation import compose

    system, plant, delivery, facts = method_email
    monkeypatch.setattr(timezone, "now", lambda: SLOT)
    EmailAddress.objects.create(user=system.admin, email=ADDRESS, primary=True, verified=True)
    today = issue(facts, TODAY, SLOT - timedelta(days=1), 60)
    tomorrow = issue(facts, TOMORROW, SLOT, 75)
    models = (NotificationDelivery, DeliveryRecipient, MethodIssue)
    before = [model.objects.count() for model in models]
    output = StringIO()
    arguments = ["--at", SLOT.isoformat(), "--language", "tr"] if given_at else []
    with CaptureQueriesContext(connection) as queries:
        call_command(
            Command(),
            "--username",
            system.admin.username,
            "--plant-id",
            str(plant.pk),
            "--to",
            ADDRESS.upper(),
            *arguments,
            stdout=output,
        )
    assert not any(q["sql"].split(maxsplit=1)[0] in {"INSERT", "UPDATE", "DELETE"} for q in queries)
    assert [model.objects.count() for model in models] == before
    (preview,) = mail.outbox
    assert isinstance(preview, EmailMultiAlternatives)
    assert preview.to == [ADDRESS.upper()]
    assert preview.cc == preview.bcc == []
    assert preview.extra_headers["Message-ID"].startswith("<preview.")
    if given_at:
        delivery.language = "tr"
    prepared = compose(delivery, SLOT)
    expected = render_message(
        delivery,
        prepared.context,
        prepared_at=SLOT,
        stale=prepared.kind == PreparedMessageKind.SAVED_COMPLETE,
    )
    assert_preview_matches(preview, expected, delivery)
    client = Client()
    assert (
        client.post(
            "/api/forecast-email/stop/",
            {"token": "preview", "address": ADDRESS},
            content_type="application/json",
        ).status_code
        == 404
    )
    assert not ReminderSchedule.objects.get(pk=delivery.schedule_id).stopped_recipients
    assert attached_sheet(preview)["C7"].value == 150
    assert str(today.pk) in output.getvalue()
    assert str(tomorrow.pk) in output.getvalue()
    assert str(preview.subject) in output.getvalue()


def test_preview_uses_the_past_slots_preparation_time(
    method_email: tuple[System, Plant, NotificationDelivery, PlantMethodFacts],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pyracast.notifications.mail import render_message
    from pyracast.notifications.preparation import compose

    system, plant, scheduled, facts = method_email
    issue(facts, TOMORROW, MORNING, 75, reference=MORNING)
    monkeypatch.setattr(timezone, "now", lambda: SLOT + timedelta(hours=27))
    EmailAddress.objects.create(user=system.admin, email=ADDRESS, primary=True, verified=True)

    call_command(
        "preview_forecast_email",
        "--username",
        system.admin.username,
        "--plant-id",
        str(plant.pk),
        "--to",
        ADDRESS,
        "--at",
        SLOT.isoformat(),
    )

    (preview,) = mail.outbox
    stale_notice = "The forecast could not be updated."
    assert stale_notice not in preview.body
    assert stale_notice not in [cell.value for cell in attached_sheet(preview)["A"]]
    delivery = NotificationDelivery(
        schedule=scheduled.schedule,
        region_revision=scheduled.region_revision,
        language=scheduled.language,
        scheduled_for=SLOT,
        available_at=SLOT,
        preparation_deadline=scheduled.preparation_deadline,
    )
    prepared = compose(delivery, SLOT, plant=plant)
    expected = render_message(
        delivery,
        prepared.context,
        prepared_at=SLOT,
        stale=prepared.kind == PreparedMessageKind.SAVED_COMPLETE,
    )
    assert preview.subject == expected.subject
    assert preview.body == expected.body


def test_dispatch_sends_the_update_issue_and_preview_runs_without_waiting(
    method_email: tuple[System, Plant, NotificationDelivery, PlantMethodFacts],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from django.test import override_settings

    system, plant, original, facts = method_email
    original.delete()
    issued = issue(facts, TOMORROW, MORNING, 65, reference=MORNING, continuous_daylight=True)
    job = MethodSlotJob.objects.get(plant=plant, slot_at=issued.reference_at)
    monkeypatch.setattr(timezone, "now", lambda: SLOT)
    monkeypatch.setattr(runtime, "datetime", SimpleNamespace(now=lambda _: SLOT))
    broker = StubBroker()
    monkeypatch.setattr(dispatcher, "make_broker", lambda: broker)
    call_command("dispatch")

    worker = Worker(broker, queues={REMINDER.queue}, worker_threads=1, worker_timeout=100)
    worker.start()
    try:
        broker.join(REMINDER.queue, timeout=10000, fail_fast=True)
        worker.join()
    finally:
        worker.stop()
        broker.close()
    delivery = NotificationDelivery.objects.get(schedule=original.schedule, scheduled_for=SLOT)
    assert delivery.status == "sent"
    assert delivery.method_issue_id == issued.pk
    (message,) = mail.outbox
    assert attached_sheet(message)["C7"].value == 1560
    assert "The forecast could not be updated." not in message.body

    EmailAddress.objects.create(user=system.admin, email=ADDRESS, primary=True, verified=True)
    job.status = SlotStatus.RUNNING
    job.attempts = 0
    job.finished_at = None
    job.lease_token = uuid4()
    job.lease_expires_at = SLOT + timedelta(minutes=5)
    job.save(update_fields=("status", "attempts", "finished_at", "lease_token", "lease_expires_at"))
    args = (
        "--username",
        system.admin.username,
        "--plant-id",
        str(plant.pk),
        "--to",
        ADDRESS,
        "--at",
        SLOT.isoformat(),
    )
    console = StringIO()
    backend = {
        "default": {
            "BACKEND": "django.core.mail.backends.console.EmailBackend",
            "OPTIONS": {"stream": console},
        }
    }
    output = StringIO()
    with override_settings(MAILERS=backend):
        call_command("preview_forecast_email", *args, stdout=output)
        assert "update is still pending" in output.getvalue()
        output = StringIO()
        monkeypatch.setattr(timezone, "now", lambda: SLOT + REGULAR_WAIT)
        call_command("preview_forecast_email", *args, stdout=output)
        assert "update is still pending" not in output.getvalue()
    assert console.getvalue().count(f"To: {ADDRESS}\n") == 2
    assert NotificationDelivery.objects.count() == 1


def test_preview_matches_the_frozen_email_without_selecting_a_series(
    method_email: tuple[System, Plant, NotificationDelivery, PlantMethodFacts],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from django.db import connection, transaction
    from django.test.utils import CaptureQueriesContext

    from pyracast.notifications.mail import build_message
    from tests.support.notifications import prepare_without_wait

    system, plant, delivery, facts = method_email
    monkeypatch.setattr(timezone, "now", lambda: SLOT)
    EmailAddress.objects.create(user=system.admin, email=ADDRESS, primary=True, verified=True)
    issue(facts, TODAY, SLOT - timedelta(days=1), 60)
    issue(facts, TOMORROW, SLOT, 75)

    with transaction.atomic():
        prepare_without_wait(delivery, SLOT)
        expected = build_message(delivery)
        transaction.set_rollback(True)

    with CaptureQueriesContext(connection) as queries:
        call_command(
            "preview_forecast_email",
            "--username",
            system.admin.username,
            "--plant-id",
            str(plant.pk),
            "--to",
            ADDRESS,
            "--at",
            SLOT.isoformat(),
            stdout=StringIO(),
        )
    assert not any(q["sql"].split(maxsplit=1)[0] in {"INSERT", "UPDATE", "DELETE"} for q in queries)
    (preview,) = mail.outbox
    assert isinstance(preview, EmailMultiAlternatives)
    assert_preview_matches(preview, expected, delivery)
    assert list(attached_sheet(preview).values) == list(attached_sheet(expected).values)


def test_preview_rejects_a_series_option(
    method_email: tuple[System, Plant, NotificationDelivery, PlantMethodFacts],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant, _, _ = method_email
    monkeypatch.setattr(timezone, "now", lambda: SLOT)
    EmailAddress.objects.create(user=system.admin, email=ADDRESS, primary=True, verified=True)
    with pytest.raises(CommandError, match="unrecognized arguments: --series"):
        call_command(
            "preview_forecast_email",
            "--username",
            system.admin.username,
            "--plant-id",
            str(plant.pk),
            "--to",
            ADDRESS,
            "--series",
            METHOD.value,
            stdout=StringIO(),
        )
    assert not getattr(mail, "outbox", [])
