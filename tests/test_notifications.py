import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, date, datetime, timedelta
from threading import Barrier
from typing import cast
from zoneinfo import ZoneInfo

import pytest
from allauth.account.models import EmailAddress
from django.contrib.auth.models import User
from django.core import mail
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.mail import EmailMessage, EmailMultiAlternatives
from django.db import IntegrityError, close_old_connections, connections, transaction
from rest_framework.test import APIClient

from pyracast.accounts.authorization import Member
from pyracast.accounts.models import Membership, Tenant
from pyracast.accounts.operations import reassign_workspace_admin
from pyracast.background.clock import Clock
from pyracast.connections.models import ProviderAccount
from pyracast.forecasts.models import (
    CollectionJob,
    RequestAttempt,
)
from pyracast.irradiance import local_day_bounds
from pyracast.local_time import local_slot
from pyracast.mail.errors import NotSentError, PermanentlyNotSentError
from pyracast.mail.send import send
from pyracast.notifications.jobs import (
    LEASE_DURATION,
    pending_notification_ids,
    process_notification,
)
from pyracast.notifications.models import (
    NotificationDelivery,
    NotificationSettings,
    ReminderSchedule,
)
from pyracast.notifications.operations import configure_reminders, get_reminder_schedule
from pyracast.notifications.recipients import effective_recipients
from pyracast.notifications.scheduler import enqueue_due
from pyracast.orchestration.delivery_health import Window, check, delivery_health, listed
from pyracast.regions.models import Region
from tests.support.domain import NOW, System, make_system
from tests.support.invariants import stored_again
from tests.support.method_email import MORNING, TODAY, TOMORROW, enroll_reminder, issue
from tests.support.notification_transmission import replying
from tests.support.notifications import (
    SLOT,
    attached_sheet,
    candidates,
    configured,
    freeze,
    member_bound,
    member_set,
    ready,
    reminder_schedule_payload,
    saved,
    schedule_addresses,
    store,
    ties,
)

pytestmark = pytest.mark.django_db(transaction=True)


