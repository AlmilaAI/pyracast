from datetime import datetime, timedelta
from typing import Literal

import pytest
from allauth.account.models import EmailAddress
from django.contrib.auth import SESSION_KEY
from django.contrib.auth.models import User
from django.contrib.sessions.models import Session
from django.core.mail import EmailMessage
from django.db import connection
from django.test import Client
from django.utils import timezone

from pyracast.accounts.authorization import Member
from pyracast.accounts.models import (
    Membership,
    OutboundMail,
    OutboundMailKind,
    WorkspaceMemberRemoval,
)
from pyracast.erasure import erase_account, is_erased
from pyracast.forecasts.validation import validate_binding
from pyracast.mail.errors import NotSentError
from pyracast.notifications.jobs import process_notification
from pyracast.notifications.models import (
    DeliveryRecipient,
    NotificationDelivery,
    NotificationDeliveryStatus,
    RecipientRole,
    ReminderMemberRole,
    ReminderRecipient,
    ReminderRecipientTie,
    ReminderSchedule,
)
from pyracast.notifications.operations import AddressChoice, MemberChoice
from pyracast.notifications.recipients import Headers
from pyracast.plants.approval import approve_region
from pyracast.regions.operations import submit_region
from tests.support.api import verified_admin
from tests.support.concurrency import row_locked_elsewhere, short_lock_timeout
from tests.support.domain import NOW, FakeAdapter, System, make_system, seed_binding
from tests.support.notification_groups import member, second_workspace
from tests.support.notification_transmission import assert_wire, replying, transmit_forecast
from tests.support.notifications import (
    delivery_envelope,
    pending_address_change,
    queue_forecast_slot,
    save_forecast_schedule,
    ties,
)

pytestmark = pytest.mark.django_db(transaction=True, databases=["default", "auth_cache"])

Departure = Literal["api", "console", "erasure"]
DEPARTURES = ("api", "console", "erasure")
MAILBOX = "team@example.com"
OUTSIDE = "supplier@example.net"
PERSONAL = "personal@example.com"


@pytest.fixture(autouse=True)
def application_time(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(timezone, "now", lambda: NOW)


def membership(user: User, system: System) -> int:
    return Membership.objects.get(user=user, tenant=system.tenant).pk


def depart(system: System, user: User, via: Departure) -> dict[str, int]:
    if via == "erasure":
        preview = erase_account(user.pk, execute=False)
        assert User.objects.get(pk=user.pk).email == user.email
        executed = erase_account(user.pk, execute=True)
        assert executed == preview
        assert is_erased(User.objects.get(pk=user.pk))
        assert not EmailAddress.objects.filter(user=user).exists()
        assert not Membership.objects.filter(user=user).exists()
        return {
            label.removeprefix("notifications."): count
            for label, count in executed.changes.items()
            if label.startswith("notifications.") and label != "notifications.OutboundMail"
        }
    if via == "console":
        client, actor = verified_admin()
        base = f"/admin/workspaces/{system.tenant.pk}/"
        path = f"{base}members/{user.pk}/removal/"
        assert client.get(path).status_code == 200
        response = client.post(path)
        assert response.status_code == 302
        assert response["Location"] == f"{base}#members-title"
    else:
        client = Client()
        actor = system.member
        client.force_login(actor)
        path = f"/api/tenants/{system.tenant.pk}/members/{user.pk}/"
        assert client.delete(path).status_code == 204
    assert not Membership.objects.filter(user=user, tenant=system.tenant).exists()
    assert WorkspaceMemberRemoval.objects.get(user=user, tenant=system.tenant).actor_id == actor.pk
    assert User.objects.filter(pk=user.pk, email=user.email).exists()
    return {}


def reject(delivery: NotificationDelivery, expected: Headers) -> None:
    def refused(message: EmailMessage) -> None:
        assert_wire(message, expected)
        raise NotSentError

    with replying(refused):
        assert not process_notification(delivery.pk, delivery.available_at)
    delivery.refresh_from_db()
    assert delivery.status == "retry"
    assert delivery.transmit_started_at is not None


def schedule_version(schedule: ReminderSchedule) -> tuple[int, datetime, int, str]:
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT revision, effective_from, configured_by_id, xmin::text "
            "FROM notifications_reminderschedule WHERE id = %s",
            [schedule.pk],
        )
        row: tuple[int, datetime, int, str] | None = cursor.fetchone()
    assert row is not None
    return row


