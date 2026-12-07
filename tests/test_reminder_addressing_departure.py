from collections.abc import Callable
from datetime import datetime, timedelta
from typing import Any, ClassVar

import pytest
from allauth.account.models import EmailAddress
from django.contrib.auth.models import User
from django.db import connection
from django.test import Client
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from pyracast import erasure, trash
from pyracast.accounts.authorization import Member, Platform
from pyracast.accounts.models import Membership
from pyracast.accounts.operations import remove_workspace_member
from pyracast.erasure import erase_account
from pyracast.errors import ConflictError, ErrorCode
from pyracast.notifications import operations
from pyracast.notifications import recipients as recipient_rows
from pyracast.notifications.jobs import process_notification
from pyracast.notifications.models import (
    DeliveryRecipient,
    NotificationDelivery,
    RecipientRole,
    ReminderMemberRole,
    ReminderRecipient,
    ReminderRecipientTie,
    ReminderSchedule,
)
from pyracast.notifications.operations import configure_reminders
from pyracast.notifications.scheduler import enqueue_due
from pyracast.regions.models import AuditEvent, Region
from pyracast.trash import RETENTION, purge_expired, trash_region
from tests.support.concurrency import behind_open_transaction, paused_in
from tests.support.domain import NOW, System, make_system
from tests.support.notification_groups import member
from tests.support.notification_transmission import replying
from tests.support.notifications import (
    SLOT,
    chosen,
    confirmed_put,
    disclosed,
    member_bound,
    member_set,
    moved,
    pending_address_change,
    store,
)
from tests.support.openapi import components

pytestmark = pytest.mark.django_db(transaction=True)

ADMIN = "admin@example.com"
SHARED = "shared@example.com"
UPPER, ACE = "OPS@XN--BCHER-KVA.DE", "ops@xn--bcher-kva.de"
ALICE, BOB, CAROL = "alice@example.com", "bob@example.com", "carol@example.com"
EXT = "ext@example.org"
Departure = Callable[[System, User], bool]


@pytest.fixture(autouse=True)
def saved_at_now(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(timezone, "now", lambda: NOW)


def workspace() -> tuple[System, User, User]:
    system = make_system(approved=True)
    system.member.email = ADMIN
    system.member.save(update_fields=["email"])
    EmailAddress.objects.create(user=system.member, email=ADMIN, verified=True, primary=True)
    return system, member(system, "alice@example.com"), member(system, "bob@example.com")


def membership(user: User) -> int:
    return Membership.objects.get(user=user).pk


def url(system: System, suffix: str = "") -> str:
    return f"/api/tenants/{system.tenant.pk}/regions/{system.region.pk}/reminders/{suffix}"


def schedule_of(system: System) -> ReminderSchedule:
    return ReminderSchedule.objects.get(region=system.region)


def answer(system: System, user: User) -> dict[str, Any]:
    client = Client()
    client.force_login(user)
    body: dict[str, Any] = client.get(url(system)).json()
    return body


def save(system: System, suffix: str = "", **changes: Any) -> Any:
    client = Client()
    client.force_login(system.member)
    body = {
        "enabled": True,
        "include_workspace_members": True,
        "language": "en",
        "recipients": [],
        "times": ["10:00"],
        "expected_revision": schedule_of(system).revision
        if ReminderSchedule.objects.filter(region=system.region).exists()
        else 0,
        "hide_recipients": False,
    } | changes
    response = (
        client.post(
            url(system, suffix),
            member_bound(client, url(system), body),
            content_type="application/json",
        )
        if suffix
        else confirmed_put(client, url(system), body)
    )
    assert response.status_code == 200, response.content
    return response.json()


def events(system: System) -> int:
    return AuditEvent.objects.filter(
        region=system.region, action="reminder_schedule_updated"
    ).count()


def remove(system: System, user: User) -> bool:
    return remove_workspace_member(Member(system.member), system.tenant.pk, user.pk)


def erase(_: System, user: User) -> bool:
    return bool(erase_account(user.pk, execute=True).changes)


def remove_from_console(system: System, user: User) -> bool:
    assert not Membership.objects.filter(user=system.admin).exists()
    return remove_workspace_member(Platform(system.admin), system.tenant.pk, user.pk)


DEPARTURES = [pytest.param(remove, id="removal"), pytest.param(erase, id="erasure")]
ALL_DEPARTURES = [*DEPARTURES, pytest.param(remove_from_console, id="console")]


def slot(day: int) -> datetime:
    return SLOT + timedelta(days=day)


def queued_on(system: System, day: int) -> int:
    due = slot(day)
    return NotificationDelivery.objects.get(
        pk__in=enqueue_due(due), schedule__region=system.region, scheduled_for=due
    ).pk


def assert_send(
    system: System, expected: recipient_rows.Headers, day: int, delivery_id: int | None = None
) -> None:
    if delivery_id is None:
        delivery_id = queued_on(system, day)
    with replying(lambda message: None) as sent:
        assert process_notification(delivery_id, slot(day))
    (message,) = sent
    assert (list(message.to), list(message.cc), list(message.bcc)) == expected
    assert recipient_rows.carries_exactly(message, expected)


def schedule_snapshot(schedule: ReminderSchedule) -> tuple[Any, ...]:
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT *, xmin::text FROM notifications_reminderschedule WHERE id = %s",
            [schedule.pk],
        )
        row: tuple[Any, ...] | None = cursor.fetchone()
    assert row is not None
    return row


def other_schedule(system: System) -> ReminderSchedule:
    region = Region.objects.create(
        tenant=system.tenant,
        name="Second plant",
        latitude=39,
        longitude=27,
        timezone="Europe/Istanbul",
    )
    return ReminderSchedule.objects.create(
        region=region,
        hide_recipients=False,
        effective_from=NOW,
        configured_by=system.member,
    )