def test_saved_delivery_pins_vintage_recipient_and_never_fetches(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, schedule = configured()
    facts = enroll_reminder(system, monkeypatch)
    today = issue(facts, TODAY, MORNING, 50)
    tomorrow = issue(facts, TOMORROW, MORNING, 75)
    for selected in (today, tomorrow):
        assert selected.payloads is not None
        selected.payloads["60"]["daylight"].update(energy_mwh=None, coverage_fraction=0.5)
        stored_again(selected)
    requests, jobs = RequestAttempt.objects.count(), CollectionJob.objects.count()
    ids = enqueue_due(SLOT)
    repeated_ids = enqueue_due(SLOT)
    assert repeated_ids == ids
    future = issue(facts, TOMORROW, SLOT + timedelta(minutes=3), 80)
    delivered = process_notification(ids[0], SLOT + timedelta(minutes=2))
    assert delivered
    sent_again = process_notification(ids[0], SLOT + timedelta(minutes=3))
    assert not sent_again
    delivery = NotificationDelivery.objects.get(pk=ids[0])
    assert delivery.method_issue_id == tomorrow.pk != future.pk
    assert delivery.snapshot_id is None
    assert candidates(delivery) == ["default@example.com"]
    assert len(mail.outbox) == 1
    message = mail.outbox[0]
    assert isinstance(message, EmailMultiAlternatives)
    assert message.bcc == ["default@example.com"]
    assert "generation forecast" in message.body
    assert "Today (Tue 10 Nov 2026): Data is missing for part of the day" in message.body
    assert "Tomorrow (Wed 11 Nov 2026): Data is missing for part of the day" in message.body
    assert message.subject == "Site: forecast for Wed 11 Nov is incomplete · Tenant"
    sheet = attached_sheet(message)
    for day in (10, 11):
        row = next(cell.row for cell in sheet["A"] if cell.value == datetime(2026, 11, day))
        total = sheet.cell(row, 3)
        assert total.value is None
    assert (
        sheet["A9"].value == "Wed 11 Nov 2026: data is missing for part of the day; no daily total."
    )
    assert (
        sheet["A10"].value
        == "Tue 10 Nov 2026: data is missing for part of the day; no daily total."
    )
    assert len(message.alternatives) == len(message.attachments) == 1
    assert RequestAttempt.objects.count() == requests
    assert CollectionJob.objects.count() == jobs
    payload = reminder_schedule_payload(schedule, SLOT)
    assert payload["daily_reminder_limit"] == 10
    assert len(payload["deliveries"]) == 1


@pytest.mark.parametrize("status", ["pending", "retry"])
def test_account_email_change_preserves_pinned_default_recipient(status: str) -> None:
    delivery = ready()
    NotificationDelivery.objects.filter(pk=delivery.pk).update(status=status)
    configured_by_id = delivery.schedule.configured_by_id
    assert configured_by_id is not None
    User.objects.filter(pk=configured_by_id).update(email="changed@example.com")
    delivered = process_notification(delivery.pk, SLOT)
    assert delivered
    delivery.refresh_from_db()
    assert delivery.status == "sent"
    assert delivery.last_error == ""
    assert candidates(delivery) == ["default@example.com"]
    assert mail.outbox[0].bcc == ["default@example.com"]


def test_default_email_change_preserves_explicit_region_recipient() -> None:
    system, _ = configured()
    configure_reminders(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        expected_member_set=member_set(system.tenant.pk),
        language="en",
        enabled=True,
        recipients=["region@example.com"],
        times=["10:00"],
        now=NOW,
    )
    saved(system)
    delivery_id = enqueue_due(SLOT)[0]
    User.objects.filter(pk=system.member.pk).update(email="changed@example.com")
    delivered = process_notification(delivery_id, SLOT)
    assert delivered
    delivery = NotificationDelivery.objects.get(pk=delivery_id)
    assert delivery.status == "sent"
    assert candidates(delivery) == ["region@example.com"]
    assert len(mail.outbox) == 1
    assert mail.outbox[0].bcc == ["region@example.com"]


@pytest.mark.parametrize(
    "times",
    [
        ["10:00", "10:00"],
        ["25:00"],
        ["09:61"],
        ["9:00"],
        ["aa:bb"],
        ["²0:00"],
        [],
        [f"{hour:02}:00" for hour in range(11)],
    ],
)
def test_configuration_validates_times(times: list[str]) -> None:
    system, _ = configured()
    with pytest.raises(ValidationError):
        configure_reminders(
            Member(system.member),
            system.tenant.pk,
            system.region.pk,
            expected_member_set=member_set(system.tenant.pk),
            language="en",
            enabled=True,
            recipients=["default@example.com"],
            times=times,
            now=NOW,
        )


def test_configuration_authority_and_defaults() -> None:
    system = make_system()
    empty, administrator = get_reminder_schedule(
        Member(system.member), system.tenant.pk, system.region.pk, NOW
    )
    assert (empty.enabled, administrator) == (False, True)
    assert reminder_schedule_payload(empty, NOW)["daily_reminder_limit"] == 10
    other = Tenant.objects.create(name="Other")
    with pytest.raises(PermissionDenied):
        get_reminder_schedule(Member(system.member), other.pk, system.region.pk, NOW)
    Membership.objects.create(user=system.member, tenant=other)
    with pytest.raises(Region.DoesNotExist):
        get_reminder_schedule(Member(system.member), other.pk, system.region.pk, NOW)
    with pytest.raises(ValidationError):
        configure_reminders(
            Member(system.member),
            system.tenant.pk,
            system.region.pk,
            expected_member_set=member_set(system.tenant.pk),
            language="en",
            enabled=True,
            recipients=["override@example.com"],
            times=["10:00"],
            now=NOW,
        )
    with pytest.raises(ValidationError):
        configure_reminders(
            Member(system.member),
            system.tenant.pk,
            system.region.pk,
            expected_member_set=member_set(system.tenant.pk),
            language="en",
            enabled=False,
            recipients=["bad"],
            times=[],
            now=NOW,
        )
    with pytest.raises(ValidationError):
        configure_reminders(
            Member(system.member),
            system.tenant.pk,
            system.region.pk,
            expected_member_set=member_set(system.tenant.pk),
            language="en",
            enabled=False,
            recipients=[],
            times=[],
            now=NOW.replace(tzinfo=None),
        )


def test_override_and_no_saved_forecast_are_explicit() -> None:
    system, _ = configured()
    configure_reminders(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        expected_member_set=member_set(system.tenant.pk),
        language="en",
        enabled=True,
        recipients=["override@example.com"],
        times=["10:00"],
        now=NOW,
    )
    ids = enqueue_due(SLOT)
    delivery = NotificationDelivery.objects.get(pk=ids[0])
    assert delivery.status == "pending"
    assert candidates(delivery) == ["override@example.com"]
    delivered = process_notification(delivery.pk, SLOT)
    assert delivered
    assert mail.outbox[0].subject == "Site: no forecast for Wed 11 Nov · Tenant"
    assert not mail.outbox[0].attachments
    saved(system)
    repeated_ids = enqueue_due(SLOT)
    assert repeated_ids == ids
    sent_again = process_notification(delivery.pk, SLOT)
    assert not sent_again
    assert not pending_notification_ids(SLOT)


def test_calendar_dst_gaps_folds_and_midnight() -> None:
    zone = ZoneInfo("America/New_York")
    assert local_slot(date(2026, 3, 8), "02:30", zone) is None
    assert local_slot(date(2026, 11, 1), "01:30", zone) == datetime(2026, 11, 1, 5, 30, tzinfo=UTC)
    assert local_slot(date(2026, 11, 1), "00:00", zone) == datetime(2026, 11, 1, 4, tzinfo=UTC)
    with pytest.raises(ValidationError):
        enqueue_due(NOW.replace(tzinfo=None))
    with pytest.raises(ValidationError):
        process_notification(1, NOW.replace(tzinfo=None))


@pytest.mark.parametrize(
    "change",
    [
        "inactive",
        "membership",
        "suspended",
        "revision",
        "disabled",
        "schedule",
        "recipient",
        "binding",
        "wrong_region",
        "quota",
    ],
)
def test_worker_checks_resource_policy_independently_of_configurer(change: str) -> None:
    delivery = ready()
    schedule = delivery.schedule
    store(schedule, ["external@example.com"])
    freeze(delivery, ["external@example.com"])
    assert delivery.snapshot_id is None
    configured_by_id = schedule.configured_by_id
    assert configured_by_id is not None
    if change == "inactive":
        User.objects.filter(pk=configured_by_id).update(is_active=False)
    elif change == "membership":
        Membership.objects.filter(user_id=configured_by_id).delete()
    elif change == "suspended":
        Region.objects.filter(pk=schedule.region_id).update(status="suspended")
    elif change == "revision":
        Region.objects.filter(pk=schedule.region_id).update(revision=2)
    elif change == "disabled":
        ReminderSchedule.objects.filter(pk=schedule.pk).update(enabled=False)
    elif change == "schedule":
        ReminderSchedule.objects.filter(pk=schedule.pk).update(
            effective_from=SLOT + timedelta(seconds=1)
        )
    elif change == "recipient":
        freeze(delivery, [""])
        store(schedule, [""])
    elif change == "binding":
        Region.objects.filter(pk=schedule.region_id).update(status="pending", approved_binding=None)
    elif change == "wrong_region":
        region = Region.objects.create(
            tenant=schedule.region.tenant, name="Other", latitude=0, longitude=0, timezone="UTC"
        )
        ReminderSchedule.objects.filter(pk=schedule.pk).update(region=region)
    else:
        ReminderSchedule.objects.filter(pk=schedule.pk).update(times=["09:00", "10:00"])
        ProviderAccount.objects.filter(sitebinding__region_id=schedule.region_id).update(
            daily_quota=1
        )
    delivered = process_notification(delivery.pk, SLOT)
    assert delivered is (change in {"inactive", "membership", "schedule", "quota"})
    delivery.refresh_from_db()
    assert delivery.status == ("sent" if delivered else "skipped")
    if change == "recipient":
        assert delivery.last_error == "invalid_recipient"
    if change == "disabled":
        assert delivery.last_error == "cancelled_by_settings_change"


@pytest.mark.parametrize("mode", ["safe", "uncertain", "permanent"])
def test_delivery_failure_and_retry_policy(mode: str, monkeypatch: pytest.MonkeyPatch) -> None:
    delivery = ready()
    monkeypatch.setattr(Clock, "elapsed", lambda _clock: 0.0)

    def fail(message: EmailMessage) -> None:
        if mode == "safe":
            raise NotSentError
        if mode == "permanent":
            raise PermanentlyNotSentError
        raise TimeoutError

    with replying(fail) as accepted:
        delivered = process_notification(delivery.pk, SLOT)
        assert not delivered
        delivery.refresh_from_db()
        assert (
            delivery.status
            == {"safe": "retry", "uncertain": "uncertain", "permanent": "failed"}[mode]
        )
        if mode == "safe":
            assert delivery.available_at == SLOT + timedelta(seconds=60)
            early_retry = process_notification(delivery.pk, SLOT + timedelta(seconds=30))
            assert not early_retry
            assert pending_notification_ids(delivery.available_at) == [delivery.pk]
            retried = process_notification(delivery.pk, delivery.available_at)
            assert not retried
            for attempt in range(3, 9):
                delivery.refresh_from_db()
                delivered = process_notification(delivery.pk, delivery.available_at)
                assert not delivered
                delivery.refresh_from_db()
                assert delivery.attempts == attempt
            assert delivery.status == "failed"
            assert delivery.attempts == 8
    assert accepted == []


def test_interrupted_transmission_never_retries_ambiguous_delivery() -> None:
    delivery = ready()
    NotificationDelivery.objects.filter(pk=delivery.pk).update(
        status="sending",
        prepared_message={"kind": "unavailable"},
        transmit_started_at=SLOT,
        lease_token=uuid.uuid4(),
        lease_expires_at=SLOT + LEASE_DURATION,
    )
    delivered = process_notification(delivery.pk, SLOT)
    assert not delivered
    assert not pending_notification_ids(SLOT)
    assert pending_notification_ids(SLOT + LEASE_DURATION) == [delivery.pk]
    delivered = process_notification(delivery.pk, SLOT + LEASE_DURATION)
    assert not delivered
    delivery.refresh_from_db()
    assert delivery.status == "uncertain"


def test_a_delivery_marked_for_transmission_holds_its_prepared_content() -> None:
    delivery = ready()
    rows = NotificationDelivery.objects.filter(pk=delivery.pk)
    lease = {"lease_token": uuid.uuid4(), "lease_expires_at": SLOT}
    with (
        pytest.raises(IntegrityError, match="notificationdelivery_status_chk"),
        transaction.atomic(),
    ):
        rows.update(status="unavailable")
    rows.update(status="sending", prepared_message=None, **lease)
    assert rows.get().status == "sending"
    with (
        pytest.raises(IntegrityError, match="notificationdelivery_prepared_message_chk"),
        transaction.atomic(),
    ):
        rows.update(transmit_started_at=SLOT)
    rows.update(prepared_message={"kind": "unavailable"}, transmit_started_at=SLOT)
    assert rows.get().transmit_started_at == SLOT


@pytest.mark.parametrize("field", ["region_revision", "preparation_deadline"])
def test_a_delivery_always_pins_its_location_revision_and_preparation_deadline(field: str) -> None:
    rows = NotificationDelivery.objects.filter(pk=ready().pk)
    with (
        pytest.raises(IntegrityError, match="violates not-null constraint"),
        transaction.atomic(),
    ):
        rows.update(**{field: None})


def test_locmem_adapter_zero_return_is_known_not_sent() -> None:
    with pytest.raises(NotSentError):
        send(EmailMultiAlternatives(subject="Empty", body="No recipient", to=[]))


def test_full_summary_preserves_units_and_escapes_html(monkeypatch: pytest.MonkeyPatch) -> None:
    system, _ = configured()
    facts = enroll_reminder(system, monkeypatch, name="<script>alert(1)</script>")
    issue(facts, TOMORROW, NOW, 75)
    delivery_id = enqueue_due(SLOT)[0]
    delivered = process_notification(delivery_id, SLOT)
    assert delivered
    message = mail.outbox[0]
    assert "150.00 MWh" in message.body
    assert isinstance(message, EmailMultiAlternatives)
    sheet = attached_sheet(message)
    row = next(cell.row for cell in sheet["A"] if cell.value == datetime(2026, 11, 11))
    total = sheet.cell(row, 3)
    assert total.value == 150
    html = message.alternatives[0][0]
    assert isinstance(html, str)
    assert "<script>" not in html
    assert "&lt;script&gt;" in html
    assert "<table" in html


def test_stale_source_and_missed_schedule_are_visible(monkeypatch: pytest.MonkeyPatch) -> None:
    system, schedule = configured()
    issue(enroll_reminder(system, monkeypatch), TOMORROW, NOW - timedelta(days=2), 50)
    ids = enqueue_due(SLOT)
    delivered = process_notification(ids[0], SLOT)
    assert delivered
    assert "The forecast could not be updated." in mail.outbox[0].body
    next_slot = SLOT + timedelta(days=1)
    missed_ids = enqueue_due(local_day_bounds(TOMORROW, "Europe/Istanbul")[1])
    missed = NotificationDelivery.objects.get(pk=missed_ids[-1])
    assert missed.status == "skipped"
    assert missed.last_error == "missed_schedule"
    payload = reminder_schedule_payload(schedule, next_slot)
    assert isinstance(payload["deliveries"], list)
    deliveries = {row["id"]: row for row in payload["deliveries"]}
    assert deliveries[ids[0]]["stale"] is True
    assert deliveries[missed.pk]["stale"] is None


def test_worker_drops_a_pending_reminder_once_its_local_day_ended() -> None:
    delivery = ready()
    delivered = process_notification(delivery.pk, local_day_bounds(TODAY, "Europe/Istanbul")[1])
    assert not delivered
    delivery.refresh_from_db()
    assert delivery.last_error == "missed_schedule"


@pytest.mark.parametrize("change", ["inactive", "unbound", "suspended", "membership"])
def test_scheduler_checks_binding_independently_of_configurer(change: str) -> None:
    system, schedule = configured()
    store(schedule, ["external@example.com"])
    saved(system)
    if change == "inactive":
        User.objects.filter(pk=system.member.pk).update(is_active=False)
    elif change == "unbound":
        Region.objects.filter(pk=system.region.pk).update(status="pending", approved_binding=None)
    elif change == "suspended":
        Region.objects.filter(pk=system.region.pk).update(status="suspended")
    else:
        Membership.objects.filter(user=system.member).delete()
    queued_ids = enqueue_due(SLOT)
    assert len(queued_ids) == (1 if change in {"inactive", "membership"} else 0)


def test_scheduler_skips_dst_gap_and_future_slots() -> None:
    system, schedule = configured()
    system.region.timezone = "America/New_York"
    system.region.save(update_fields=("timezone",))
    schedule.times = ["02:30", "23:00"]
    schedule.effective_from = datetime(2027, 3, 14, 5, tzinfo=UTC)
    schedule.save()
    queued_ids = enqueue_due(datetime(2027, 3, 14, 15, tzinfo=UTC))
    assert not queued_ids


def test_missing_snapshot_delivery_response_is_shared_and_read_only() -> None:
    system, schedule = configured()
    enqueue_due(SLOT)
    payload = reminder_schedule_payload(schedule, SLOT)
    assert isinstance(payload["deliveries"], list)
    assert payload["deliveries"][0]["collected_at"] is None
    user = User.objects.create(username="read_only")
    Membership.objects.create(user=user, tenant=system.tenant)
    before = ReminderSchedule.objects.count()
    shared, administrator = get_reminder_schedule(
        Member(user), system.tenant.pk, system.region.pk, SLOT
    )
    assert (shared.pk, administrator) == (schedule.pk, False)
    viewed = reminder_schedule_payload(shared, SLOT, administrator=False)
    assert (viewed["addresses"], viewed["member_set"]) == (None, None)
    assert [delivery["recipients"] for delivery in viewed["deliveries"]] == [None]
    assert "hidden_by_departure" not in viewed
    assert "hidden_by_departure" not in payload
    assert {
        **viewed,
        "addresses": payload["addresses"],
        "member_set": payload["member_set"],
        "deliveries": payload["deliveries"],
    } == payload
    assert ReminderSchedule.objects.count() == before


def test_a_paused_schedule_stops_and_a_low_provider_quota_does_not() -> None:
    system, _ = configured()
    schedule = configure_reminders(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        expected_member_set=member_set(system.tenant.pk),
        language="en",
        enabled=False,
        recipients=[],
        times=[],
        now=SLOT,
    )
    assert not schedule.enabled
    queued_ids = enqueue_due(SLOT)
    assert not queued_ids
    configure_reminders(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        expected_member_set=member_set(system.tenant.pk),
        language="en",
        enabled=True,
        recipients=["default@example.com"],
        times=["09:00", "10:00"],
        now=SLOT,
    )
    ProviderAccount.objects.filter(pk=system.account.pk).update(daily_quota=1)
    (delivery_id,) = enqueue_due(SLOT)
    assert NotificationDelivery.objects.get(pk=delivery_id).scheduled_for == SLOT


def test_concurrent_schedulers_and_workers_are_idempotent() -> None:
    system, _ = configured()
    saved(system)
    barrier = Barrier(2)

    def enqueue() -> list[int]:
        close_old_connections()
        try:
            barrier.wait(timeout=10)
            return enqueue_due(SLOT)
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=2) as pool:
        first, second = list(pool.map(lambda _: enqueue(), range(2)))
    assert first == second
    assert NotificationDelivery.objects.count() == 1
    delivery = NotificationDelivery.objects.get()

    def process() -> bool:
        close_old_connections()
        try:
            barrier.wait(timeout=10)
            return process_notification(delivery.pk, SLOT)
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: process(), range(2)))
    assert sorted(results) == [False, True]