def address_rows(schedule: ReminderSchedule) -> list[tuple[int, str, str, list[int]]]:
    return list(schedule.recipient_rows.values_list("pk", "address", "role", "role_members"))


def second_plant(system: System) -> System:
    region = submit_region(
        Member(system.member), system.tenant.pk, name="Second plant", latitude=41, longitude=30
    )
    binding = seed_binding(
        system.admin,
        region.pk,
        provider_account_id=system.account.pk,
        site_id="second-plant",
        capacity_kw=1,
    )
    validate_binding(system.admin, binding.pk, FakeAdapter(), NOW - timedelta(hours=1))
    approve_region(system.admin, region.pk, binding.pk, NOW, verified_market_code=False)
    return System(system.member, system.admin, system.tenant, region, system.account, binding)


def verified_outsider(address: str) -> User:
    user = User.objects.create(username=address, email=address)
    EmailAddress.objects.create(user=user, email=address, verified=True, primary=True)
    return user


def account_sessions(user: User) -> set[str]:
    return {
        session.session_key
        for session in Session.objects.all()
        if session.get_decoded().get(SESSION_KEY) == str(user.pk)
    }


@pytest.mark.parametrize("via", DEPARTURES)
@pytest.mark.parametrize("claim", ["primary", "secondary", "bare", "pending"])
def test_unverified_claim_leaves_independent_forecast_address(via: Departure, claim: str) -> None:
    system = make_system(approved=True)
    if claim == "primary":
        user = member(system, MAILBOX, verified=False)
    else:
        user = member(system, PERSONAL)
    if claim == "bare":
        EmailAddress.objects.filter(user=user).delete()
        user.email = MAILBOX
        user.save(update_fields=["email"])
    elif claim == "secondary":
        EmailAddress.objects.create(user=user, email=MAILBOX, verified=False, primary=False)
    elif claim == "pending":
        pending_address_change(user, MAILBOX)
        assert not EmailAddress.objects.filter(email=MAILBOX).exists()
    client = Client()
    client.force_login(user)
    sessions = account_sessions(user)
    assert len(sessions) == (2 if claim == "pending" else 1)
    outside_plant = save_forecast_schedule(second_workspace(system), [MAILBOX, OUTSIDE])
    schedule = save_forecast_schedule(system, [MAILBOX, OUTSIDE])
    due, foreign_due = queue_forecast_slot(schedule, 0), queue_forecast_slot(outside_plant, 0)
    before = (address_rows(schedule), schedule_version(schedule), delivery_envelope(due))
    foreign_before = (
        address_rows(outside_plant),
        schedule_version(outside_plant),
        delivery_envelope(foreign_due),
    )
    saved_ties = ties(schedule)

    counts = depart(system, user, via)

    if via == "erasure":
        assert not Session.objects.filter(session_key__in=sessions).exists()
    assert saved_ties == {}
    assert (address_rows(schedule), schedule_version(schedule), delivery_envelope(due)) == before
    assert (
        address_rows(outside_plant),
        schedule_version(outside_plant),
        delivery_envelope(foreign_due),
    ) == (foreign_before)
    assert counts == {}
    for delivery in (
        due,
        foreign_due,
        queue_forecast_slot(schedule, 1),
        queue_forecast_slot(outside_plant, 1),
    ):
        transmit_forecast(delivery, ([], [], [MAILBOX, OUTSIDE]))