def schedule_writes(captured: CaptureQueriesContext) -> list[str]:
    return [
        query["sql"]
        for query in captured.captured_queries
        if query["sql"].startswith('UPDATE "notifications_reminderschedule"')
    ]


def stored_roles(schedule: ReminderSchedule) -> dict[int, str]:
    return dict(
        ReminderMemberRole.objects.filter(schedule=schedule).values_list("membership_id", "role")
    )


def tied_to(row: ReminderRecipient) -> set[int]:
    return set(row.ties.values_list("membership_id", flat=True))


def outsider_with(address: str) -> User:
    user = User.objects.create(username=f"outsider:{address}", email=address)
    EmailAddress.objects.create(user=user, email=address, verified=True, primary=True)
    return user


def owner_schedule(system: System, bob: User, *, hidden: bool = False) -> None:
    save(
        system,
        recipients=[EXT],
        address_roles=[{"address": EXT, "role": "cc", "memberships": []}],
        hide_recipients=hidden,
    )
    chosen(schedule_of(system), bob, RecipientRole.BCC)


@pytest.mark.parametrize(
    "departure", [*DEPARTURES, pytest.param(remove_from_console, id="console")]
)
@pytest.mark.parametrize("hidden", [False, True], ids=["visible", "hidden"])
def test_a_departure_keeps_the_saved_settings_and_all_other_recipients(
    departure: Departure, hidden: bool
) -> None:
    system, alice, bob = workspace()
    member(system, CAROL)
    owner_schedule(system, bob, hidden=hidden)
    before = schedule_snapshot(schedule_of(system))
    logged = events(system)
    if hidden:
        assert_send(system, ([], [], [EXT, ADMIN, ALICE, BOB, CAROL]), 0)
        expected: recipient_rows.Headers = ([], [], [EXT, ADMIN, BOB, CAROL])
    else:
        assert_send(system, ([ADMIN], [EXT, ALICE, CAROL], [BOB]), 0)
        expected = ([ADMIN], [EXT, CAROL], [BOB])
    queued = queued_on(system, 1)

    with CaptureQueriesContext(connection) as captured:
        assert departure(system, alice)

    assert_send(system, expected, 1, queued)
    assert_send(system, expected, 2)
    assert schedule_writes(captured) == []
    assert schedule_snapshot(schedule_of(system)) == before
    assert events(system) == logged
    admin = answer(system, system.member)
    assert admin["hide_recipients"] is hidden
    if not hidden:
        assert [(r["address"], r["placement"]) for r in admin["addresses"]["members"]] == [
            (ADMIN, "to"),
            (BOB, "bcc"),
            (CAROL, "cc"),
        ]
        assert [(r["address"], r["placement"]) for r in admin["addresses"]["added"]] == [
            (EXT, "cc"),
        ]
    assert "hidden_by_departure" not in admin
    assert "hidden_by_departure" not in answer(system, bob)


@pytest.mark.parametrize("departure", DEPARTURES)
@pytest.mark.parametrize("bob_copy", [False, True], ids=["default", "explicit-copy"])
def test_the_only_to_leaves_and_copy_choices_stay(departure: Departure, bob_copy: bool) -> None:
    system, alice, bob = workspace()
    carol = member(system, CAROL)
    save(system)
    schedule = schedule_of(system)
    chosen(schedule, system.member, RecipientRole.CC)
    chosen(schedule, alice, RecipientRole.TO)
    chosen(schedule, carol, RecipientRole.CC)
    if bob_copy:
        chosen(schedule, bob, RecipientRole.CC)
    before = schedule_snapshot(schedule)
    assert_send(system, ([ALICE], [ADMIN, BOB, CAROL], []), 0)
    queued = queued_on(system, 1)

    with CaptureQueriesContext(connection) as captured:
        assert departure(system, alice)

    expected: recipient_rows.Headers = (
        ([], [ADMIN, BOB, CAROL], []) if bob_copy else ([BOB], [ADMIN, CAROL], [])
    )
    assert_send(system, expected, 1, queued)
    assert_send(system, expected, 2)
    assert schedule_writes(captured) == []
    assert schedule_snapshot(schedule) == before


@pytest.mark.parametrize("departure", DEPARTURES)
@pytest.mark.parametrize("case", ["tied", "untied", "tied elsewhere", "held", "unicode", "ascii"])
def test_departure_distinguishes_another_verified_holder_from_the_leaving_address(
    departure: Departure, case: str
) -> None:
    system, alice, bob = workspace()
    address = "strasse@example.org" if case in ("unicode", "ascii") else ALICE
    if case == "tied elsewhere":
        EmailAddress.objects.filter(user=bob).update(verified=False)
        moved(bob, ALICE.upper())
    if case != "tied":
        moved(alice, "alice.other@example.com")
    if case == "held":
        outsider_with(ALICE.upper())
    if case == "unicode":
        outsider_with("stra\u00dfe@example.org")
    if case == "ascii":
        outsider_with("Strasse@example.org")
    bound = {"tied": [membership(alice)]}.get(case, [])
    save(
        system,
        include_workspace_members=False,
        recipients=[address, EXT],
        address_roles=[
            {"address": address, "role": "to", "memberships": bound},
            {"address": EXT, "role": "cc", "memberships": []},
        ],
    )
    if case != "tied":
        EmailAddress.objects.create(user=alice, email=address, verified=True, primary=False)
    row = ReminderRecipient.objects.get(schedule=schedule_of(system), address=address)
    if case == "tied elsewhere":
        ReminderRecipientTie.objects.create(recipient=row, membership_id=membership(bob))
    expected_ties = [membership(bob)] if case == "tied elsewhere" else bound
    assert tied_to(row) == set(expected_ties)
    assert_send(system, ([address], [EXT], []), 0)
    queued = queued_on(system, 1)
    before = schedule_of(system)
    keep = case in ("held", "ascii")

    assert departure(system, alice)

    assert ReminderRecipient.objects.filter(pk=row.pk).exists() is keep
    assert schedule_of(system).revision == before.revision + (not keep)
    delivery_rows = DeliveryRecipient.objects.filter(delivery_id=queued, address=address)
    if keep or departure is remove:
        assert delivery_rows.get().revoked is (not keep)
    else:
        assert not delivery_rows.exists()
    expected: recipient_rows.Headers = ([address] if keep else [], [EXT], [])
    assert_send(system, expected, 1, queued)
    assert_send(system, expected, 2)