def test_api_shares_region_reads_and_restricts_writes_to_admin() -> None:
    system, _ = configured()
    other = User.objects.create(username="other")
    Membership.objects.create(user=other, tenant=system.tenant)
    client = APIClient()
    url = f"/api/tenants/{system.tenant.pk}/regions/{system.region.pk}/reminders/"
    anonymous = client.get(url)
    assert anonymous.status_code == 401
    client.force_authenticate(other)
    current = client.get(url)
    assert current.json()["enabled"]
    denied = client.put(
        url,
        {
            "enabled": False,
            "include_workspace_members": False,
            "recipients": [],
            "times": [],
            "language": "en",
        },
        format="json",
    )
    assert denied.status_code == 403
    client.force_authenticate(system.member)
    response = client.put(
        url,
        member_bound(
            client,
            url,
            {
                "enabled": True,
                "include_workspace_members": False,
                "recipients": ["override@example.com"],
                "times": ["11:00"],
                "language": "en",
                "expected_revision": 1,
            },
        ),
        format="json",
    )
    assert response.status_code == 200
    assert response.json()["addresses"]["recipients"] == ["override@example.com"]
    invalid_time = client.put(
        url,
        {
            "enabled": True,
            "include_workspace_members": False,
            "recipients": ["override@example.com"],
            "times": ["1:00"],
            "language": "en",
            "expected_revision": 2,
        },
        format="json",
    )
    assert invalid_time.status_code == 400
    other_tenant = Tenant.objects.create(name="Unrelated")
    foreign = client.get(f"/api/tenants/{other_tenant.pk}/regions/{system.region.pk}/reminders/")
    assert foreign.status_code == 403


