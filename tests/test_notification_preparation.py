from datetime import datetime, timedelta

import pytest
from django.core import mail
from django.core.mail import EmailMessage

from pyracast.accounts.authorization import Member
from pyracast.connections.models import ProviderAccount
from pyracast.forecasts.models import (
    CollectionJob,
)
from pyracast.mail.errors import NotSentError
from pyracast.notifications.jobs import process_notification
from pyracast.notifications.models import NotificationDelivery
from pyracast.notifications.operations import configure_reminders
from pyracast.notifications.scheduler import enqueue_due
from pyracast.notifications.send_window import PREPARATION_GRACE
from pyracast.regions.models import Region
from tests.support.domain import NOW, System
from tests.support.method_email import MORNING, TOMORROW, enroll_reminder, issue
from tests.support.notification_transmission import replying
from tests.support.notifications import (
    SLOT,
    configured,
    member_set,
    reminder_schedule_payload,
    saved,
    schedule_addresses,
)

pytestmark = pytest.mark.django_db(transaction=True)


def test_missing_due_job_waits_only_to_fixed_deadline_then_sends_honest_unavailable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, schedule = configured()
    enroll_reminder(system, monkeypatch)
    schedule.times = ["08:40"]
    schedule.save(update_fields=("times",))
    delivery_id = enqueue_due(MORNING)[0]
    deadline = MORNING + PREPARATION_GRACE
    delivered = process_notification(delivery_id, deadline - timedelta(seconds=1))
    assert not delivered
    delivery = NotificationDelivery.objects.get(pk=delivery_id)
    assert delivery.available_at == deadline
    delivered = process_notification(delivery_id, deadline)
    assert delivered
    delivery.refresh_from_db()
    assert delivery.snapshot_id is None
    assert delivery.region_revision == system.region.revision
    assert isinstance(delivery.prepared_message, dict)
    assert delivery.forecast_kind == "unavailable"
    assert mail.outbox[0].subject == "Site: no forecast for Wed 11 Nov · Tenant"
    assert "This email contains no figures." in mail.outbox[0].body
    assert "Forecast data" not in mail.outbox[0].body
    assert not mail.outbox[0].attachments