def test_erasure_removes_a_key_that_only_the_leaving_account_verifies() -> None:
    system, alice, _ = workspace()
    address = "kate@example.org"
    outsider_with("\u212aate@example.org")
    save(system, include_workspace_members=False, recipients=[address, EXT])
    moved(alice, address)
    row = ReminderRecipient.objects.get(schedule=schedule_of(system), address=address)
    assert tied_to(row) == set()
    assert_send(system, ([], [], [address, EXT]), 0)
    queued = queued_on(system, 1)
    delivery_rows = DeliveryRecipient.objects.filter(delivery_id=queued, address=address)
    assert delivery_rows.exists()

    assert erase(system, alice)

    assert not ReminderRecipient.objects.filter(pk=row.pk).exists()
    assert not delivery_rows.exists()
    assert_send(system, ([], [], [EXT]), 1, queued)
    assert_send(system, ([], [], [EXT]), 2)


@pytest.mark.parametrize("departure", ALL_DEPARTURES)
@pytest.mark.parametrize("typed", [False, True], ids=["shared-member", "shared-typed"])
def test_a_departure_writes_no_choice_and_the_remaining_holder_keeps_a_shared_key(
    departure: Departure, typed: bool
) -> None:
    first, other = "Ops@Strasse.de", "ops@strasse.de"
    system, alice, bob = workspace()
    moved(alice, first)
    moved(bob, other)
    bob_id = membership(bob)
    options: dict[str, Any] = {}
    if typed:
        options = {
            "include_workspace_members": False,
            "recipients": [first],
            "address_roles": [
                {
                    "address": first,
                    "role": "bcc",
                    "memberships": [membership(alice), bob_id],
                }
            ],
        }
    save(system, **options)
    main = schedule_of(system)
    if not typed:
        chosen(main, alice, RecipientRole.BCC)
        chosen(main, bob, RecipientRole.TO)
    separate = other_schedule(system)
    untouched = schedule_snapshot(separate)
    before = schedule_snapshot(main)
    to = [] if typed else [ADMIN]
    assert_send(system, (to, [], [first]), 0)
    queued = queued_on(system, 1)

    assert departure(system, alice)

    assert schedule_snapshot(separate) == untouched
    if typed:
        assert_send(system, ([], [], [first]), 1, queued)
        assert_send(system, ([], [], [first]), 2)
        row = ReminderRecipient.objects.get(schedule=main)
        assert (row.role, row.role_members, tied_to(row)) == ("bcc", [], {bob_id})
        assert schedule_of(system).revision == main.revision + 1
    else:
        assert_send(system, ([ADMIN, first], [], []), 1, queued)
        assert_send(system, ([ADMIN, other], [], []), 2)
        assert schedule_snapshot(main) == before
    assert stored_roles(main) == ({} if typed else {bob_id: "to"})


@pytest.mark.django_db(transaction=True, databases=["default", "auth_cache"])
@pytest.mark.parametrize("departure", ALL_DEPARTURES)
@pytest.mark.parametrize("include", [True, False], ids=["members", "members off"])
def test_a_row_tied_only_to_the_leaving_member_goes_although_a_successor_verified_its_key(
    departure: Departure, include: bool
) -> None:
    system, alice, bob = workspace()
    first, other = "Ops@Example.org", "ops@example.org"
    moved(alice, first)
    supplier = [] if include else [EXT]
    save(
        system,
        include_workspace_members=include,
        recipients=[first, *supplier],
        address_roles=[
            {"address": first, "role": "bcc", "memberships": [membership(alice)]},
            *({"address": address, "role": "to", "memberships": []} for address in supplier),
        ],
    )
    moved(alice, "alice.new@example.com")
    confirm = pending_address_change(bob, other)
    if include:
        assert_send(system, ([ADMIN], [BOB], [first, alice.email]), 0)
    else:
        assert_send(system, (supplier, [], [first]), 0)
    queued = queued_on(system, 1)
    confirm()
    before = schedule_of(system)
    row_id = ReminderRecipient.objects.get(schedule=before, address=first).pk
    separate = other_schedule(system)
    untouched = schedule_snapshot(separate)
    logged = events(system)

    assert departure(system, alice)

    if include:
        assert_send(system, ([ADMIN], [first], []), 1, queued)
        assert_send(system, ([ADMIN], [other], []), 2)
    else:
        assert_send(system, (supplier, [], []), 1, queued)
        assert_send(system, (supplier, [], []), 2)
    assert not ReminderRecipient.objects.filter(pk=row_id).exists()
    after = schedule_of(system)
    assert not after.hide_recipients
    assert stored_roles(after) == {}
    assert (after.configured_by_id, after.effective_from) == (
        before.configured_by_id,
        before.effective_from,
    )
    assert after.revision == before.revision + 1
    assert events(system) == logged
    assert schedule_snapshot(separate) == untouched