def test_unsaved_reminder_schedule_defaults_to_request_language() -> None:
    system = make_system(approved=True)
    client = APIClient()
    client.force_authenticate(system.member)
    url = f"/api/tenants/{system.tenant.pk}/regions/{system.region.pk}/reminders/"
    turkish = client.get(url, HTTP_ACCEPT_LANGUAGE="tr")
    assert turkish.json()["language"] == "tr"
    english = client.get(url, HTTP_ACCEPT_LANGUAGE="en")
    assert english.json()["language"] == "en"
    assert not ReminderSchedule.objects.exists()


def test_recipient_api_accepts_five_and_admin_limit_changes_apply_immediately() -> None:
    system, _ = configured()
    client = APIClient()
    client.force_authenticate(system.member)
    url = f"/api/tenants/{system.tenant.pk}/regions/{system.region.pk}/reminders/"
    recipients = [f"person{index}@example.com" for index in range(6)]
    data = {
        "enabled": True,
        "include_workspace_members": False,
        "recipients": recipients[:5],
        "times": ["10:00"],
        "language": "en",
        "expected_revision": 1,
    }
    response = client.put(url, member_bound(client, url, data), format="json")
    assert response.status_code == 200
    assert response.json()["addresses"]["recipients"] == recipients[:5]
    assert response.json()["recipient_count"] == 5
    assert response.json()["recipient_limit"] == 5
    assert response.json()["recipient_limit_exceeded"] is False
    data["recipients"], data["expected_revision"] = recipients, 2
    refused = client.put(url, member_bound(client, url, data), format="json")
    assert refused.status_code == 400
    NotificationSettings.objects.filter(pk=1).update(max_recipients=6)
    accepted = client.put(url, member_bound(client, url, data), format="json")
    assert accepted.status_code == 200
    NotificationSettings.objects.filter(pk=1).update(max_recipients=2)
    response = client.get(url)
    assert response.json()["addresses"]["recipients"] == recipients
    assert response.json()["recipient_limit"] == 2
    assert response.json()["recipient_limit_exceeded"] is True


@pytest.mark.parametrize("recipients", [["bad"], [""], ["user@example.com", "USER@example.com"]])
def test_recipient_configuration_rejects_invalid_and_duplicate_addresses(
    recipients: list[str],
) -> None:
    system, _ = configured()
    with pytest.raises(ValidationError):
        configure_reminders(
            Member(system.member),
            system.tenant.pk,
            system.region.pk,
            expected_member_set=member_set(system.tenant.pk),
            language="en",
            enabled=True,
            recipients=recipients,
            times=["10:00"],
            now=NOW,
        )


def test_recipients_are_trimmed_and_an_enabled_schedule_needs_one() -> None:
    system, _ = configured()
    schedule = configure_reminders(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        expected_member_set=member_set(system.tenant.pk),
        language="en",
        enabled=True,
        recipients=[" person@example.com "],
        times=["10:00"],
        now=NOW,
    )
    assert schedule_addresses(schedule) == ["person@example.com"]
    assert effective_recipients(schedule) == ["person@example.com"]
    with pytest.raises(ValidationError):
        configure_reminders(
            Member(system.member),
            system.tenant.pk,
            system.region.pk,
            expected_member_set=member_set(system.tenant.pk),
            language="en",
            enabled=True,
            recipients=[],
            times=["10:00"],
            now=NOW,
        )
    assert effective_recipients(schedule) == ["person@example.com"]