@pytest.mark.parametrize("verified", [False, True], ids=["unverified", "verified"])
@pytest.mark.parametrize("revoked", [False, True], ids=["unrevoked-history", "revoked-history"])
def test_nonmember_erasure_counts_only_verified_forecast_matches(
    verified: bool, revoked: bool
) -> None:
    system = make_system(approved=True)
    user = User.objects.create(username="outside", email=MAILBOX)
    EmailAddress.objects.create(user=user, email=MAILBOX, verified=verified, primary=True)
    schedule = save_forecast_schedule(system, [MAILBOX, OUTSIDE])
    claimant = member(system, MAILBOX.upper(), verified=False)
    independent = second_workspace(system)
    delivery_only = save_forecast_schedule(independent, [MAILBOX, OUTSIDE])
    ended, marked = queue_forecast_slot(schedule, 0), queue_forecast_slot(schedule, 1)
    separate = queue_forecast_slot(delivery_only, 0)
    separate_next = queue_forecast_slot(delivery_only, 1)
    transmit_forecast(ended, ([], [], [MAILBOX, OUTSIDE]))
    reject(marked, ([], [], [MAILBOX, OUTSIDE]))
    if revoked:
        assert ended.recipient_rows.filter(key=MAILBOX).update(revoked=True) == 1
    delivery_only = save_forecast_schedule(independent, [OUTSIDE])
    independent_version = schedule_version(delivery_only)
    before = schedule_version(schedule)
    deliveries = (ended, marked, separate, separate_next)
    candidates = [delivery_envelope(delivery) for delivery in deliveries]
    stored = address_rows(schedule)

    counts = depart(system, user, "erasure")

    assert EmailAddress.objects.filter(
        user=claimant, verified=False, email=MAILBOX.upper()
    ).exists()
    assert schedule_version(schedule)[0] == before[0] + int(verified)
    assert address_rows(schedule) == (stored[1:] if verified else stored)
    assert [delivery_envelope(delivery) for delivery in deliveries] == [
        rows[1:] if verified else rows for rows in candidates
    ]
    assert schedule_version(delivery_only) == independent_version
    assert counts == (
        {"ReminderRecipient": 1, "ReminderSchedule": 1, "DeliveryRecipient": 4} if verified else {}
    )
    save_forecast_schedule(independent, [MAILBOX, OUTSIDE])
    expected: Headers = ([], [], [OUTSIDE] if verified else [MAILBOX, OUTSIDE])
    for delivery in (marked, separate, separate_next, queue_forecast_slot(schedule, 2)):
        transmit_forecast(delivery, expected)


@pytest.mark.parametrize("keep_notice", [True, False], ids=["retained", "removed"])
def test_erasure_keeps_forecast_destinations_named_only_by_an_address_change_notice(
    keep_notice: bool,
) -> None:
    system = make_system(approved=True)
    user = verified_outsider(MAILBOX)
    schedule = save_forecast_schedule(system, [MAILBOX, OUTSIDE])
    ended = queue_forecast_slot(schedule, 0)
    expected: Headers = ([], [], [MAILBOX, OUTSIDE])
    transmit_forecast(ended, expected)
    waiting = queue_forecast_slot(schedule, 1)
    before = (
        address_rows(schedule),
        schedule_version(schedule),
        delivery_envelope(ended),
        delivery_envelope(waiting),
    )
    assert ties(schedule) == {}

    pending_address_change(user, PERSONAL)()
    user.refresh_from_db()
    assert user.email == PERSONAL
    notice = OutboundMail.objects.get(kind=OutboundMailKind.EMAIL_CHANGED, recipient=MAILBOX)
    assert notice.context["to_email"] == PERSONAL
    if not keep_notice:
        notice.delete()

    counts = depart(system, user, "erasure")

    assert not OutboundMail.objects.filter(kind=OutboundMailKind.EMAIL_CHANGED).exists()
    assert (
        address_rows(schedule),
        schedule_version(schedule),
        delivery_envelope(ended),
        delivery_envelope(waiting),
    ) == before
    assert counts == {}
    for delivery in (waiting, queue_forecast_slot(schedule, 2)):
        transmit_forecast(delivery, expected)