@pytest.mark.parametrize("departure", ALL_DEPARTURES)
def test_departing_inactive_member_does_not_start_delivery_to_a_hidden_address(
    departure: Departure,
) -> None:
    system, alice, bob = workspace()
    supplier, ops = "supplier@example.org", "ops@example.org"
    moved(alice, ops)
    save(
        system,
        include_workspace_members=False,
        recipients=[supplier, ops],
        address_roles=[
            {"address": supplier, "role": "to", "memberships": []},
            {"address": ops, "role": "bcc", "memberships": [membership(alice)]},
        ],
    )
    moved(alice, ALICE)
    alice.is_active = False
    alice.save(update_fields=["is_active"])
    EmailAddress.objects.create(user=bob, email=ops, verified=True)
    row = ReminderRecipient.objects.get(schedule=schedule_of(system), address=ops)
    assert tied_to(row) == {membership(alice)}
    expected: recipient_rows.Headers = ([supplier], [], [])
    assert_send(system, expected, 0)
    queued = queued_on(system, 1)

    assert departure(system, alice)

    assert not ReminderRecipient.objects.filter(pk=row.pk).exists()
    assert_send(system, expected, 1, queued)
    assert_send(system, expected, 2)


@pytest.mark.parametrize("departure", ALL_DEPARTURES)
def test_a_departure_deletes_an_alias_tied_only_to_the_leaving_member_and_a_later_save_adds_none(
    departure: Departure,
) -> None:
    system, alice, bob = workspace()
    ops = "ops@example.org"
    moved(alice, ops)
    save(
        system,
        recipients=[ops],
        address_roles=[{"address": ops, "role": "bcc", "memberships": [membership(alice)]}],
    )
    moved(alice, ALICE)
    EmailAddress.objects.create(user=bob, email=ops, verified=True)
    schedule = schedule_of(system)
    chosen(schedule, bob, RecipientRole.CC)
    row = ReminderRecipient.objects.get(schedule=schedule, address=ops)
    assert tied_to(row) == {membership(alice)}
    assert_send(system, ([ADMIN], [BOB], [ops, ALICE]), 0)
    queued = queued_on(system, 1)

    assert departure(system, alice)

    expected: recipient_rows.Headers = ([ADMIN], [BOB], [])
    assert_send(system, expected, 1, queued)
    assert_send(system, expected, 2)
    assert not ReminderRecipient.objects.filter(pk=row.pk).exists()
    assert stored_roles(schedule) == {membership(bob): "cc"}
    assert schedule_of(system).revision == schedule.revision + 1

    listed = answer(system, system.member)["addresses"]["recipients"]
    save(system, recipients=listed, times=["10:00", "12:00"])

    assert not ReminderRecipient.objects.filter(schedule=schedule).exists()
    assert stored_roles(schedule) == {membership(bob): "cc"}
    assert_send(system, expected, 3)


@pytest.mark.parametrize("departure", ALL_DEPARTURES)
def test_a_departure_deletes_only_the_leaving_tie_of_a_row_tied_to_another_membership(
    departure: Departure,
) -> None:
    system, alice, bob = workspace()
    supplier, ops = "supplier@example.org", "ops@example.org"
    moved(alice, ops)
    dan = member(system, ops, verified=False)
    save(
        system,
        include_workspace_members=False,
        recipients=[supplier, ops],
        address_roles=[
            {"address": supplier, "role": "to", "memberships": []},
            {"address": ops, "role": "bcc", "memberships": [membership(alice)]},
        ],
    )
    dan.is_active = False
    dan.save(update_fields=["is_active"])
    moved(alice, ALICE)
    EmailAddress.objects.create(user=bob, email=ops, verified=True)
    schedule = schedule_of(system)
    row = ReminderRecipient.objects.get(schedule=schedule, address=ops)
    ReminderRecipientTie.objects.create(recipient=row, membership_id=membership(dan))
    assert tied_to(row) == {membership(alice), membership(dan)}
    assert_send(system, ([supplier], [], [ops]), 0)
    queued = queued_on(system, 1)

    assert departure(system, alice)

    row.refresh_from_db()
    assert (row.role, row.role_members, tied_to(row)) == ("bcc", [], {membership(dan)})
    assert stored_roles(schedule) == {}
    assert schedule_of(system).revision == schedule.revision + 1
    assert_send(system, ([supplier], [], []), 1, queued)
    assert_send(system, ([supplier], [], []), 2)


@pytest.mark.parametrize(
    "departure",
    [pytest.param(remove, id="removal"), pytest.param(remove_from_console, id="console")],
)
def test_a_removal_keeps_another_plants_untied_address_that_an_old_tie_of_the_member_names(
    departure: Departure,
) -> None:
    system, alice, _ = workspace()
    dispatch = "dispatch@example.org"
    elsewhere = other_schedule(system)
    store(elsewhere, [dispatch], {dispatch: [membership(alice)]})
    save(system, include_workspace_members=False, recipients=[dispatch, EXT])
    schedule = schedule_of(system)
    row = ReminderRecipient.objects.get(schedule=schedule, address=dispatch)
    assert tied_to(row) == set()
    expected: recipient_rows.Headers = ([], [], [dispatch, EXT])
    assert_send(system, expected, 0)
    queued = queued_on(system, 1)
    before = schedule_snapshot(schedule)

    assert departure(system, alice)

    assert not ReminderRecipient.objects.filter(schedule=elsewhere).exists()
    assert ReminderRecipient.objects.filter(pk=row.pk).exists()
    assert schedule_snapshot(schedule) == before
    assert_send(system, expected, 1, queued)
    assert_send(system, expected, 2)