def test_recipient_limit_reduction_blocks_whole_queued_list_without_truncation() -> None:
    system, schedule = configured()
    entered = ["first@example.com", "second@example.com"]
    configure_reminders(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        expected_member_set=member_set(system.tenant.pk),
        language="en",
        enabled=True,
        recipients=entered,
        times=["10:00"],
        now=NOW,
    )
    saved(system)
    ids = enqueue_due(SLOT)
    assert len(ids) == 1
    NotificationSettings.objects.filter(pk=1).update(max_recipients=1)
    enqueue_due(SLOT + timedelta(days=1))
    paused = NotificationDelivery.objects.get(scheduled_for=SLOT + timedelta(days=1))
    assert (paused.status, paused.last_error) == ("skipped", "recipient_limit_exceeded")
    assert candidates(paused) == []
    none_delivered = all(not process_notification(delivery_id, SLOT) for delivery_id in ids)
    assert none_delivered
    assert set(NotificationDelivery.objects.values_list("status", "last_error")) == {
        ("skipped", "recipient_limit_exceeded")
    }
    assert schedule_addresses(schedule) == entered
    assert not mail.outbox


def reconfigure(
    system: System,
    recipients: list[str],
    *,
    times: tuple[str, ...] = ("10:00",),
    enabled: bool = True,
    now: datetime = SLOT + timedelta(seconds=1),
) -> ReminderSchedule:
    return configure_reminders(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        expected_member_set=member_set(system.tenant.pk),
        language="en",
        enabled=enabled,
        recipients=recipients,
        times=list(times),
        now=now,
    )


def test_recipient_change_keeps_the_queued_row_for_still_permitted_recipients() -> None:
    system, _ = configured()
    reconfigure(system, ["a@example.com", "b@example.com"], now=NOW)
    saved(system)
    ids = enqueue_due(SLOT)
    reconfigure(system, ["b@example.com", "c@example.com"])
    delivered = process_notification(ids[0], SLOT + timedelta(seconds=2))
    assert delivered
    assert mail.outbox[0].bcc == ["b@example.com"]
    assert candidates(NotificationDelivery.objects.get(pk=ids[0])) == ["b@example.com"]


def test_unchanged_resave_keeps_the_queued_email() -> None:
    system, schedule = configured()
    saved(system)
    key = enqueue_due(SLOT)[0]
    resaved = reconfigure(system, ["default@example.com"])
    assert resaved.pk == schedule.pk
    assert resaved.effective_from == NOW
    delivered = process_notification(key, SLOT + timedelta(seconds=2))
    assert delivered
    assert mail.outbox[0].bcc == ["default@example.com"]


def test_unchanged_save_records_a_new_member_pin_and_keeps_a_due_slot() -> None:
    system, schedule = configured()
    reconfigure(system, ["joined@example.com"], now=NOW)
    saved(system)
    joined = User.objects.create(username="joined", email="joined@example.com")
    member = Membership.objects.create(user=joined, tenant=system.tenant)
    unverified = reconfigure(system, [joined.email])
    assert ties(unverified) == {}
    EmailAddress.objects.create(user=joined, email=joined.email, primary=True, verified=True)
    resaved = reconfigure(system, ["joined@example.com"])
    stored = ReminderSchedule.objects.get(pk=schedule.pk)
    assert (resaved.effective_from, stored.effective_from) == (NOW, NOW)
    assert ties(stored) == {"joined@example.com": [member.pk]}
    (key,) = enqueue_due(SLOT + timedelta(seconds=2))
    delivered = process_notification(key, SLOT + timedelta(seconds=3))
    assert delivered
    assert mail.outbox[0].bcc == ["joined@example.com"]


def test_retry_row_survives_a_recipient_addition() -> None:
    system, _ = configured()
    reconfigure(system, ["a@example.com"], now=NOW)
    saved(system)
    key = enqueue_due(SLOT)[0]
    NotificationDelivery.objects.filter(pk=key).update(status="retry", attempts=1)
    reconfigure(system, ["a@example.com", "b@example.com"])
    delivered = process_notification(key, SLOT + timedelta(seconds=2))
    assert delivered
    assert mail.outbox[0].bcc == ["a@example.com"]


@pytest.mark.parametrize(
    ("change", "code"),
    [
        ("limit", "recipient_limit_exceeded"),
        ("removed", "no_recipients"),
        ("invalid", "invalid_recipient"),
    ],
)
def test_queued_delivery_records_recipient_problem_found_by_the_worker(
    change: str, code: str
) -> None:
    system, schedule = configured()
    reconfigure(system, ["a@example.com", "b@example.com"], now=NOW)
    saved(system)
    key = enqueue_due(SLOT)[0]
    if change == "limit":
        NotificationSettings.objects.filter(pk=1).update(max_recipients=1)
    elif change == "removed":
        reconfigure(system, ["c@example.com"])
    else:
        store(schedule, ["a@example.com", "not-an-address"])
    delivered = process_notification(key, SLOT + timedelta(seconds=2))
    assert not delivered
    delivery = NotificationDelivery.objects.get(pk=key)
    assert (delivery.status, delivery.last_error) == ("skipped", code)
    assert delivery_health(SLOT, timedelta(minutes=5)).counts["paused_notifications"] == 1
    assert set(listed(check("paused_notifications"), Window(SLOT, timedelta(minutes=5)))) == {
        delivery
    }
    assert not mail.outbox


@pytest.mark.parametrize(
    "change",
    [
        {"enabled": False},
        {"recipients": ["b@example.com"]},
        {"include_workspace_members": True},
        {"times": ["11:00"]},
        {"language": "tr"},
    ],
)
def test_single_setting_change_is_stored_with_a_new_effective_date(
    change: dict[str, object],
) -> None:
    system, _ = configured()
    reconfigure(system, ["a@example.com"], now=NOW)
    arguments = {
        "language": "en",
        "enabled": True,
        "recipients": ["a@example.com"],
        "times": ["10:00"],
        "include_workspace_members": False,
    } | change
    later = NOW + timedelta(hours=1)
    schedule = configure_reminders(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        expected_member_set=member_set(system.tenant.pk),
        enabled=bool(arguments["enabled"]),
        recipients=cast(list[str], arguments["recipients"]),
        times=cast(list[str], arguments["times"]),
        language=str(arguments["language"]),
        include_workspace_members=bool(arguments["include_workspace_members"]),
        now=later,
    )
    stored = ReminderSchedule.objects.get(pk=schedule.pk)
    assert stored.effective_from == later
    for field, value in change.items():
        assert (
            schedule_addresses(stored) if field == "recipients" else getattr(stored, field)
        ) == value


@pytest.mark.parametrize("status", ["pending", "retry"])
@pytest.mark.parametrize("change", ["time", "disabled"])
def test_removed_time_cancels_with_settings_change_code(change: str, status: str) -> None:
    system, _ = configured()
    saved(system)
    key = enqueue_due(SLOT)[0]
    NotificationDelivery.objects.filter(pk=key).update(status=status)
    if change == "time":
        reconfigure(system, ["default@example.com"], times=("11:00",))
    else:
        reconfigure(system, ["default@example.com"], enabled=False)
    delivered = process_notification(key, SLOT + timedelta(seconds=2))
    assert not delivered
    delivery = NotificationDelivery.objects.get(pk=key)
    assert (delivery.status, delivery.last_error) == ("cancelled", "cancelled_by_settings_change")
    assert not mail.outbox