@pytest.mark.parametrize(
    ("via", "separate"),
    [
        ("api", "same-workspace"),
        ("console", "same-workspace"),
        ("erasure", "same-workspace"),
        ("erasure", "foreign-workspace"),
        ("erasure", "history-only"),
    ],
    ids=["api", "console", "erasure-local", "erasure-foreign", "erasure-history"],
)
def test_former_membership_tie_only_withdraws_its_own_plant(via: Departure, separate: str) -> None:
    system = make_system(approved=True)
    user = member(system, PERSONAL)
    independent = second_plant(system) if separate == "same-workspace" else second_workspace(system)
    schedule = save_forecast_schedule(system, [MAILBOX, OUTSIDE])
    first = queue_forecast_slot(schedule, 0)
    transmit_forecast(first, ([], [], [MAILBOX, OUTSIDE]))
    old = schedule.recipient_rows.get(key=MAILBOX)
    ReminderRecipientTie.objects.create(recipient=old, membership_id=membership(user, system))
    other = save_forecast_schedule(independent, [MAILBOX, OUTSIDE])
    ended_other = queue_forecast_slot(other, 0)
    transmit_forecast(ended_other, ([], [], [MAILBOX, OUTSIDE]))
    if separate == "history-only":
        other = save_forecast_schedule(independent, [OUTSIDE])
    marked = queue_forecast_slot(schedule, 1)
    reject(marked, ([], [], [MAILBOX, OUTSIDE]))
    waiting = queue_forecast_slot(schedule, 2)
    waiting_other_first = queue_forecast_slot(other, 1)
    waiting_other = queue_forecast_slot(other, 2)
    assert ties(schedule) == {MAILBOX: [membership(user, system)]}
    assert ties(other) == {}
    history = delivery_envelope(first)
    marked_rows = delivery_envelope(marked)
    waiting_rows = delivery_envelope(waiting)
    survivors = address_rows(schedule)[1:]
    revision = schedule.revision
    other_before = (
        address_rows(other),
        schedule_version(other),
        delivery_envelope(waiting_other_first),
        delivery_envelope(waiting_other),
    )
    other_history = delivery_envelope(ended_other)
    if separate == "history-only":
        assert list(
            DeliveryRecipient.objects.filter(delivery__schedule=other, key=MAILBOX).values_list(
                "delivery_id", "delivery__status"
            )
        ) == [(ended_other.pk, NotificationDeliveryStatus.SENT)]

    counts = depart(system, user, via)

    schedule.refresh_from_db()
    assert address_rows(schedule) == survivors
    assert schedule.revision == revision + 1
    assert not ReminderRecipientTie.objects.filter(recipient_id=old.pk).exists()
    assert delivery_envelope(ended_other) == other_history
    assert delivery_envelope(first) == history
    assert delivery_envelope(marked) == [(*marked_rows[0][:3], True), marked_rows[1]]
    assert delivery_envelope(waiting) == (
        waiting_rows[1:] if via == "erasure" else [(*waiting_rows[0][:3], True), waiting_rows[1]]
    )
    assert (
        address_rows(other),
        schedule_version(other),
        delivery_envelope(waiting_other_first),
        delivery_envelope(waiting_other),
    ) == other_before
    if via == "erasure":
        assert counts == {
            "DeliveryRecipient": 2,
            "ReminderRecipient": 1,
            "ReminderRecipientTie": 1,
            "ReminderSchedule": 1,
        }
    for delivery in (marked, waiting, queue_forecast_slot(schedule, 3)):
        transmit_forecast(delivery, ([], [], [OUTSIDE]))
    other_expected = [OUTSIDE] if separate == "history-only" else [MAILBOX, OUTSIDE]
    for delivery in (waiting_other_first, waiting_other, queue_forecast_slot(other, 3)):
        transmit_forecast(delivery, ([], [], other_expected))


@pytest.mark.parametrize("via", [*DEPARTURES, "no-departure"])
def test_former_tie_never_revokes_another_plants_temporarily_cleared_key(
    via: Departure | Literal["no-departure"],
) -> None:
    system = make_system(approved=True)
    leaving = member(system, PERSONAL)
    first = save_forecast_schedule(system, [MAILBOX, OUTSIDE])
    ReminderRecipientTie.objects.create(
        recipient=first.recipient_rows.get(key=MAILBOX),
        membership_id=membership(leaving, system),
    )
    independent = second_plant(system)
    other = save_forecast_schedule(independent, [MAILBOX, OUTSIDE])
    affected, unrelated = queue_forecast_slot(first, 0), queue_forecast_slot(other, 0)
    assert ties(other) == {}
    other = save_forecast_schedule(independent, [OUTSIDE])
    before = (schedule_version(other), address_rows(other), delivery_envelope(unrelated))

    if via != "no-departure":
        depart(system, leaving, via)

    assert (schedule_version(other), address_rows(other), delivery_envelope(unrelated)) == before
    save_forecast_schedule(independent, [MAILBOX, OUTSIDE])
    expected = [OUTSIDE] if via != "no-departure" else [MAILBOX, OUTSIDE]
    for delivery in (affected, queue_forecast_slot(first, 1)):
        transmit_forecast(delivery, ([], [], expected))
    for delivery in (unrelated, queue_forecast_slot(other, 1)):
        transmit_forecast(delivery, ([], [], [MAILBOX, OUTSIDE]))