@pytest.mark.parametrize("departure", ALL_DEPARTURES)
@pytest.mark.parametrize("tied", [False, True], ids=["untied", "tied"])
def test_a_departure_writes_no_typed_choice_and_a_resting_to_counts_again(
    departure: Departure, tied: bool
) -> None:
    system, _, _ = workspace()
    dave = member(system, ACE, verified=False) if tied else None
    outsider_with(ACE)
    save(
        system,
        recipients=[ACE],
        address_roles=[{"address": ACE, "role": "to", "memberships": []}],
    )
    row = ReminderRecipient.objects.get(schedule=schedule_of(system), address=ACE)
    if dave is not None:
        moved(dave, "dave@example.com")
        EmailAddress.objects.filter(user=dave).update(verified=True)
        ReminderRecipientTie.objects.create(recipient=row, membership_id=membership(dave))
    assert tied_to(row) == ({membership(dave)} if dave is not None else set())
    carol = member(system, CAROL)
    chosen(schedule_of(system), carol, RecipientRole.BCC)
    moved(carol, UPPER)
    copies = [ALICE, BOB, *(["dave@example.com"] if tied else [])]
    assert_send(system, ([ADMIN], copies, [ACE]), 0)
    queued = queued_on(system, 1)
    before = schedule_snapshot(schedule_of(system))
    separate = other_schedule(system)
    untouched = schedule_snapshot(separate)

    assert departure(system, carol)

    shown: recipient_rows.Headers = ([ACE, ADMIN], copies, [])
    assert_send(system, shown, 1, queued)
    assert_send(system, shown, 2)
    row = ReminderRecipient.objects.get(schedule=schedule_of(system))
    assert (row.role, row.role_members) == ("to", [])
    assert schedule_snapshot(schedule_of(system)) == before
    assert schedule_snapshot(separate) == untouched

    previewed = save(system, "preview/", recipients=[ACE])
    saved = save(system, recipients=[ACE])
    assert previewed["addresses"] == saved["addresses"]
    assert [(r["address"], r["placement"]) for r in saved["addresses"]["added"]] == [(ACE, "to")]
    assert_send(system, shown, 3)


FORMER, BOB_NEW = "bob.former@example.com", "bob.new@example.com"


@pytest.mark.parametrize("departure", ALL_DEPARTURES)
def test_a_remaining_members_former_address_the_leaving_person_now_holds_goes_with_her(
    departure: Departure,
) -> None:
    system, alice, bob = workspace()
    moved(bob, FORMER)
    save(
        system,
        recipients=[FORMER],
        address_roles=[{"address": FORMER, "role": "bcc", "memberships": [membership(bob)]}],
    )
    moved(bob, BOB_NEW)
    EmailAddress.objects.create(user=alice, email=FORMER, verified=True, primary=False)
    schedule = schedule_of(system)
    chosen(schedule, bob, RecipientRole.CC)
    row = ReminderRecipient.objects.get(schedule=schedule, address=FORMER)
    assert tied_to(row) == {membership(bob)}
    assert_send(system, ([ADMIN], [ALICE], [FORMER, BOB_NEW]), 0)
    queued = queued_on(system, 1)
    assert DeliveryRecipient.objects.filter(delivery_id=queued, key=FORMER).exists()

    assert departure(system, alice)

    assert not ReminderRecipient.objects.filter(pk=row.pk).exists()
    assert not DeliveryRecipient.objects.filter(
        delivery_id=queued, key=FORMER, revoked=False
    ).exists()
    assert stored_roles(schedule) == {membership(bob): "cc"}
    assert schedule_of(system).revision == schedule.revision + 1
    expected: recipient_rows.Headers = ([ADMIN], [BOB_NEW], [])
    assert_send(system, expected, 1, queued)
    assert_send(system, expected, 2)


@pytest.mark.parametrize("hidden", [False, True], ids=["visible", "hidden"])
def test_erasure_of_an_outsider_deletes_its_row_and_writes_no_choice(hidden: bool) -> None:
    system, _, bob = workspace()
    moved(bob, FORMER)
    save(
        system,
        recipients=[FORMER],
        address_roles=[{"address": FORMER, "role": "bcc", "memberships": [membership(bob)]}],
        hide_recipients=hidden,
    )
    moved(bob, BOB_NEW)
    outsider = outsider_with(FORMER)
    separate = other_schedule(system)
    untouched = schedule_snapshot(separate)
    before = schedule_of(system)
    if hidden:
        assert_send(system, ([], [], [FORMER, ADMIN, ALICE, BOB_NEW]), 0)
    else:
        assert_send(system, ([ADMIN], [ALICE], [FORMER, BOB_NEW]), 0)
    queued = queued_on(system, 1)

    erased = erase_account(outsider.pk, execute=True)

    after = schedule_of(system)
    expected: recipient_rows.Headers = (
        ([], [], [ADMIN, ALICE, BOB_NEW]) if hidden else ([ADMIN], [ALICE, BOB_NEW], [])
    )
    assert_send(system, expected, 1, queued)
    assert_send(system, expected, 2)
    assert stored_roles(after) == {}
    assert after.hide_recipients is hidden
    assert after.revision == before.revision + 1
    assert erased.changes["notifications.ReminderSchedule"] == 1
    assert erased.changes["notifications.ReminderRecipient"] == 1
    assert "notifications.ReminderMemberRole" not in erased.changes
    assert schedule_snapshot(separate) == untouched