@pytest.mark.parametrize("outcome", ["sent", "retry", "uncertain"])
def test_multiple_recipients_share_one_private_message_and_delivery_outcome(outcome: str) -> None:
    system, schedule = configured()
    addresses = ["ok@example.com", "retry@example.com", "unknown@example.com"]
    configure_reminders(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        expected_member_set=member_set(system.tenant.pk),
        language="en",
        enabled=True,
        recipients=addresses,
        times=["10:00"],
        now=NOW,
    )
    saved(system)
    (delivery_id,) = enqueue_due(SLOT)

    def reply(message: EmailMessage) -> None:
        assert not message.to
        assert not message.cc
        assert message.bcc == addresses
        assert all(address not in message.body for address in addresses)
        if outcome == "retry":
            raise NotSentError
        if outcome == "uncertain":
            raise TimeoutError

    with replying(reply) as accepted:
        delivered = process_notification(delivery_id, SLOT)
        assert delivered is (outcome == "sent")
    delivery = NotificationDelivery.objects.get(pk=delivery_id)
    assert candidates(delivery) == addresses
    assert delivery.status == outcome
    assert pending_notification_ids(delivery.available_at) == (
        [delivery_id] if outcome == "retry" else []
    )
    assert len(accepted) == (1 if outcome == "sent" else 0)
    payload = reminder_schedule_payload(schedule, SLOT)
    assert isinstance(payload["deliveries"], list)
    assert len(payload["deliveries"]) == 1
    assert payload["deliveries"][0]["recipients"] == addresses


def test_account_email_change_does_not_extend_already_pinned_slot() -> None:
    delivery = ready()
    delivered = process_notification(delivery.pk, SLOT)
    assert delivered
    configured_by_id = delivery.schedule.configured_by_id
    assert configured_by_id is not None
    User.objects.filter(pk=configured_by_id).update(email="changed@example.com")
    queued_ids = enqueue_due(SLOT + timedelta(minutes=1))
    assert queued_ids == [delivery.pk]
    assert NotificationDelivery.objects.count() == 1
    assert len(mail.outbox) == 1


def test_an_enabled_schedule_without_recipients_or_members_is_refused() -> None:
    system, schedule = configured()
    with pytest.raises(ValidationError):
        configure_reminders(
            Member(system.member),
            system.tenant.pk,
            system.region.pk,
            expected_member_set=member_set(system.tenant.pk),
            language="en",
            enabled=True,
            recipients=[],
            times=["10:00"],
            now=NOW,
        )
    schedule.refresh_from_db()
    assert schedule_addresses(schedule) == ["default@example.com"]


def test_multiple_recipient_concurrent_dispatch_pins_one_grouped_delivery() -> None:
    system, _ = configured()
    configure_reminders(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        expected_member_set=member_set(system.tenant.pk),
        language="en",
        enabled=True,
        recipients=["a@example.com", "b@example.com"],
        times=["10:00"],
        now=NOW,
    )
    saved(system)
    barrier = Barrier(2)

    def enqueue() -> list[int]:
        close_old_connections()
        try:
            barrier.wait(timeout=10)
            return enqueue_due(SLOT)
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=2) as pool:
        first, second = list(pool.map(lambda _: enqueue(), range(2)))
    assert first == second
    assert len(first) == NotificationDelivery.objects.count() == 1
    delivery = NotificationDelivery.objects.get()
    assert candidates(delivery) == ["a@example.com", "b@example.com"]


def test_notification_settings_database_constraints() -> None:
    NotificationSettings.objects.get_or_create(pk=1)
    with pytest.raises(IntegrityError), transaction.atomic():
        NotificationSettings.objects.filter(pk=1).update(max_recipients=0)
    with pytest.raises(IntegrityError), transaction.atomic():
        NotificationSettings.objects.filter(pk=1).update(max_recipients=101)
    NotificationSettings.objects.filter(pk=1).update(max_recipients=100)
    with pytest.raises(IntegrityError), transaction.atomic():
        NotificationSettings.objects.create(pk=2)


def test_new_administrator_replaces_one_shared_recipient_list_within_the_cap() -> None:
    system, schedule = configured()
    addresses = [f"person{index}@example.com" for index in range(5)]
    configure_reminders(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        expected_member_set=member_set(system.tenant.pk),
        language="en",
        enabled=True,
        recipients=addresses,
        times=["10:00"],
        now=NOW,
    )
    other = User.objects.create(username="other", email="other@example.com")
    Membership.objects.create(user=other, tenant=system.tenant)
    reassign_workspace_admin(
        system.admin, system.tenant.pk, other.pk, expected_admin_id=system.member.pk
    )
    shared, _ = get_reminder_schedule(Member(other), system.tenant.pk, system.region.pk, NOW)
    assert shared.pk == schedule.pk
    assert schedule_addresses(shared) == addresses
    with pytest.raises(ValidationError, match="in total"):
        configure_reminders(
            Member(other),
            system.tenant.pk,
            system.region.pk,
            expected_member_set=member_set(system.tenant.pk),
            language="en",
            enabled=True,
            recipients=[*addresses, "extra@example.com"],
            times=["11:00"],
            now=NOW,
        )
    changed = configure_reminders(
        Member(other),
        system.tenant.pk,
        system.region.pk,
        expected_member_set=member_set(system.tenant.pk),
        language="tr",
        enabled=True,
        recipients=["PERSON0@example.com"],
        times=["11:00"],
        now=NOW,
    )
    assert changed.pk == schedule.pk
    payload = reminder_schedule_payload(changed, NOW)
    assert payload["recipient_count"] == 1
    assert payload["addresses"]["recipients"] == ["PERSON0@example.com"]
    assert payload["language"] == "tr"
    assert "person1@example.com" not in str(payload)
    assert ReminderSchedule.objects.filter(region=system.region).count() == 1
    with pytest.raises(PermissionDenied):
        configure_reminders(
            Member(system.member),
            system.tenant.pk,
            system.region.pk,
            expected_member_set=member_set(system.tenant.pk),
            language="en",
            enabled=True,
            recipients=addresses,
            times=["10:00"],
            now=NOW,
        )
    foreign = Tenant.objects.create(name="Foreign")
    with pytest.raises(PermissionDenied):
        configure_reminders(
            Member(other),
            foreign.pk,
            system.region.pk,
            expected_member_set=member_set(foreign.pk),
            language="en",
            enabled=True,
            recipients=["intruder@example.com"],
            times=["10:00"],
            now=NOW,
        )
    schedule.refresh_from_db()
    assert schedule_addresses(schedule) == ["PERSON0@example.com"]
    assert schedule.configured_by_id == other.pk


