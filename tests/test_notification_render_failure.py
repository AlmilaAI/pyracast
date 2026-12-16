from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest
from django.conf import settings
from django.core.mail import EmailMessage, EmailMultiAlternatives
from django.db import OperationalError
from django.template import TemplateSyntaxError, loader

from pyracast.forecasts.models import ForecastSnapshot
from pyracast.mail.errors import NotSentError
from pyracast.notifications import jobs
from pyracast.notifications.models import NotificationDelivery
from pyracast.notifications.operations import recipient_limit
from pyracast.notifications.preparation import prepare_delivery
from pyracast.notifications.scheduler import enqueue_due
from tests.support.method_email import TODAY, TOMORROW, enroll_reminder, issue
from tests.support.notification_transmission import replying
from tests.support.notifications import SLOT, configured, prepare_without_wait, ready

pytestmark = pytest.mark.django_db(transaction=True)


@pytest.mark.parametrize(
    "renderer",
    [
        "pyracast.notifications.jobs.build_message",
        "pyracast.notifications.preparation.render_message",
    ],
)
def test_unexpected_render_failure_sends_a_frozen_plain_unavailable_notice(
    renderer: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, _ = configured()
    facts = enroll_reminder(system, monkeypatch)
    issue(facts, TODAY, SLOT - timedelta(days=1), 40)
    issue(facts, TOMORROW, SLOT - timedelta(hours=1), 50)
    (delivery_id,) = enqueue_due(SLOT)
    delivery = NotificationDelivery.objects.get(pk=delivery_id)

    def broken(*args: object, **kwargs: object) -> EmailMultiAlternatives:
        raise RuntimeError("The shared renderer cannot be used.")

    monkeypatch.setattr(renderer, broken)
    messages: list[EmailMessage] = []

    def refuse_first(message: EmailMessage) -> None:
        messages.append(message)
        if len(messages) == 1:
            raise NotSentError

    with replying(refuse_first):
        delivered = jobs.process_notification(delivery.pk, SLOT)
        assert not delivered
        delivery.refresh_from_db()
        prepared = delivery.prepared_message
        assert prepared is not None
        assert delivery.status == "retry"
        assert delivery.forecast_kind == "unavailable"
        assert prepared["format"] == "plain"
        assert delivery.snapshot_id is None
        delivered = jobs.process_notification(delivery.pk, delivery.available_at)
        assert delivered
    delivery.refresh_from_db()
    assert delivery.prepared_message == prepared
    assert delivery.status == "sent"
    assert len(messages) == 2
    assert messages[0].body == messages[1].body
    assert "This email contains no figures." in messages[0].body
    assert not messages[0].attachments
    assert delivery.method_issue_id is None
    assert delivery.today_issue_id is None


def test_a_broken_html_template_still_sends_the_same_frozen_plain_notice_on_retry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    delivery = ready()
    region = delivery.schedule.region
    notice = (
        "Site\nWorkspace: Tenant\n\n"
        "The forecast for Wednesday 11 November 2026 could not be prepared. This email contains "
        "no figures.\n\nOpen plant in Pyracast:\n"
        f"{settings.PYRACAST_PUBLIC_ORIGIN}/app/w/{region.tenant_id}/plants/{region.pk}/forecast/"
        "\n\n--\nForecast email of Site in Tenant. The workspace's administrators manage who "
        "receives it."
    )
    load = loader.get_template

    def failing(name: str, using: str | None = None) -> object:
        if name.endswith(".html"):
            raise TemplateSyntaxError(f"{name} cannot be parsed.")
        return load(name, using=using)

    monkeypatch.setattr(loader, "get_template", failing)
    messages: list[EmailMessage] = []

    def refuse_first(message: EmailMessage) -> None:
        messages.append(message)
        if len(messages) == 1:
            raise NotSentError

    with replying(refuse_first):
        delivered = jobs.process_notification(delivery.pk, SLOT)
        assert not delivered
        delivery.refresh_from_db()
        prepared = delivery.prepared_message
        assert delivery.status == "retry"
        assert prepared == {
            "format": "plain",
            "subject": "Site: no forecast for Wed 11 Nov · Tenant",
            "body": notice,
        }
        delivered = jobs.process_notification(delivery.pk, delivery.available_at)
        assert delivered
    delivery.refresh_from_db()
    assert delivery.prepared_message == prepared
    assert delivery.status == "sent"
    assert [(message.subject, message.body) for message in messages] == [
        ("Site: no forecast for Wed 11 Nov · Tenant", notice)
    ] * 2
    assert not any(getattr(message, "alternatives", None) for message in messages)


def test_database_failure_during_preparation_spends_one_attempt_and_retries_after_the_lease(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    delivery = ready()
    failures = [OperationalError("The database cannot prepare the message.")]

    def unavailable_once(record: NotificationDelivery, now: datetime) -> None:
        if failures:
            raise failures.pop()
        prepare_delivery(record, now)

    monkeypatch.setattr(jobs, "prepare_delivery", unavailable_once)
    monkeypatch.setattr("pyracast.background.clock.time", SimpleNamespace(monotonic=lambda: 0.0))
    with replying(lambda _: None) as sent:
        with pytest.raises(OperationalError):
            jobs.process_notification(delivery.pk, SLOT)
        delivery.refresh_from_db()
        assert (delivery.status, delivery.attempts, delivery.prepared_message) == (
            "sending",
            1,
            None,
        )
        lease_end = delivery.lease_expires_at
        assert lease_end is not None
        assert jobs.pending_notification_ids(lease_end - timedelta(microseconds=1)) == []
        assert jobs.pending_notification_ids(lease_end) == [delivery.pk]
        delivered = jobs.process_notification(delivery.pk, lease_end)
        assert not delivered
        delivery.refresh_from_db()
        assert (delivery.status, delivery.last_error) == ("retry", "interrupted_connection")
        delivered = jobs.process_notification(delivery.pk, delivery.available_at)
        assert delivered
    delivery.refresh_from_db()
    assert (delivery.status, delivery.attempts) == ("sent", 2)
    assert len(sent) == 1


def test_render_failure_on_retry_keeps_the_prepared_forecast_vintage(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    delivery = ready()
    prepare_without_wait(delivery, SLOT)
    delivery.snapshot = ForecastSnapshot.objects.get(
        binding__region_id=delivery.schedule.region_id,
        binding__region_revision=delivery.region_revision,
    )
    delivery.save(update_fields=("snapshot",))
    prepared = delivery.prepared_message
    assert isinstance(prepared, dict)
    assert delivery.snapshot_id is not None

    def broken(*args: object, **kwargs: object) -> EmailMultiAlternatives:
        raise RuntimeError("Rendering became unavailable after the slot was prepared.")

    monkeypatch.setattr(jobs, "build_message", broken)
    delivered = jobs.process_notification(delivery.pk, SLOT)
    assert delivered
    stored = NotificationDelivery.objects.get(pk=delivery.pk)
    assert stored.status == "sent"
    assert stored.snapshot_id == delivery.snapshot_id
    assert isinstance(stored.prepared_message, dict)
    assert stored.prepared_message["format"] == "plain"
    assert (stored.forecast_kind, stored.forecast_complete, stored.prepared_at) == (
        "unavailable",
        None,
        delivery.prepared_at,
    )


def test_a_plain_retry_drops_the_same_day_link_and_keeps_the_prepared_day_ahead_issue(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, _ = configured()
    facts = enroll_reminder(system, monkeypatch)
    today = issue(facts, TODAY, SLOT - timedelta(days=1), 40)
    tomorrow = issue(facts, TOMORROW, SLOT - timedelta(hours=1), 50)
    (delivery_id,) = enqueue_due(SLOT)
    delivery = NotificationDelivery.objects.get(pk=delivery_id)
    prepare_without_wait(delivery, SLOT)
    delivery.refresh_from_db()
    assert delivery.today_issue_id == today.pk
    assert delivery.method_issue_id == tomorrow.pk

    def broken(*args: object, **kwargs: object) -> EmailMultiAlternatives:
        raise RuntimeError("The prepared figures could not be rendered.")

    monkeypatch.setattr(jobs, "build_message", broken)
    delivered = jobs.process_notification(delivery.pk, SLOT)
    assert delivered
    delivery.refresh_from_db()
    assert delivery.status == "sent"
    assert delivery.forecast_kind == "unavailable"
    assert delivery.prepared_message is not None
    assert delivery.prepared_message["format"] == "plain"
    assert delivery.method_issue_id == tomorrow.pk
    assert delivery.today_issue_id is None


def test_render_failure_of_a_message_without_a_preparation_time_dates_it_at_its_slot(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    delivery = ready()
    prepare_without_wait(delivery, SLOT)
    delivery.forecast_kind, delivery.forecast_complete, delivery.prepared_at = "", None, None
    delivery.save()

    def broken(*args: object, **kwargs: object) -> EmailMultiAlternatives:
        raise RuntimeError("Rendering became unavailable after the slot was prepared.")

    monkeypatch.setattr(jobs, "build_message", broken)
    delivered = jobs.process_notification(delivery.pk, SLOT)
    assert delivered
    stored = NotificationDelivery.objects.get(pk=delivery.pk)
    assert (stored.status, stored.forecast_kind, stored.prepared_at) == (
        "sent",
        "unavailable",
        delivery.scheduled_for,
    )


def test_forecast_published_during_claim_lock_wait_is_available_to_preparation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, _ = configured()
    facts = enroll_reminder(system, monkeypatch)
    older = issue(facts, TOMORROW, SLOT - timedelta(hours=1), 50)
    newer = issue(facts, TOMORROW, SLOT, 75, delay=timedelta(minutes=1))
    delivery_id = enqueue_due(SLOT)[0]
    clock = [0.0]
    monkeypatch.setattr(
        "pyracast.background.clock.time", SimpleNamespace(monotonic=lambda: clock[0])
    )

    def wait_for_lock(*, lock: bool = False) -> int:
        clock[0] = 120
        return recipient_limit(lock=lock)

    monkeypatch.setattr(jobs, "recipient_limit", wait_for_lock)
    delivered = jobs.process_notification(delivery_id, SLOT)
    assert delivered
    delivery = NotificationDelivery.objects.get(pk=delivery_id)
    assert delivery.method_issue_id == newer.pk != older.pk