@pytest.mark.parametrize("departure", DEPARTURES)
@pytest.mark.parametrize("hidden", [False, True], ids=["visible", "hidden"])
def test_a_schedule_with_nothing_of_the_departing_person_is_untouched(
    departure: Departure, hidden: bool
) -> None:
    system, alice, _ = workspace()
    save(system, hide_recipients=hidden, include_workspace_members=False, recipients=[EXT])
    separate = other_schedule(system)
    schedules = (schedule_of(system), separate)
    snapshot = [schedule_snapshot(schedule) for schedule in schedules]
    expected: recipient_rows.Headers = ([], [], [EXT])
    assert_send(system, expected, 0)
    queued = queued_on(system, 1)

    with CaptureQueriesContext(connection) as captured:
        if departure is erase:
            erased = erase_account(alice.pk, execute=True)
            assert erased.changes.get("notifications.ReminderSchedule") is None
        else:
            assert departure(system, alice)

    assert_send(system, expected, 1, queued)
    assert_send(system, expected, 2)
    assert schedule_writes(captured) == []
    assert [schedule_snapshot(schedule) for schedule in schedules] == snapshot


@pytest.mark.parametrize("departure", DEPARTURES)
def test_the_administrator_can_hide_then_show_the_same_recipients_after_a_departure(
    departure: Departure,
) -> None:
    system, alice, bob = workspace()
    member(system, CAROL)
    owner_schedule(system, bob)
    assert_send(system, ([ADMIN], [EXT, ALICE, CAROL], [BOB]), 0)
    queued = queued_on(system, 1)

    assert departure(system, alice)

    assert not schedule_of(system).hide_recipients
    visible = ([ADMIN], [EXT, CAROL], [BOB])
    assert_send(system, visible, 1, queued)
    assert_send(system, visible, 2)
    assert save(system, hide_recipients=True, recipients=[EXT])["hide_recipients"] is True
    assert_send(system, ([], [], [EXT, ADMIN, BOB, CAROL]), 3)
    assert save(system, recipients=[EXT])["hide_recipients"] is False
    assert_send(system, visible, 4)


class Purge:
    blocked: ClassVar[list[str]] = []

    @staticmethod
    def at_schedules() -> None:
        Purge.blocked.extend(waiting_on_this_transaction())


def waiting_on_this_transaction() -> list[str]:
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT relation::regclass::text FROM pg_locks WHERE locktype = 'tuple'"
            " AND pg_backend_pid() = ANY(pg_blocking_pids(pid))"
        )
        return sorted(row[0] for row in cursor.fetchall())