def test_credentials_rotated_or_auth_failed_preserves_approved_archived_email(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, _ = configured()
    facts = enroll_reminder(system, monkeypatch)
    selected = issue(facts, TOMORROW, NOW, 50)
    ProviderAccount.objects.filter(pk=system.account.pk).update(
        credential_revision=2, authentication_failed_revision=2
    )
    delivery_id = enqueue_due(SLOT)[0]
    delivered = process_notification(delivery_id, SLOT)
    assert delivered
    assert NotificationDelivery.objects.get(pk=delivery_id).method_issue_id == selected.pk


def test_shared_recipients_and_retries_keep_the_same_prepared_content(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, _ = configured()
    facts = enroll_reminder(system, monkeypatch)
    old = issue(facts, TOMORROW, NOW, 50)
    configure_reminders(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        expected_member_set=member_set(system.tenant.pk),
        enabled=True,
        recipients=["default@example.com", "second@example.com"],
        times=["10:00"],
        language="en",
        now=NOW,
    )
    (delivery_id,) = enqueue_due(SLOT)
    attempted: list[EmailMessage] = []

    def fail(message: EmailMessage) -> None:
        attempted.append(message)
        raise NotSentError

    with replying(fail):
        delivered = process_notification(delivery_id, SLOT)
        assert not delivered
    delivery = NotificationDelivery.objects.get(pk=delivery_id)
    original = delivery.prepared_message
    assert original is not None
    assert "second@example.com" not in str(original)
    assert attempted[0].bcc == ["default@example.com", "second@example.com"]
    # An unrelated region rename keeps the frozen message byte-identical on retry.
    Region.objects.filter(pk=system.region.pk).update(name="Changed after preparation")
    with replying(fail):
        delivered = process_notification(delivery.pk, delivery.available_at)
        assert not delivered
    delivery.refresh_from_db()
    assert delivery.method_issue_id == old.pk
    assert delivery.prepared_message == original
    assert delivery.attempts == 2
    assert attempted[1].body == attempted[0].body
    assert attempted[1].attachments == attempted[0].attachments
    assert attempted[1].bcc == attempted[0].bcc
    # A newer live issue replaces the unsent freeze while keeping shared recipients.
    newer = issue(facts, TOMORROW, SLOT - timedelta(minutes=1), 75)
    delivered = process_notification(delivery.pk, delivery.available_at)
    assert delivered
    delivery.refresh_from_db()
    assert delivery.method_issue_id == newer.pk
    assert delivery.attempts == 3
    assert len(mail.outbox) == 1
    assert "150.00 MWh" in str(mail.outbox[0].body)
    assert mail.outbox[0].bcc == attempted[0].bcc


@pytest.mark.parametrize("complete", [True, False])
def test_delivery_api_separates_complete_and_unavailable_forecasts(
    monkeypatch: pytest.MonkeyPatch, complete: bool
) -> None:
    system, schedule = configured()
    if complete:
        facts = enroll_reminder(system, monkeypatch)
        issue(facts, TOMORROW, NOW - timedelta(hours=1), 50)
    delivery_id = enqueue_due(SLOT)[0]
    delivered = process_notification(delivery_id, SLOT)
    assert delivered
    payload = reminder_schedule_payload(schedule, SLOT)["deliveries"]
    assert isinstance(payload, list)
    assert payload[0]["forecast_status"] == ("saved_complete" if complete else "unavailable")
    assert payload[0]["forecast_complete"] is complete


def test_morning_waits_without_an_explicit_provider_schedule(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, _ = configured()
    enroll_reminder(system, monkeypatch)
    configure_reminders(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        expected_member_set=member_set(system.tenant.pk),
        language="en",
        enabled=True,
        recipients=["default@example.com"],
        times=["08:40"],
        now=NOW,
    )
    slot = MORNING
    enqueue_due(slot)
    delivery = NotificationDelivery.objects.get(schedule__region=system.region, scheduled_for=slot)
    assert not CollectionJob.objects.filter(binding=system.binding, scheduled_for=slot).exists()
    delivered = process_notification(delivery.pk, slot)
    assert not delivered
    delivery.refresh_from_db()
    assert delivery.prepared_message is None
    assert delivery.attempts == 0
    delivered = process_notification(delivery.pk, slot + PREPARATION_GRACE)
    assert delivered


def test_notification_settings_remain_editable_after_provider_credentials_rotate() -> None:
    system, _ = configured()
    ProviderAccount.objects.filter(pk=system.account.pk).update(
        credential_revision=2, authentication_failed_revision=2
    )
    schedule = configure_reminders(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        expected_member_set=member_set(system.tenant.pk),
        language="en",
        enabled=True,
        recipients=["updated@example.com"],
        times=["11:00"],
        now=NOW,
    )
    assert schedule.enabled
    assert schedule_addresses(schedule) == ["updated@example.com"]
    assert schedule.times == ["11:00"]


def test_forecast_age_in_history_uses_preparation_time_instead_of_view_time(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, schedule = configured()
    facts = enroll_reminder(system, monkeypatch)
    issue(facts, TOMORROW, MORNING, 50, delay=timedelta(minutes=2))
    delivery_id = enqueue_due(SLOT)[0]
    delivered = process_notification(delivery_id, SLOT)
    assert delivered
    delivery = NotificationDelivery.objects.get(pk=delivery_id)
    prepared_at = delivery.prepared_at
    assert prepared_at is not None
    at_send = reminder_schedule_payload(schedule, SLOT)["deliveries"]
    later = reminder_schedule_payload(schedule, SLOT + timedelta(days=7))["deliveries"]
    assert isinstance(at_send, list)
    assert isinstance(later, list)
    assert (
        at_send[0]["source_age_seconds"]
        == later[0]["source_age_seconds"]
        == (prepared_at - MORNING).total_seconds()
    )
    assert at_send[0]["stale"] is later[0]["stale"] is False


def test_history_without_a_method_issue_omits_snapshot_times() -> None:
    system, schedule = configured()
    snapshot = saved(system)
    delivery_id = enqueue_due(SLOT)[0]
    NotificationDelivery.objects.filter(pk=delivery_id).update(
        status="sent", sent_at=SLOT, snapshot=snapshot
    )
    payload = reminder_schedule_payload(schedule, SLOT + timedelta(days=7))["deliveries"]
    assert isinstance(payload, list)
    assert payload[0]["source_age_seconds"] is None
    assert payload[0]["stale"] is None


def test_two_clocks_a_day_send_two_editions_each_naming_its_own_clock(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, _ = configured()
    facts = enroll_reminder(system, monkeypatch)
    issue(facts, TOMORROW, NOW, 50)
    configure_reminders(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        expected_member_set=member_set(system.tenant.pk),
        language="en",
        enabled=True,
        recipients=["default@example.com"],
        times=["10:00", "12:00"],
        now=NOW,
    )
    for slot in (SLOT, SLOT + timedelta(hours=2)):
        delivery_id = enqueue_due(slot)[-1]
        delivered = process_notification(delivery_id, slot)
        assert delivered
    morning, noon = mail.outbox
    assert morning.subject == "Site: forecast for Wed 11 Nov · Tenant (10:00 edition)"
    assert noon.subject == "Site: forecast for Wed 11 Nov · Tenant (12:00 edition)"
    assert morning.attachments[0][0].endswith("-2026-11-11-1000.xlsx")
    assert noon.attachments[0][0].endswith("-2026-11-11-1200.xlsx")
    assert morning.extra_headers["Message-ID"] != noon.extra_headers["Message-ID"]


def _schedule(system: System, recipients: list[str], times: list[str], now: datetime) -> None:
    configure_reminders(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        expected_member_set=member_set(system.tenant.pk),
        language="en",
        enabled=True,
        recipients=recipients,
        times=times,
        now=now,
    )


@pytest.mark.parametrize(
    ("recipients", "times", "subjects", "files"),
    [
        (
            ["default@example.com", "second@example.com"],
            ["10:00", "12:00"],
            ["Wed 11 Nov · Tenant (10:00 edition)", "Wed 11 Nov · Tenant (12:00 edition)"],
            ["-2026-11-11-1000.xlsx", "-2026-11-11-1200.xlsx"],
        ),
        (["default@example.com"], ["12:00"], ["Wed 11 Nov · Tenant"], ["-2026-11-11.xlsx"]),
    ],
    ids=["recipient added", "morning clock removed"],
)
def test_a_send_queued_before_an_edit_counts_among_the_days_sends_while_it_can_be_sent(
    monkeypatch: pytest.MonkeyPatch,
    recipients: list[str],
    times: list[str],
    subjects: list[str],
    files: list[str],
) -> None:
    system, _ = configured()
    issue(enroll_reminder(system, monkeypatch), TOMORROW, NOW, 50)
    _schedule(system, ["default@example.com"], ["10:00", "12:00"], NOW)
    (morning_id,) = enqueue_due(SLOT)
    _schedule(system, recipients, times, SLOT + timedelta(minutes=1))
    process_notification(morning_id, SLOT + timedelta(minutes=2))
    noon = SLOT + timedelta(hours=2)
    (noon_id,) = enqueue_due(noon)
    delivered = process_notification(noon_id, noon)
    assert delivered
    assert [message.subject for message in mail.outbox] == [
        f"Site: forecast for {day}" for day in subjects
    ]
    assert [message.attachments[0][0] for message in mail.outbox] == [
        f"pyracast-w{system.tenant.pk}-tenant-p{system.region.pk}-site{end}" for end in files
    ]


def test_a_clock_before_the_schedule_took_effect_does_not_make_the_only_send_an_edition(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, _ = configured()
    facts = enroll_reminder(system, monkeypatch)
    issue(facts, TOMORROW, NOW, 50)
    configure_reminders(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        expected_member_set=member_set(system.tenant.pk),
        language="en",
        enabled=True,
        recipients=["default@example.com"],
        times=["10:00", "12:00"],
        now=SLOT + timedelta(hours=1),
    )
    noon = SLOT + timedelta(hours=2)
    (delivery_id,) = enqueue_due(noon)
    delivered = process_notification(delivery_id, noon)
    assert delivered
    (message,) = mail.outbox
    assert message.subject == "Site: forecast for Wed 11 Nov · Tenant"
    assert message.attachments[0][0].endswith("-2026-11-11.xlsx")