@pytest.mark.parametrize("via", DEPARTURES)
def test_departure_removes_renamed_exclusive_key_despite_surviving_tie(via: Departure) -> None:
    system = make_system(approved=True)
    departing = verified_outsider(MAILBOX)
    confirm = pending_address_change(departing, PERSONAL)
    administrator, colleague = "owner@example.com", "colleague@example.com"
    system.member.email = administrator
    system.member.save(update_fields=["email"])
    EmailAddress.objects.create(
        user=system.member, email=administrator, verified=True, primary=True
    )
    survivor = member(system, colleague)
    survivor_id = membership(survivor, system)
    EmailAddress.objects.create(user=survivor, email=MAILBOX.upper(), verified=True, primary=False)
    schedule = save_forecast_schedule(
        system,
        [MAILBOX, OUTSIDE],
        include=True,
        hidden=False,
        address_roles=(AddressChoice(MAILBOX, RecipientRole.BCC, frozenset()),),
        member_roles=(MemberChoice(frozenset({survivor_id}), colleague, RecipientRole.CC),),
    )
    Membership.objects.create(tenant=system.tenant, user=departing)
    chosen_cc = ReminderMemberRole.objects.get(schedule=schedule, membership_id=survivor_id)
    old = schedule.recipient_rows.get(key=MAILBOX)
    assert ties(schedule) == {MAILBOX: [survivor_id]}

    confirm()

    departing.refresh_from_db()
    old.refresh_from_db()
    schedule.refresh_from_db()
    assert (old.address, old.key, old.role, old.role_members) == (PERSONAL, PERSONAL, "bcc", [])
    assert ties(schedule) == {PERSONAL: [survivor_id]}
    before = schedule_version(schedule)
    queued = queue_forecast_slot(schedule, 0)
    counts = depart(system, departing, via)

    assert not ReminderRecipient.objects.filter(pk=old.pk).exists()
    assert ReminderMemberRole.objects.filter(pk=chosen_cc.pk, role=RecipientRole.CC).exists()
    assert schedule_version(schedule)[:3] == (before[0] + 1, *before[1:3])
    assert not queued.recipient_rows.filter(key=PERSONAL, revoked=False).exists()
    if via == "erasure":
        assert counts == {
            "ReminderRecipient": 1,
            "ReminderRecipientTie": 1,
            "ReminderSchedule": 1,
            "DeliveryRecipient": 1,
        }
    for delivery in (queued, queue_forecast_slot(schedule, 1)):
        transmit_forecast(delivery, ([administrator], [colleague], [OUTSIDE]))


