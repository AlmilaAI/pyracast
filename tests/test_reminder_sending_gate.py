from datetime import timedelta
from typing import Any

import pytest
from allauth.account.models import EmailAddress
from django.contrib.auth.models import User
from django.core import mail
from django.db.models import F
from django.test import Client

from pyracast.accounts.authorization import Member
from pyracast.accounts.models import Membership, WorkspaceRole
from pyracast.notifications.jobs import process_notification
from pyracast.notifications.models import (
    NotificationDelivery,
    NotificationSettings,
    ReminderSchedule,
)
from pyracast.notifications.operations import configure_reminders, invalid_recipient_region_ids
from pyracast.notifications.scheduler import enqueue_due
from pyracast.orchestration.delivery_health import delivery_health
from pyracast.regions.models import Region
from tests.support.domain import NOW, System, make_system
from tests.support.method_email import TODAY, TOMORROW, UPDATE_LEAD, enroll_reminder, issue
from tests.support.method_email import local_mail as local_mail
from tests.support.notifications import (
    SLOT,
    attached_sheet,
    configured,
    member_set,
    store,
)

pytestmark = pytest.mark.django_db(transaction=True)


@pytest.fixture
def morning(monkeypatch: pytest.MonkeyPatch) -> tuple[System, ReminderSchedule]:
    system, schedule = configured()
    facts = enroll_reminder(system, monkeypatch)
    previous_update = SLOT - UPDATE_LEAD - timedelta(days=1)
    issue(facts, TODAY, previous_update, 50)
    issue(facts, TOMORROW, previous_update, 60)
    return system, schedule


def test_the_forecast_email_is_sent_once(morning: tuple[System, ReminderSchedule]) -> None:
    _, schedule = morning
    now = SLOT + timedelta(seconds=5)
    (delivery_id,) = enqueue_due(now)
    assert process_notification(delivery_id, now)
    assert enqueue_due(now + timedelta(hours=8)) == [delivery_id]

    deliveries = NotificationDelivery.objects.filter(schedule=schedule)
    assert list(deliveries.values_list("scheduled_for", "status")) == [(SLOT, "sent")]
    assert len(mail.outbox) == 1


@pytest.mark.parametrize(
    ("condition", "error"),
    [
        ("suspended", "schedule_or_authority_changed"),
        ("outdated-approval", "schedule_or_authority_changed"),
        ("trashed", "schedule_or_authority_changed"),
        ("email-off", "cancelled_by_settings_change"),
        ("invalid-recipient", "invalid_recipient"),
    ],
)
def test_plant_and_schedule_rules_still_stop_a_queued_email(
    morning: tuple[System, ReminderSchedule], condition: str, error: str
) -> None:
    system, schedule = morning
    now = SLOT + timedelta(seconds=5)
    (delivery_id,) = enqueue_due(now)
    region = Region.objects.filter(pk=system.region.pk)
    if condition == "suspended":
        region.update(status="suspended")
    elif condition == "outdated-approval":
        region.update(revision=F("revision") + 1)
    elif condition == "trashed":
        region.update(deleted_at=now)
    elif condition == "email-off":
        ReminderSchedule.objects.filter(pk=schedule.pk).update(enabled=False)
    else:
        store(schedule, ["invalid-address"])

    assert not process_notification(delivery_id, now)
    delivery = NotificationDelivery.objects.get(pk=delivery_id)
    assert (delivery.status, delivery.last_error) == ("skipped", error)
    assert not mail.outbox


def test_email_labels_a_saved_forecast(
    morning: tuple[System, ReminderSchedule],
) -> None:
    now = SLOT + timedelta(seconds=5)
    (delivery_id,) = enqueue_due(now)
    assert process_notification(delivery_id, now)

    delivery = NotificationDelivery.objects.get(pk=delivery_id)
    (message,) = mail.outbox
    sentence = "The forecast could not be updated."
    assert delivery.forecast_kind == "saved_complete"
    assert "edition" not in message.subject
    assert sentence in message.body
    assert delivery.prepared_message is not None
    assert sentence in delivery.prepared_message["html"]
    assert any(
        isinstance(cell.value, str) and cell.value.startswith(sentence)
        for cell in attached_sheet(message)["A"]
    )


def client_for(user: User) -> Client:
    client = Client()
    client.force_login(user)
    return client


def reminders_url(system: System) -> str:
    return f"/api/tenants/{system.tenant.pk}/regions/{system.region.pk}/reminders/"


def settings_for(**changes: Any) -> dict[str, Any]:
    return {
        "enabled": True,
        "include_workspace_members": False,
        "language": "en",
        "recipients": ["ops@example.com"],
    } | changes


def test_every_member_reads_the_same_email_state_and_one_recipient_limit_warning() -> None:
    system = make_system(approved=True)
    viewer = User.objects.create(username="viewer", email="viewer@example.com")
    Membership.objects.create(tenant=system.tenant, user=viewer, role=WorkspaceRole.VIEWER)
    EmailAddress.objects.create(user=viewer, email=viewer.email, verified=True, primary=True)
    NotificationSettings.objects.update_or_create(pk=1, defaults={"max_recipients": 2})
    configure_reminders(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        now=NOW,
        expected_member_set=member_set(system.tenant.pk),
        **settings_for(include_workspace_members=True),
    )

    site_url = f"/api/tenants/{system.tenant.pk}/sites/"
    states = []
    for actor in (system.member, viewer):
        client = client_for(actor)
        settings = client.get(reminders_url(system))
        sites = client.get(site_url)
        assert (settings.status_code, sites.status_code) == (200, 200)
        states.append((settings.json()["state"], sites.json()["results"][0]["reminder"]["state"]))
    members = client_for(system.member).get(f"/api/tenants/{system.tenant.pk}/members/")
    assert members.status_code == 200
    assert (states, members.json()["plants_at_recipient_limit"]) == (
        [("sending", "sending"), ("sending", "sending")],
        1,
    )


@pytest.mark.parametrize("approved", [True, False], ids=["approved", "approval-outdated"])
def test_invalid_recipient_health_follows_current_plant_approval(approved: bool) -> None:
    system, schedule = configured()
    store(schedule, ["invalid-address"])
    if not approved:
        Region.objects.filter(pk=system.region.pk).update(revision=F("revision") + 1)

    ids = invalid_recipient_region_ids()
    report = delivery_health(NOW, timedelta(minutes=5))

    assert (ids, report.counts["invalid_reminder_recipients"]) == (
        ({system.region.pk}, 1) if approved else (set(), 0)
    )
# Run once beside this change.