def test_paused_policy_preserves_recipients_and_may_store_none() -> None:
    system, _ = configured()
    schedule = configure_reminders(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        expected_member_set=member_set(system.tenant.pk),
        language="en",
        enabled=False,
        recipients=["saved@example.com"],
        times=[],
        now=NOW,
    )
    assert reminder_schedule_payload(schedule, NOW)["recipient_count"] == 1
    assert schedule_addresses(schedule) == ["saved@example.com"]
    schedule = configure_reminders(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        expected_member_set=member_set(system.tenant.pk),
        language="en",
        enabled=False,
        recipients=[],
        times=[],
        now=NOW,
    )
    assert not schedule.enabled
    assert schedule.times == []
    assert schedule_addresses(schedule) == []
    assert reminder_schedule_payload(schedule, NOW)["recipient_count"] == 0


def test_over_limit_list_allows_gradual_reduction_and_disabling_without_truncation() -> None:
    system, _ = configured()
    addresses = [f"person{index}@example.com" for index in range(5)]
    configure_reminders(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        expected_member_set=member_set(system.tenant.pk),
        language="en",
        enabled=True,
        recipients=addresses,
        times=["10:00"],
        now=NOW,
    )
    NotificationSettings.objects.filter(pk=1).update(max_recipients=2)
    paused = configure_reminders(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        expected_member_set=member_set(system.tenant.pk),
        language="en",
        enabled=False,
        recipients=addresses,
        times=["10:00"],
        now=NOW,
    )
    assert not paused.enabled
    assert schedule_addresses(paused) == addresses
    assert reminder_schedule_payload(paused, NOW)["recipient_count"] == 5
    reduced = configure_reminders(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        expected_member_set=member_set(system.tenant.pk),
        language="en",
        enabled=True,
        recipients=addresses[:3],
        times=["10:00"],
        now=NOW,
    )
    assert reminder_schedule_payload(reduced, NOW)["recipient_limit_exceeded"] is True
    assert reminder_schedule_payload(reduced, NOW)["recipient_count"] == 3
    with pytest.raises(ValidationError):
        configure_reminders(
            Member(system.member),
            system.tenant.pk,
            system.region.pk,
            expected_member_set=member_set(system.tenant.pk),
            language="en",
            enabled=True,
            recipients=addresses[:4],
            times=["10:00"],
            now=NOW,
        )
    recovered = configure_reminders(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        expected_member_set=member_set(system.tenant.pk),
        language="en",
        enabled=True,
        recipients=addresses[:2],
        times=["10:00"],
        now=NOW,
    )
    assert reminder_schedule_payload(recovered, NOW)["recipient_limit_exceeded"] is False
    assert schedule_addresses(recovered) == addresses[:2]


@pytest.mark.parametrize("change", ["inactive", "membership"])
def test_configurer_inactivity_or_departure_keeps_the_shared_recipient_list(change: str) -> None:
    system, schedule = configured()
    store(schedule, ["external@example.com"])
    if change == "inactive":
        User.objects.filter(pk=system.member.pk).update(is_active=False)
    else:
        Membership.objects.filter(user=system.member).delete()
    assert reminder_schedule_payload(schedule, NOW)["recipient_count"] == 1
    assert reminder_schedule_payload(schedule, NOW)["addresses"]["recipients"] == [
        "external@example.com"
    ]


def test_email_changes_do_not_expand_current_recipient_cap() -> None:
    system, current = configured()
    other = User.objects.create(username="other", email="default@example.com")
    Membership.objects.create(user=other, tenant=system.tenant)
    NotificationSettings.objects.filter(pk=1).update(max_recipients=1)
    saved(system)
    ids = enqueue_due(SLOT)
    assert len(ids) == 1
    User.objects.filter(pk=other.pk).update(email="changed@example.com")
    User.objects.filter(pk=system.member.pk).update(email="also-changed@example.com")
    later = enqueue_due(SLOT + timedelta(days=1))
    assert later
    assert NotificationDelivery.objects.filter(
        scheduled_for=SLOT + timedelta(days=1), schedule=current
    ).exists()
    all_delivered = all(process_notification(delivery_id, SLOT) for delivery_id in ids)
    assert all_delivered
    assert len(mail.outbox) == 1
    assert mail.outbox[0].bcc == ["default@example.com"]
    assert reminder_schedule_payload(current, NOW)["recipient_count"] == 1
    assert set(NotificationDelivery.objects.values_list("schedule_id", flat=True)) == {current.pk}


def test_concurrent_viewer_cannot_change_shared_reminder_capacity() -> None:
    system, _ = configured()
    other = User.objects.create(username="other", email="default@example.com")
    Membership.objects.create(user=other, tenant=system.tenant)
    barrier = Barrier(2)

    def configure(user: User) -> bool:
        close_old_connections()
        try:
            barrier.wait(timeout=10)
            try:
                configure_reminders(
                    Member(user),
                    system.tenant.pk,
                    system.region.pk,
                    expected_member_set=member_set(system.tenant.pk),
                    language="en",
                    enabled=True,
                    recipients=[f"{user.username}{index}@example.com" for index in range(3)],
                    times=["10:00"],
                    now=NOW,
                )
            except PermissionDenied:
                return False
            return True
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = list(pool.map(configure, [system.member, other]))
    assert outcomes == [True, False]
    assert not ReminderSchedule.objects.filter(configured_by=other).exists()


@pytest.mark.parametrize(
    "addresses", [[], ["one@example.com"], ["one@example.com", "two@example.com"]]
)
def test_reminder_api_exposes_only_canonical_recipient_fields(addresses: list[str]) -> None:
    system, schedule = configured()
    store(schedule, addresses)
    client = APIClient()
    client.force_authenticate(system.member)
    response = client.get(f"/api/tenants/{system.tenant.pk}/regions/{system.region.pk}/reminders/")
    assert response.status_code == 200
    payload = response.json()
    assert {"email", "effective_email", "recipients"}.isdisjoint(payload)
    assert payload["addresses"]["recipients"] == addresses
    assert payload["recipient_count"] == len(addresses)


def test_reminder_api_requires_an_explicit_recipient_list() -> None:
    system, _ = configured()
    client = APIClient()
    client.force_authenticate(system.member)
    response = client.put(
        f"/api/tenants/{system.tenant.pk}/regions/{system.region.pk}/reminders/",
        {"enabled": True, "times": ["10:00"], "language": "en", "expected_revision": 1},
        format="json",
    )
    assert response.status_code == 400
    assert response.json() == {
        "code": "invalid_request",
        "message": "Check the highlighted values and try again.",
        "fields": {
            "include_workspace_members": "This field is required.",
            "recipients": "This field is required.",
        },
    }
    response = client.put(
        f"/api/tenants/{system.tenant.pk}/regions/{system.region.pk}/reminders/",
        {
            "enabled": True,
            "include_workspace_members": False,
            "email": "obsolete@example.com",
            "recipients": [system.member.email],
            "times": ["10:00"],
            "language": "en",
            "expected_revision": 1,
        },
        format="json",
    )
    assert response.status_code == 400
    assert response.json() == {
        "code": "invalid_request",
        "message": "Something went wrong. Try again.",
    }


