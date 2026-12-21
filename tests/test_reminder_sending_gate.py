from datetime import timedelta
from typing import Any

import pytest
from allauth.account.models import EmailAddress
from django.contrib.auth.models import User
from django.core import mail
from django.core.mail.backends.locmem import EmailBackend
from django.db.models import F
from django.test import Client
from django.utils import translation

from pyracast.accounts.authorization import Member
from pyracast.accounts.models import Membership, WorkspaceRole
from pyracast.connections.models import ProviderAccount
from pyracast.errors import DomainError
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
from tests.support.method_email import SENDS, TODAY, TOMORROW, UPDATE_LEAD, enroll_reminder, issue
from tests.support.method_email import local_mail as local_mail
from tests.support.notifications import (
    attached_sheet,
    configured,
    member_bound,
    member_set,
    store,
)

pytestmark = pytest.mark.django_db(transaction=True)


@pytest.fixture
def morning(monkeypatch: pytest.MonkeyPatch) -> tuple[System, ReminderSchedule]:
    system, schedule = configured()
    schedule.times = ["09:00", "10:00"]
    schedule.save(update_fields=("times",))
    facts = enroll_reminder(system, monkeypatch)
    previous_update = SENDS[1] - UPDATE_LEAD - timedelta(days=1)
    issue(facts, TODAY, previous_update, 50)
    issue(facts, TOMORROW, previous_update, 60)
    return system, schedule


@pytest.mark.parametrize("condition", ["one-request", "disabled", "unauthorized", "key-refused"])
def test_both_forecast_emails_are_sent(
    morning: tuple[System, ReminderSchedule], condition: str
) -> None:
    system, schedule = morning
    account = ProviderAccount.objects.filter(pk=system.account.pk)
    if condition == "one-request":
        account.update(daily_quota=1)
    elif condition == "disabled":
        account.update(enabled=False)
    elif condition == "unauthorized":
        account.update(authorized_at=None)
    elif condition == "key-refused":
        account.update(authentication_failed_revision=F("credential_revision"))

    for slot in SENDS:
        now = slot + timedelta(seconds=5)
        ids = enqueue_due(now)
        due = NotificationDelivery.objects.filter(pk__in=ids, scheduled_for=slot).first()
        assert due is not None, slot
        assert process_notification(due.pk, now)

    deliveries = NotificationDelivery.objects.filter(schedule=schedule).order_by("scheduled_for")
    assert list(deliveries.values_list("scheduled_for", "status")) == [
        (slot, "sent") for slot in SENDS
    ]
    assert len(mail.outbox) == 2


@pytest.mark.parametrize("after_claim", [False, True], ids=["before-claim", "before-transmit"])
def test_disabling_the_account_after_scheduling_still_sends(
    morning: tuple[System, ReminderSchedule], monkeypatch: pytest.MonkeyPatch, after_claim: bool
) -> None:
    system, _ = morning
    now = SENDS[0] + timedelta(seconds=5)
    (delivery_id,) = enqueue_due(now)

    def disable() -> None:
        ProviderAccount.objects.filter(pk=system.account.pk).update(enabled=False)

    if after_claim:
        open_mail = EmailBackend.open

        def open_after_claim(backend: EmailBackend) -> bool | None:
            assert NotificationDelivery.objects.get(pk=delivery_id).status == "sending"
            disable()
            return open_mail(backend)

        monkeypatch.setattr(EmailBackend, "open", open_after_claim)
    else:
        disable()

    process_notification(delivery_id, now)

    delivery = NotificationDelivery.objects.get(pk=delivery_id)
    assert (delivery.status, delivery.last_error) == ("sent", "")
    assert len(mail.outbox) == 1


@pytest.mark.parametrize(
    ("condition", "error"),
    [
        ("suspended", "schedule_or_authority_changed"),
        ("outdated-approval", "schedule_or_authority_changed"),
        ("trashed", "schedule_or_authority_changed"),
        ("email-off", "cancelled_by_settings_change"),
        ("clock-removed", "cancelled_by_settings_change"),
        ("invalid-recipient", "invalid_recipient"),
    ],
)
def test_plant_and_schedule_rules_still_stop_a_queued_email(
    morning: tuple[System, ReminderSchedule], condition: str, error: str
) -> None:
    system, schedule = morning
    now = SENDS[0] + timedelta(seconds=5)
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
    elif condition == "clock-removed":
        ReminderSchedule.objects.filter(pk=schedule.pk).update(times=["10:00"])
    else:
        store(schedule, ["invalid-address"])

    assert not process_notification(delivery_id, now)
    delivery = NotificationDelivery.objects.get(pk=delivery_id)
    assert (delivery.status, delivery.last_error) == ("skipped", error)
    assert not mail.outbox