def a_trashed_region_whose_visible_schedule_holds_only_a_choice_of(
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[System, User, int]:
    system, alice, _ = workspace()
    save(system)
    chosen(schedule_of(system), alice, RecipientRole.BCC)
    schedule_id = schedule_of(system).pk
    trash_region(Member(system.member), system.tenant.pk, system.region.pk)
    deleting = trash._delete

    def delete(rows: Any, budget: Any) -> None:
        if rows.model is ReminderSchedule:
            Purge.at_schedules()
        deleting(rows, budget)

    monkeypatch.setattr(trash, "_delete", delete)
    monkeypatch.setattr(Purge, "blocked", [])
    return system, alice, schedule_id


def test_an_erasure_waits_for_a_purge_of_a_trashed_region_of_its_workspace(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, alice, schedule_id = a_trashed_region_whose_visible_schedule_holds_only_a_choice_of(
        monkeypatch
    )

    purged, erased = paused_in(
        monkeypatch,
        Purge,
        "at_schedules",
        lambda: purge_expired(NOW + RETENTION),
        lambda: erase_account(alice.pk, execute=True),
    )

    assert Purge.blocked == [Region._meta.db_table]
    assert purged["regions"] == 1
    assert "notifications.ReminderSchedule" not in erased.changes
    assert not ReminderSchedule.objects.filter(pk=schedule_id).exists()
    assert not Membership.objects.filter(user=alice).exists()


def test_a_purge_of_a_trashed_region_of_the_workspace_waits_for_an_erasure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, alice, schedule_id = a_trashed_region_whose_visible_schedule_holds_only_a_choice_of(
        monkeypatch
    )
    erase_recipients = recipient_rows.erase_account_recipients

    def observed(*args: Any) -> dict[str, int]:
        Purge.blocked.extend(waiting_on_this_transaction())
        return erase_recipients(*args)

    monkeypatch.setattr(erasure, "erase_account_recipients", observed)

    erased, purged = paused_in(
        monkeypatch,
        erasure,
        "erase_account_recipients",
        lambda: erase_account(alice.pk, execute=True),
        lambda: purge_expired(NOW + RETENTION),
    )

    assert Purge.blocked == [Region._meta.db_table]
    assert "notifications.ReminderSchedule" not in erased.changes
    assert purged["regions"] == 1
    assert not ReminderSchedule.objects.filter(pk=schedule_id).exists()


def saving(system: System) -> Callable[[], str]:
    settings: dict[str, Any] = {
        "enabled": True,
        "recipients": [],
        "include_workspace_members": True,
        "times": ["10:00"],
        "language": "en",
        "now": NOW,
        "hide_recipients": False,
        "expected_member_set": member_set(system.tenant.pk),
    }
    digest = disclosed(system.member, system.tenant.pk, system.region.pk, **settings)

    def run() -> str:
        configure_reminders(
            Member(system.member), system.tenant.pk, system.region.pk, disclosure=digest, **settings
        )
        return "saved"

    return run


@pytest.mark.parametrize(
    ("departure", "owner", "step"),
    [
        pytest.param(remove, recipient_rows, "remove_member_recipients", id="removal"),
        pytest.param(erase, erasure, "_forget_identity", id="erasure"),
    ],
)
@pytest.mark.parametrize("save_first", [True, False])
def test_a_departure_keeps_the_mode_and_refuses_a_save_previewed_before_it(
    monkeypatch: pytest.MonkeyPatch,
    departure: Callable[[System, User], bool],
    owner: object,
    step: str,
    save_first: bool,
) -> None:
    system, _, bob = workspace()
    hidden = {"memberships": [membership(bob)], "address": bob.email, "role": "bcc"}
    save(system, hide_recipients=True, member_roles=[hidden])
    run = saving(system)

    def departing() -> str:
        return "departed" if departure(system, bob) else ""

    def saving_or_refused() -> str:
        try:
            return run()
        except ConflictError as error:
            return error.code

    if save_first:
        saved, departed = paused_in(
            monkeypatch, operations, "store_member_choices", saving_or_refused, departing
        )
    else:
        departed, saved = paused_in(monkeypatch, owner, step, departing, saving_or_refused)

    assert departed == "departed"
    assert saved == ("saved" if save_first else ErrorCode.REMINDER_SCHEDULE_CHANGED)
    assert schedule_of(system).hide_recipients is not save_first


@pytest.mark.parametrize("departure", ALL_DEPARTURES)
def test_a_save_previewed_while_a_typed_address_was_a_members_is_refused_after_they_leave(
    departure: Departure,
) -> None:
    system, alice, _ = workspace()
    save(
        system,
        include_workspace_members=False,
        recipients=[EXT],
        address_roles=[{"address": EXT, "role": "to", "memberships": []}],
    )
    client = Client()
    client.force_login(system.member)
    body = {
        "enabled": True,
        "recipients": [EXT, ALICE],
        "include_workspace_members": False,
        "times": ["10:00"],
        "language": "en",
        "hide_recipients": False,
        "expected_revision": schedule_of(system).revision,
    }
    preview = client.post(
        url(system, "preview/"),
        member_bound(client, url(system), body),
        content_type="application/json",
    )
    assert preview.status_code == 200
    revision = schedule_of(system).revision

    assert departure(system, alice)

    assert schedule_of(system).revision == revision
    response = client.put(
        url(system),
        member_bound(client, url(system), body | {"disclosure": preview.json()["disclosure"]}),
        content_type="application/json",
    )
    assert response.status_code == 409
    assert response.json()["code"] == "reminder_disclosure_changed"
    assert not ReminderRecipient.objects.filter(key=ALICE).exists()


@pytest.mark.parametrize("change", ["leaves", "joins"])
@pytest.mark.parametrize("hidden", [True, False], ids=["hidden", "visible"])
def test_a_draft_opened_before_the_members_changed_is_refused_and_a_reopened_one_saves(
    change: str, hidden: bool
) -> None:
    system, alice, _ = workspace()
    save(system, include_workspace_members=False, recipients=[EXT], hide_recipients=hidden)
    opened = answer(system, system.member)
    assert answer(system, alice)["member_set"] is None
    body = {
        "enabled": True,
        "recipients": [EXT, ALICE],
        "include_workspace_members": False,
        "times": ["10:00"],
        "language": "en",
        "hide_recipients": hidden,
        "expected_revision": opened["revision"],
        "expected_member_set": opened["member_set"],
    }
    client = Client()
    client.force_login(system.member)

    if change == "leaves":
        assert remove(system, alice)
    else:
        member(system, CAROL)

    assert schedule_of(system).revision == opened["revision"]
    preview = client.post(url(system, "preview/"), body, content_type="application/json")
    assert (preview.status_code, preview.json()["code"]) == (409, "reminder_schedule_changed")
    current = body | {"expected_member_set": answer(system, system.member)["member_set"]}
    digest = client.post(url(system, "preview/"), current, content_type="application/json")
    stale = client.put(
        url(system),
        body | {"disclosure": digest.json()["disclosure"]},
        content_type="application/json",
    )
    assert (stale.status_code, stale.json()["code"]) == (409, "reminder_schedule_changed")
    assert not ReminderRecipient.objects.filter(key=ALICE).exists()
    assert schedule_of(system).revision == opened["revision"]

    reopened = answer(system, system.member)
    assert reopened["member_set"] != opened["member_set"]
    saved = confirmed_put(
        client,
        url(system),
        body
        | {"recipients": [EXT], "times": ["11:00"], "expected_member_set": reopened["member_set"]},
    )
    assert saved.status_code == 200, saved.content
    assert saved.json()["addresses"]["recipients"] == [EXT]


@pytest.mark.parametrize("hidden", [True, False], ids=["hidden", "visible"])
def test_a_preview_or_save_without_the_member_token_is_refused_and_stores_nothing(
    hidden: bool,
) -> None:
    system, alice, _ = workspace()
    save(system, include_workspace_members=False, recipients=[EXT], hide_recipients=hidden)
    opened = answer(system, system.member)
    body = {
        "enabled": True,
        "recipients": [EXT, ALICE],
        "include_workspace_members": False,
        "times": ["10:00"],
        "language": "en",
        "hide_recipients": hidden,
        "expected_revision": opened["revision"],
    }
    client = Client()
    client.force_login(system.member)
    assert remove(system, alice)

    preview = client.post(url(system, "preview/"), body, content_type="application/json")
    assert (preview.status_code, preview.json()["code"]) == (409, "reminder_schedule_changed")
    current = body | {"expected_member_set": answer(system, system.member)["member_set"]}
    disclosure = client.post(url(system, "preview/"), current, content_type="application/json")
    assert disclosure.status_code == 200, disclosure.content
    digest = disclosure.json()["disclosure"]
    saved = client.put(
        url(system),
        body | ({"disclosure": digest} if digest else {}),
        content_type="application/json",
    )
    assert (saved.status_code, saved.json()["code"]) == (409, "reminder_schedule_changed")
    stored = answer(system, system.member)
    assert (stored["revision"], stored["addresses"]["recipients"]) == (opened["revision"], [EXT])
    assert not ReminderRecipient.objects.filter(key=ALICE).exists()


def test_the_api_schema_requires_the_member_token_without_a_default() -> None:
    form = components()["ReminderInput"]

    assert "expected_member_set" in form["required"]
    assert "default" not in form["properties"]["expected_member_set"]


@pytest.mark.parametrize("omitted", [False, True], ids=["none", "omitted"])
@pytest.mark.parametrize("preview", [True, False], ids=["preview", "save"])
@pytest.mark.parametrize("hidden", [True, False], ids=["hidden", "visible"])
def test_configure_reminders_without_the_member_token_stores_no_departed_address(
    omitted: bool, preview: bool, hidden: bool
) -> None:
    system, alice, _ = workspace()
    save(system, include_workspace_members=False, recipients=[EXT], hide_recipients=hidden)
    opened = answer(system, system.member)
    settings: dict[str, Any] = {
        "enabled": True,
        "recipients": [EXT, ALICE],
        "include_workspace_members": False,
        "times": ["10:00"],
        "language": "en",
        "now": NOW,
        "hide_recipients": hidden,
        "expected_revision": opened["revision"],
    }
    assert remove(system, alice)
    if not (preview or hidden):
        current = answer(system, system.member)["member_set"]
        settings["disclosure"] = disclosed(
            system.member,
            system.tenant.pk,
            system.region.pk,
            expected_member_set=current,
            **settings,
        )
    supplied: dict[str, Any] = {} if omitted else {"expected_member_set": None}

    with pytest.raises(TypeError if omitted else ConflictError) as refused:
        configure_reminders(
            Member(system.member),
            system.tenant.pk,
            system.region.pk,
            preview=preview,
            **settings,
            **supplied,
        )

    if isinstance(refused.value, ConflictError):
        assert refused.value.code == ErrorCode.REMINDER_SCHEDULE_CHANGED
    stored = answer(system, system.member)
    assert (stored["revision"], stored["addresses"]["recipients"]) == (opened["revision"], [EXT])
    assert not ReminderRecipient.objects.filter(key=ALICE).exists()


@pytest.mark.parametrize("departure", DEPARTURES)
@pytest.mark.parametrize("typed", [False, True], ids=["disclosure", "revision"])
def test_a_save_refuses_a_changed_disclosure_or_a_deleted_typed_row(
    departure: Departure, typed: bool
) -> None:
    system, alice, _ = workspace()
    addresses = [ALICE] if typed else []
    save(system, recipients=addresses)
    client = Client()
    client.force_login(system.member)
    body = {
        "enabled": True,
        "recipients": addresses,
        "include_workspace_members": True,
        "times": ["10:00"],
        "language": "en",
        "hide_recipients": False,
        "expected_revision": schedule_of(system).revision,
    }
    preview = client.post(
        url(system, "preview/"),
        member_bound(client, url(system), body),
        content_type="application/json",
    )
    assert preview.status_code == 200

    assert departure(system, alice)

    response = client.put(
        url(system),
        member_bound(client, url(system), body | {"disclosure": preview.json()["disclosure"]}),
        content_type="application/json",
    )
    assert response.status_code == 409
    assert response.json()["code"] == (
        "reminder_schedule_changed" if typed else "reminder_disclosure_changed"
    )


@pytest.mark.django_db(transaction=True, databases=["default", "auth_cache"])
@pytest.mark.parametrize("departure", DEPARTURES)
@pytest.mark.parametrize("when", ["before the read", "after the read", "after the commit"])
def test_a_confirmation_around_an_unrelated_departure_keeps_the_default_copy(
    departure: Departure, when: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    system, alice, bob = workspace()
    save(system)
    assert_send(system, ([ADMIN], [ALICE, BOB], []), 0)
    confirm = pending_address_change(bob, BOB_NEW)

    def depart() -> bool:
        return departure(system, alice)

    if when == "before the read":
        _, departed = behind_open_transaction(confirm, depart)
    elif when == "after the read":
        departed, _ = paused_in(
            monkeypatch,
            recipient_rows,
            "plan_departure",
            depart,
            confirm,
            after=True,
            require_blocking=True,
        )
    else:
        departed = depart()
        confirm()

    assert departed
    assert stored_roles(schedule_of(system)) == {}
    assert_send(system, ([ADMIN], [BOB_NEW], []), 1)


def delivery_row_statements(system: System, departing: User) -> list[str]:
    with CaptureQueriesContext(connection) as captured:
        assert remove(system, departing)
    return [
        query["sql"]
        for query in captured.captured_queries
        if '"notifications_deliveryrecipient"' in query["sql"]
    ]


def test_a_removal_selects_the_rows_it_revokes_by_key_and_reads_none_without_an_address() -> None:
    system, alice, _ = workspace()
    save(system, hide_recipients=True)
    queued = queued_on(system, 0)
    nameless = User.objects.create(username="nameless")
    Membership.objects.create(tenant=system.tenant, user=nameless)

    assert delivery_row_statements(system, nameless) == []
    found = delivery_row_statements(system, alice)

    selections = [sql for sql in found if sql.startswith("SELECT")]
    assert len(selections) == 1
    assert '"notifications_deliveryrecipient"."key" IN (\'alice@example.com\')' in selections[0]
    assert DeliveryRecipient.objects.filter(delivery_id=queued, revoked=True).count() == 1