def test_prepared_mail_freezes_interval_across_setting_change_while_expired_delivery_recomposes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from copy import deepcopy

    from pyracast.notifications.preparation import prepare_delivery
    from pyracast.plants.operations import set_plant_forecast_interval

    system, schedule = configured()
    facts = enroll_reminder(system, monkeypatch)
    plant = facts.plant
    today_issue = issue(facts, TODAY, MORNING, 40)
    tomorrow_issue = issue(facts, TOMORROW, MORNING, 60)

    # Add coherent "15" payloads beside "60".
    for item, target_day, hour_power in (
        (today_issue, TODAY, 40.0),
        (tomorrow_issue, TOMORROW, 60.0),
    ):
        assert item.payloads is not None
        hourly = deepcopy(item.payloads["60"])
        start, end = local_day_bounds(target_day, "Europe/Istanbul")
        daylight_start = start + timedelta(hours=9)
        daylight_end = daylight_start + timedelta(hours=2)
        step = timedelta(minutes=15)
        quarters = []
        cursor = start
        while cursor < end:
            stop = cursor + step
            energy = (hour_power * 0.25) if daylight_start <= cursor < daylight_end else 0.0
            quarters.append(
                {
                    "start": cursor.isoformat(),
                    "end": stop.isoformat(),
                    "mean_power_mw": energy * 4.0,
                    "energy_mwh": energy,
                    "partial_energy_mwh": energy,
                    "coverage_fraction": 1.0,
                    "complete": True,
                }
            )
            cursor = stop
        quarter_payload = deepcopy(hourly)
        quarter_payload["start"] = start.isoformat()
        quarter_payload["end"] = end.isoformat()
        quarter_payload["resolution_minutes"] = 15
        quarter_payload["intervals"] = quarters
        stored_again(item, payloads={"15": quarter_payload, "60": hourly})

    from base64 import b64decode
    from typing import Any

    def assert_matches_prepared(sent: EmailMultiAlternatives, prepared: dict[str, Any]) -> None:
        assert sent.subject == prepared["subject"]
        assert sent.body == prepared["body"]
        assert sent.alternatives == [(prepared["html"], "text/html")]
        assert len(sent.attachments) == 1
        filename, content, _mimetype = sent.attachments[0]
        assert filename == prepared["attachment_name"]
        assert content == b64decode(prepared["attachment_base64"], validate=True)

    def fail_transient(_message: EmailMessage) -> None:
        raise NotSentError

    # 1. Prepare at 15 minutes, fail transiently, flip plant to 60 before within-window retry
    # -> retry sends exact frozen 15-minute subject, text, HTML, filename, and attachment bytes.
    set_plant_forecast_interval(
        Member(system.member), system.tenant.pk, system.region.pk, plant.pk, 15
    )
    ids_1 = enqueue_due(SLOT)
    delivery_15 = NotificationDelivery.objects.get(pk=ids_1[0])
    prepare_delivery(delivery_15, SLOT)
    delivery_15.refresh_from_db()
    assert delivery_15.prepared_message is not None
    prepared_15 = deepcopy(delivery_15.prepared_message)
    assert prepared_15["report_context"]["resolution_minutes"] == 15

    with replying(fail_transient):
        assert not process_notification(delivery_15.pk, SLOT)
    delivery_15.refresh_from_db()
    assert delivery_15.status == "retry"
    assert delivery_15.available_at is not None

    set_plant_forecast_interval(
        Member(system.member), system.tenant.pk, system.region.pk, plant.pk, 60
    )
    mail.outbox.clear()
    assert process_notification(delivery_15.pk, delivery_15.available_at)
    assert len(mail.outbox) == 1
    msg_15 = cast(EmailMultiAlternatives, mail.outbox[0])
    assert_matches_prepared(msg_15, prepared_15)
    assert "attached Excel" not in msg_15.body
    sheet_15 = attached_sheet(msg_15)
    assert any(cell.value == "15-minute values" for cell in sheet_15["A"])

    # 2. Reverse: prepare at 60, fail transiently, flip plant to 15 before within-window retry
    # -> retry sends exact frozen hourly subject, text, HTML, filename, and attachment bytes.
    schedule = configure_reminders(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        expected_member_set=member_set(system.tenant.pk),
        language="en",
        enabled=True,
        recipients=["admin@example.com"],
        times=["11:00", "11:15"],
        now=SLOT,
    )
    slot_2 = SLOT + timedelta(hours=1)
    ids_2 = enqueue_due(slot_2)
    delivery_60 = NotificationDelivery.objects.get(pk=ids_2[0], scheduled_for=slot_2)
    prepare_delivery(delivery_60, slot_2)
    delivery_60.refresh_from_db()
    assert delivery_60.prepared_message is not None
    prepared_60 = deepcopy(delivery_60.prepared_message)
    assert prepared_60["report_context"]["resolution_minutes"] == 60

    with replying(fail_transient):
        assert not process_notification(delivery_60.pk, slot_2)
    delivery_60.refresh_from_db()
    assert delivery_60.status == "retry"
    assert delivery_60.available_at is not None

    set_plant_forecast_interval(
        Member(system.member), system.tenant.pk, system.region.pk, plant.pk, 15
    )
    mail.outbox.clear()
    assert process_notification(delivery_60.pk, delivery_60.available_at)
    assert len(mail.outbox) == 1
    msg_60 = cast(EmailMultiAlternatives, mail.outbox[0])
    assert_matches_prepared(msg_60, prepared_60)
    assert "attached Excel" not in msg_60.body
    sheet_60 = attached_sheet(msg_60)
    assert not any(cell.value == "15-minute values" for cell in sheet_60["A"])

    # 3. Overdue unsent delivery discards stale freeze and recomposes with current interval (15).
    set_plant_forecast_interval(
        Member(system.member), system.tenant.pk, system.region.pk, plant.pk, 60
    )
    slot_3 = SLOT + timedelta(hours=1, minutes=15)
    ids_3 = enqueue_due(slot_3)
    delivery_overdue = NotificationDelivery.objects.get(
        pk__in=ids_3, schedule=schedule, scheduled_for=slot_3
    )
    prepare_delivery(delivery_overdue, slot_3)
    set_plant_forecast_interval(
        Member(system.member), system.tenant.pk, system.region.pk, plant.pk, 15
    )
    mail.outbox.clear()
    overdue_time = slot_3 + timedelta(hours=3)
    assert process_notification(delivery_overdue.pk, overdue_time)
    delivery_overdue.refresh_from_db()
    assert delivery_overdue.prepared_message is not None
    assert delivery_overdue.prepared_message["report_context"]["resolution_minutes"] == 15
    assert "attached Excel" not in mail.outbox[0].body
    assert any(cell.value == "15-minute values" for cell in attached_sheet(mail.outbox[0])["A"])