def test_second_edition_labels_a_saved_forecast(
    morning: tuple[System, ReminderSchedule],
) -> None:
    system, _ = morning
    ProviderAccount.objects.filter(pk=system.account.pk).update(daily_quota=1)
    first = SENDS[0] + timedelta(seconds=5)
    (first_id,) = enqueue_due(first)
    assert process_notification(first_id, first)
    now = SENDS[1] + timedelta(seconds=5)
    due = NotificationDelivery.objects.filter(pk__in=enqueue_due(now), scheduled_for=SENDS[1])
    delivery = due.first()
    assert delivery is not None
    assert process_notification(delivery.pk, now)

    delivery.refresh_from_db()
    _, message = mail.outbox
    sentence = "The forecast could not be updated."
    assert delivery.forecast_kind == "saved_complete"
    assert message.subject.endswith("(10:00 edition)")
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
        "times": ["09:00", "10:00"],
    } | changes


def test_email_can_be_enabled_with_a_disabled_account() -> None:
    system = make_system(approved=True)
    ProviderAccount.objects.filter(pk=system.account.pk).update(enabled=False)

    client = client_for(system.member)
    url = reminders_url(system)
    response = client.put(
        url,
        member_bound(client, url, settings_for(expected_revision=0)),
        content_type="application/json",
    )

    assert response.status_code == 200, response.json()
    assert response.json()["state"] == "sending"


def test_a_disabled_account_does_not_change_email_state_or_recipient_limit_warning() -> None:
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
    ProviderAccount.objects.filter(pk=system.account.pk).update(enabled=False)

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


def test_reminder_settings_allow_three_times_with_a_quota_of_two() -> None:
    system = make_system(approved=True)
    ProviderAccount.objects.filter(pk=system.account.pk).update(daily_quota=2)
    client = client_for(system.member)
    url = reminders_url(system)
    times = ["09:00", "10:00", "11:00"]

    current = client.get(url)
    saved = client.put(
        url,
        settings_for(
            expected_revision=0, times=times, expected_member_set=current.json()["member_set"]
        ),
        content_type="application/json",
    )

    assert (current.status_code, current.json()["daily_reminder_limit"], saved.status_code) == (
        200,
        10,
        200,
    )
    assert saved.json()["times"] == times


@pytest.mark.parametrize(
    ("language", "message"),
    [
        ("en", "This plant allows at most 10 delivery times a day."),
        ("tr", "Bu santral günde en fazla 10 gönderim saatine izin verir."),
    ],
)
def test_reminder_limit_is_ten_in_both_languages(language: str, message: str) -> None:
    system = make_system(approved=True)
    ProviderAccount.objects.filter(pk=system.account.pk).update(daily_quota=2)

    with translation.override(language), pytest.raises(DomainError) as caught:
        configure_reminders(
            Member(system.member),
            system.tenant.pk,
            system.region.pk,
            now=NOW,
            expected_member_set=member_set(system.tenant.pk),
            **settings_for(times=[f"{hour:02d}:00" for hour in range(11)]),
        )

    assert (caught.value.code, caught.value.messages) == ("too_many_reminder_times", [message])


@pytest.mark.parametrize("approved", [True, False], ids=["account-off", "approval-outdated"])
def test_invalid_recipient_health_follows_current_plant_approval(approved: bool) -> None:
    system, schedule = configured()
    store(schedule, ["invalid-address"])
    if approved:
        ProviderAccount.objects.filter(pk=system.account.pk).update(enabled=False)
    else:
        Region.objects.filter(pk=system.region.pk).update(revision=F("revision") + 1)

    ids = invalid_recipient_region_ids()
    report = delivery_health(NOW, timedelta(minutes=5))

    assert (ids, report.counts["invalid_reminder_recipients"]) == (
        ({system.region.pk}, 1) if approved else (set(), 0)
    )