@pytest.mark.parametrize("via", DEPARTURES)
@pytest.mark.parametrize("local_holder", [False, True], ids=["foreign-holder", "local-holder"])
def test_departure_checks_open_shared_key_against_local_membership(
    via: Departure, local_holder: bool
) -> None:
    system = make_system(approved=True)
    leaving = member(system, MAILBOX)
    verified_outsider(MAILBOX.upper())
    if local_holder:
        member(system, "Team@example.com")
    schedule = save_forecast_schedule(system, [OUTSIDE])
    unrelated = queue_forecast_slot(schedule, 0)
    unrelated_rows = delivery_envelope(unrelated)
    assert [row[1] for row in unrelated_rows] == [OUTSIDE]
    schedule = save_forecast_schedule(system, [OUTSIDE], include=True)
    ended, marked, waiting = (queue_forecast_slot(schedule, day) for day in range(1, 4))
    before: Headers = ([], [], [OUTSIDE, MAILBOX])
    transmit_forecast(ended, before)
    reject(marked, before)
    assert ties(schedule) == {}
    assert not schedule.recipient_rows.filter(key=MAILBOX).exists()
    history, marked_rows, waiting_rows = (
        delivery_envelope(delivery) for delivery in (ended, marked, waiting)
    )
    version = schedule_version(schedule)
    previous_revocation = None
    previous_rows = []
    if via == "erasure" and not local_holder:
        previous_revocation = queue_forecast_slot(schedule, 4)
        reject(previous_revocation, before)
        assert previous_revocation.recipient_rows.filter(key=MAILBOX).update(revoked=True) == 1
        previous_rows = delivery_envelope(previous_revocation)

    with row_locked_elsewhere(NotificationDelivery, unrelated.pk), short_lock_timeout():
        counts = depart(system, leaving, via)

    assert schedule_version(schedule) == version
    assert delivery_envelope(unrelated) == unrelated_rows
    assert delivery_envelope(ended) == history
    assert delivery_envelope(marked) == (
        marked_rows if local_holder else [marked_rows[0], (*marked_rows[1][:3], True)]
    )
    if local_holder:
        assert delivery_envelope(waiting) == waiting_rows
    elif via == "erasure":
        assert delivery_envelope(waiting) == waiting_rows[:1]
    else:
        assert delivery_envelope(waiting) == [waiting_rows[0], (*waiting_rows[1][:3], True)]
    assert counts == ({"DeliveryRecipient": 2} if via == "erasure" and not local_holder else {})
    if previous_revocation is not None:
        assert delivery_envelope(previous_revocation) == previous_rows
    if not local_holder:
        save_forecast_schedule(system, [OUTSIDE, MAILBOX], include=True)
    expected: Headers = before if local_holder else ([], [], [OUTSIDE])
    transmit_forecast(unrelated, ([], [], [OUTSIDE]))
    for delivery in (marked, waiting):
        transmit_forecast(delivery, expected)
    if previous_revocation is not None:
        transmit_forecast(previous_revocation, ([], [], [OUTSIDE]))
    fresh = "Team@example.com" if local_holder else MAILBOX
    transmit_forecast(queue_forecast_slot(schedule, 5), ([], [], [OUTSIDE, fresh]))


@pytest.mark.parametrize("via", DEPARTURES)
@pytest.mark.parametrize("active", [False, True], ids=["inactive-tie", "active-tie"])
def test_departure_keeps_verified_surviving_tie_but_requires_active_delivery(
    via: Departure, active: bool
) -> None:
    system = make_system(approved=True)
    leaving = member(system, MAILBOX)
    remaining = member(system, MAILBOX.upper(), active=active)
    remaining_id = membership(remaining, system)
    schedule = save_forecast_schedule(system, [MAILBOX, OUTSIDE])
    revision = schedule.revision
    delivery = queue_forecast_slot(schedule, 0)
    stored = address_rows(schedule)
    frozen = delivery_envelope(delivery)
    assert ties(schedule) == {MAILBOX: [membership(leaving, system), remaining_id]}
    assert [row[1] for row in frozen] == [MAILBOX, OUTSIDE]

    counts = depart(system, leaving, via)

    assert ties(schedule) == {MAILBOX: [remaining_id]}
    assert address_rows(schedule) == stored
    schedule.refresh_from_db()
    assert schedule.revision == revision + 1
    if active:
        assert delivery_envelope(delivery) == frozen
    elif via == "erasure":
        assert delivery_envelope(delivery) == frozen[1:]
    else:
        assert delivery_envelope(delivery) == [(*frozen[0][:3], True), frozen[1]]
    if via == "erasure":
        expected_counts = {"ReminderRecipientTie": 1, "ReminderSchedule": 1}
        if not active:
            expected_counts["DeliveryRecipient"] = 1
        assert counts == expected_counts
    expected: Headers = ([], [], [MAILBOX, OUTSIDE] if active else [OUTSIDE])
    for morning in (delivery, queue_forecast_slot(schedule, 1)):
        transmit_forecast(morning, expected)
