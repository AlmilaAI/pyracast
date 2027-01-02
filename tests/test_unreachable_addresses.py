from collections.abc import Callable
from datetime import date, timedelta

import pytest
from django.contrib.auth.models import User
from django.test import Client, override_settings
from django.utils import timezone

from pyracast.accounts.authorization import Member, Platform
from pyracast.accounts.models import Membership, SupportVisit, Tenant, WorkspaceRole
from pyracast.accounts.operations import remove_workspace_member
from pyracast.erasure import erase_account
from pyracast.errors import DomainError, ForbiddenError
from pyracast.mail.errors import NotSentError
from pyracast.notifications.jobs import process_notification
from pyracast.notifications.mail_returns import close_as_mistake, record_return, sent_to
from pyracast.notifications.models import (
    MailReturn,
    NotificationDeliveryStatus,
    ReturnKind,
    UnreachableAddress,
    UnreachableEnding,
    UnreachableState,
)
from pyracast.notifications.operations import recipient_limit, set_recipient_limit
from pyracast.notifications.recipients import effective_recipients
from pyracast.notifications.retention import (
    close_unlisted_addresses,
    purge_closed_unreachable,
    trim_rendered_mail,
)
from pyracast.notifications.unreachable_decisions import Decision, code_typed, decide
from pyracast.notifications.unreachable_rule import address_state, is_silent
from pyracast.retention import RETENTION
from pyracast.trash import restore_region, trash_region
from pyracast.workspace_deletion import delete_workspace, purge_bin
from tests.support.auth_lifecycle import PASSWORD, mailed_code, submit
from tests.support.concurrency import behind_open_transaction
from tests.support.domain import NOW, System
from tests.support.mail_returns import (
    accepted,
    another_plant,
    came_back,
    cards,
    decide_over_http,
    entry_of,
    leave,
    mailed_system,
    sent_on_day,
)
from tests.support.notification_groups import member, second_workspace
from tests.support.notification_transmission import replying
from tests.support.notifications import (
    LOCAL_MAIL,
    SLOT,
    pending_address_change,
    queue_forecast_slot,
    save_forecast_schedule,
)
from tests.support.workspaces import signed_in

pytestmark = pytest.mark.django_db(transaction=True, databases=["default", "auth_cache"])

LEFT = "left@firm.example"
PLANNER = "planner@firm.example"
ADVISER = "adviser@adviser.example"


def state_of(address: str) -> str:
    return entry_of(address).state


@pytest.mark.parametrize(
    ("days", "vouched", "silent", "state"),
    [
        ([], False, False, UnreachableState.REFUSED),
        ([], True, True, UnreachableState.REFUSED),
        ([date(2026, 11, 9)], False, False, UnreachableState.TOLD),
        ([date(2026, 11, 9), date(2026, 11, 9)], False, False, UnreachableState.TOLD),
        ([date(2026, 11, 9), date(2026, 11, 10)], False, False, UnreachableState.PAUSED),
        ([date(2026, 11, 9)], True, False, UnreachableState.PAUSED),
        ([date(2026, 11, 9), date(2026, 11, 10)], True, True, UnreachableState.DOMAIN),
    ],
)
def test_the_days_of_the_returns_decide_the_state(
    days: list[date], vouched: bool, silent: bool, state: UnreachableState
) -> None:
    assert address_state(days, vouched=vouched, domain_silent=silent) == state


def test_a_domain_is_silent_once_several_of_its_addresses_and_no_other_came_back() -> None:
    assert is_silent("firm.example", {"a", "b"}, {"a", "b"})
    assert not is_silent("firm.example", {"a", "b"}, {"a"})
    assert not is_silent("firm.example", {"a"}, {"a"})
    assert not is_silent("gmail.com", {"a", "b"}, {"a", "b"})


def test_a_first_return_marks_a_second_day_pauses_and_still_works_sends_again() -> None:
    system = mailed_system()
    member(system, LEFT)
    schedule = save_forecast_schedule(system, [PLANNER], include=True)
    everybody = {system.member.email, LEFT, PLANNER}
    first = sent_on_day(schedule, 0)
    came_back(system.admin, first, LEFT)
    assert state_of(LEFT) == UnreachableState.TOLD
    (card,) = cards(system)
    assert (card["kind"], card["address"], card["state"]) == ("member", LEFT, "told")
    assert (card["returned_on"], card["mailed"]) == ("2026-11-10", True)

    second = queue_forecast_slot(schedule, 1)
    assert leave(second) == everybody
    now = came_back(system.admin, second, LEFT)
    assert state_of(LEFT) == UnreachableState.PAUSED
    assert cards(system)[0]["state"] == "paused"
    third = queue_forecast_slot(schedule, 2)
    assert leave(third) == everybody - {LEFT}
    assert set(effective_recipients(schedule)) == everybody

    decide(Member(system.member), system.tenant.pk, entry_of(LEFT).pk, Decision.WORKS, now)
    assert cards(system) == []
    fourth = queue_forecast_slot(schedule, 3)
    assert leave(fourth) == everybody
    came_back(system.admin, fourth, LEFT)
    assert state_of(LEFT) == UnreachableState.PAUSED


def test_two_returns_of_one_day_and_repeated_records_do_not_pause() -> None:
    system = mailed_system()
    schedule = save_forecast_schedule(system, [LEFT, PLANNER])
    other = save_forecast_schedule(another_plant(system), [LEFT, PLANNER])
    first, same_day = sent_on_day(schedule, 0), sent_on_day(other, 0)
    came_back(system.admin, first, LEFT)
    came_back(system.admin, first, LEFT)
    # The day of the email counts, not the day its return was read.
    came_back(system.admin, same_day, LEFT, after=timedelta(hours=30))
    assert state_of(LEFT) == UnreachableState.TOLD
    assert MailReturn.objects.count() == 2


def test_a_full_mailbox_belongs_to_its_email_and_a_refusal_waits_without_a_pause() -> None:
    system = mailed_system()
    schedule = save_forecast_schedule(system, [LEFT, ADVISER, PLANNER])
    for day in range(2):
        delivery = sent_on_day(schedule, day)
        came_back(system.admin, delivery, LEFT, ReturnKind.FULL)
        came_back(system.admin, delivery, ADVISER, ReturnKind.REFUSED)
    assert not UnreachableAddress.objects.filter(key=LEFT).exists()
    assert [(card["address"], card["state"]) for card in cards(system)] == [(ADVISER, "refused")]
    third = queue_forecast_slot(schedule, 2)
    assert leave(third) == {LEFT, ADVISER, PLANNER}

    came_back(system.admin, third, LEFT, ReturnKind.FULL)
    came_back(system.admin, third, LEFT, ReturnKind.GONE)
    came_back(system.admin, third, LEFT, ReturnKind.FULL)
    came_back(system.admin, third, ADVISER, ReturnKind.GONE)
    assert {card["address"]: card["state"] for card in cards(system)} == {
        LEFT: "told",
        ADVISER: "told",
    }
    assert MailReturn.objects.get(delivery=third, key=LEFT).kind == ReturnKind.GONE
    fourth = sent_on_day(schedule, 3)
    came_back(system.admin, fourth, ADVISER, ReturnKind.REFUSED)
    assert entry_of(ADVISER).returned_on == date(2026, 11, 12)


def test_the_last_recipient_of_a_plant_goes_on_receiving() -> None:
    system = mailed_system()
    schedule = save_forecast_schedule(system, [LEFT])
    for day in range(2):
        came_back(system.admin, sent_on_day(schedule, day), LEFT)
    assert state_of(LEFT) == UnreachableState.PAUSED
    (card,) = cards(system)
    assert card["only_reader_of"] == [system.region.name]
    third = queue_forecast_slot(schedule, 2)
    assert leave(third) == {LEFT}

    refused = decide_over_http(system, card["id"], "unlist")
    assert (refused.status_code, refused.json()["code"]) == (400, "recipient_required")
    assert system.region.name in refused.json()["message"]
    save_forecast_schedule(system, [LEFT, PLANNER])
    assert leave(queue_forecast_slot(schedule, 3)) == {PLANNER}


def test_a_list_of_paused_addresses_only_goes_on_receiving() -> None:
    system = mailed_system()
    schedule = save_forecast_schedule(system, [LEFT, ADVISER])
    for day in range(2):
        delivery = sent_on_day(schedule, day)
        came_back(system.admin, delivery, LEFT)
        came_back(system.admin, delivery, ADVISER)
    assert {state_of(LEFT), state_of(ADVISER)} == {UnreachableState.PAUSED}
    assert leave(queue_forecast_slot(schedule, 2)) == {LEFT, ADVISER}


def test_a_silent_domain_pauses_nobody_and_advises_no_removal() -> None:
    system = mailed_system()
    member(system, LEFT)
    schedule = save_forecast_schedule(system, [LEFT, PLANNER, ADVISER])
    first = sent_on_day(schedule, 0)
    came_back(system.admin, first, LEFT)
    assert state_of(LEFT) == UnreachableState.TOLD
    came_back(system.admin, first, PLANNER)
    assert {state_of(LEFT), state_of(PLANNER)} == {UnreachableState.DOMAIN}

    second = sent_on_day(schedule, 1)
    now = came_back(system.admin, second, LEFT)
    came_back(system.admin, second, PLANNER)
    (card,) = cards(system)
    assert (card["kind"], card["address"]) == ("domain", "firm.example")
    assert set(card["came_back"]) == {LEFT, PLANNER}
    assert leave(queue_forecast_slot(schedule, 2)) == {LEFT, PLANNER, ADVISER}
    assert decide_over_http(system, card["id"], "unlist").status_code == 400

    decide(Member(system.member), system.tenant.pk, card["id"], Decision.WORKS, now)
    assert cards(system) == []
    third = sent_on_day(schedule, 3)
    came_back(system.admin, third, LEFT)
    assert state_of(LEFT) == UnreachableState.PAUSED


def test_the_card_of_a_whole_domain_names_no_person() -> None:
    system = mailed_system()
    leaver = member(system, LEFT)
    schedule = save_forecast_schedule(system, [LEFT, PLANNER, ADVISER])
    delivery = sent_on_day(schedule, 0)
    pending_address_change(leaver, "new@works.example")()
    came_back(system.admin, delivery, PLANNER)
    came_back(system.admin, delivery, LEFT)
    (card,) = cards(system)
    assert (card["kind"], card["address"]) == ("domain", "firm.example")
    assert (card["user_id"], card["changed_to"]) == (None, "")


def test_one_address_that_answers_gives_its_domain_back() -> None:
    system = mailed_system()
    member(system, LEFT)
    schedule = save_forecast_schedule(system, [LEFT, PLANNER, ADVISER])
    for day in range(2):
        delivery = sent_on_day(schedule, day)
        came_back(system.admin, delivery, LEFT)
        came_back(system.admin, delivery, PLANNER)
    code_typed(PLANNER, NOW + timedelta(days=3))
    assert state_of(LEFT) == UnreachableState.PAUSED
    assert UnreachableAddress.objects.get(key=PLANNER).closed_as == UnreachableEnding.CODE


def test_a_removed_person_does_not_speak_for_the_domain() -> None:
    system = mailed_system()
    third = "third@firm.example"
    leaver = member(system, LEFT)
    schedule = save_forecast_schedule(system, [LEFT, PLANNER, third, ADVISER])
    delivery = sent_on_day(schedule, 0)
    for address in (LEFT, PLANNER, third):
        came_back(system.admin, delivery, address)
    assert remove_workspace_member(Member(system.member), system.tenant.pk, leaver.pk)
    assert {state_of(PLANNER), state_of(third)} == {UnreachableState.DOMAIN}


def test_a_removal_ends_the_matter_and_a_late_return_opens_no_other() -> None:
    system = mailed_system()
    leaver = member(system, LEFT)
    schedule = save_forecast_schedule(system, [PLANNER], include=True)
    first, second = sent_on_day(schedule, 0), sent_on_day(schedule, 1)
    came_back(system.admin, first, LEFT)
    assert remove_workspace_member(Member(system.member), system.tenant.pk, leaver.pk)
    closed = UnreachableAddress.objects.get(key=LEFT)
    assert (closed.closed_as, closed.membership) == (UnreachableEnding.REMOVED, None)
    assert cards(system) == []
    came_back(system.admin, second, LEFT)
    assert not UnreachableAddress.objects.filter(closed_at=None).exists()
    assert MailReturn.objects.get(delivery=second).entry is None


def test_a_typed_address_ends_with_its_place_on_the_lists() -> None:
    system = mailed_system()
    schedule = save_forecast_schedule(system, [LEFT, PLANNER])
    other = save_forecast_schedule(another_plant(system), [LEFT, PLANNER])
    came_back(system.admin, sent_on_day(schedule, 0), LEFT)
    (card,) = cards(system)
    assert (card["kind"], card["user_id"]) == ("typed", None)
    frozen = queue_forecast_slot(schedule, 1)
    assert decide_over_http(system, card["id"], "unlist").status_code == 204
    assert effective_recipients(schedule) == effective_recipients(other) == [PLANNER]
    assert leave(frozen) == {PLANNER}
    assert UnreachableAddress.objects.get().closed_as == UnreachableEnding.REMOVED
    # Pressed again on an old page.
    assert decide_over_http(system, card["id"], "unlist").status_code == 204
    assert decide_over_http(system, card["id"] + 1, "works").status_code == 404


def test_a_plant_in_the_bin_keeps_its_last_reader_when_the_others_drop_the_address() -> None:
    system = mailed_system()
    schedule = save_forecast_schedule(system, [LEFT, PLANNER])
    alone, shared = another_plant(system, "Alone"), another_plant(system, "Shared")
    only_reader = save_forecast_schedule(alone, [LEFT])
    one_of_two = save_forecast_schedule(shared, [LEFT, PLANNER])
    came_back(system.admin, sent_on_day(schedule, 0), LEFT)
    for plant in (alone, shared):
        trash_region(Member(system.member), system.tenant.pk, plant.region.pk)
    (card,) = cards(system)
    assert decide_over_http(system, card["id"], "unlist").status_code == 204
    assert cards(system) == []
    lists = [effective_recipients(row) for row in (schedule, only_reader, one_of_two)]
    assert lists == [[PLANNER], [LEFT], [PLANNER]]
    restore_region(Member(system.member), system.tenant.pk, alone.region.pk)
    (back,) = cards(system)
    assert (back["id"], back["only_reader_of"]) == (card["id"], ["Alone"])


@pytest.mark.parametrize("joins_later", [False, True])
def test_a_member_off_the_lists_stays_off_a_plant_that_leaves_the_bin(joins_later: bool) -> None:
    system = mailed_system()
    if not joins_later:
        member(system, LEFT)
    schedule = save_forecast_schedule(system, [LEFT, PLANNER])
    alone, shared = another_plant(system, "Alone"), another_plant(system, "Shared")
    only_reader = save_forecast_schedule(alone, [LEFT])
    one_of_two = save_forecast_schedule(shared, [LEFT, PLANNER])
    came_back(system.admin, sent_on_day(schedule, 0), LEFT)
    for plant in (alone, shared):
        trash_region(Member(system.member), system.tenant.pk, plant.region.pk)
    if joins_later:
        accepted(system, LEFT, WorkspaceRole.VIEWER)
    (card,) = cards(system)
    assert decide_over_http(system, card["id"], "unlist").status_code == 204
    for plant in (alone, shared):
        restore_region(Member(system.member), system.tenant.pk, plant.region.pk)
    for row in (schedule, only_reader, one_of_two):
        row.refresh_from_db()
    lists = [effective_recipients(row) for row in (schedule, only_reader, one_of_two)]
    assert lists == [[PLANNER], [LEFT], [PLANNER]]
    (back,) = cards(system)
    assert (back["id"], back["only_reader_of"]) == (card["id"], ["Alone"])


def test_the_settings_of_the_plant_end_the_matter_too() -> None:
    system = mailed_system()
    schedule = save_forecast_schedule(system, [LEFT, PLANNER])
    came_back(system.admin, sent_on_day(schedule, 0), LEFT)
    save_forecast_schedule(system, [PLANNER])
    assert UnreachableAddress.objects.get().closed_as == UnreachableEnding.REMOVED


def test_a_member_off_the_list_keeps_the_access_and_the_card() -> None:
    system = mailed_system()
    leaver = member(system, LEFT)
    schedule = save_forecast_schedule(system, [PLANNER], include=True)
    for day in range(2):
        came_back(system.admin, sent_on_day(schedule, day), LEFT)
    (card,) = cards(system)
    assert decide_over_http(system, card["id"], "unlist").status_code == 204
    (card,) = cards(system)
    assert (card["user_id"], card["state"], card["mailed"]) == (leaver.pk, "paused", False)
    assert Membership.objects.filter(user=leaver).exists()
    schedule.refresh_from_db()
    assert LEFT not in effective_recipients(schedule)
    assert decide_over_http(system, card["id"], "works").status_code == 204
    assert cards(system) == []


def test_the_card_follows_a_member_who_changes_the_address() -> None:
    system = mailed_system()
    leaver = member(system, LEFT)
    schedule = save_forecast_schedule(system, [LEFT, PLANNER])
    first, second = sent_on_day(schedule, 0), sent_on_day(schedule, 1)
    came_back(system.admin, first, LEFT)
    pending_address_change(leaver, "new@firm.example")()
    (card,) = cards(system)
    assert (card["address"], card["changed_to"]) == (LEFT, "new@firm.example")
    assert (card["user_id"], card["mailed"]) == (leaver.pk, True)
    # Recorded only after the change; the same person, so the same card.
    came_back(system.admin, second, LEFT)
    assert [row["id"] for row in cards(system)] == [card["id"]]
    third = sent_on_day(schedule, 2)
    came_back(system.admin, third, "new@firm.example")
    (joined,) = cards(system)
    assert joined["address"] == "new@firm.example"
    assert decide_over_http(system, joined["id"], "works").status_code == 204
    assert cards(system) == []


def test_a_change_of_address_before_the_first_record_still_finds_the_person() -> None:
    system = mailed_system()
    leaver = member(system, LEFT)
    schedule = save_forecast_schedule(system, [PLANNER], include=True)
    delivery = sent_on_day(schedule, 0)
    pending_address_change(leaver, "new@firm.example")()
    came_back(system.admin, delivery, LEFT)
    (card,) = cards(system)
    assert (card["user_id"], card["changed_to"]) == (leaver.pk, "new@firm.example")


def confirmed_by_code(reader: User) -> Callable[[str], int]:
    reader.set_unusable_password()
    reader.save(update_fields=["password"])
    client = Client(enforce_csrf_checks=True)
    client.force_login(reader)
    path = "auth/reauthenticate/code/"
    assert submit(client, f"{path}request", {"email": reader.email}).status_code == 200
    return lambda code: int(submit(client, f"{path}confirm", {"code": code}).status_code)


def reset_by_code(reader: User) -> Callable[[str], int]:
    client = Client(enforce_csrf_checks=True)
    assert submit(client, "auth/password/request", {"email": reader.email}).status_code == 401

    def confirm(code: str) -> int:
        data = {"key": code, "password": f"{PASSWORD}new"}
        return int(submit(client, "auth/password/reset", data).status_code)

    return confirm


@pytest.mark.parametrize(("asked", "accepted"), [(confirmed_by_code, 200), (reset_by_code, 401)])
def test_a_code_typed_from_the_mailbox_ends_the_matter(
    asked: Callable[[User], Callable[[str], int]], accepted: int
) -> None:
    system = mailed_system()
    reader = member(system, LEFT)
    schedule = save_forecast_schedule(system, [PLANNER], include=True)
    for day in range(2):
        came_back(system.admin, sent_on_day(schedule, day), LEFT)
    assert state_of(LEFT) == UnreachableState.PAUSED
    with override_settings(MAILERS=LOCAL_MAIL):
        confirm = asked(reader)
        code = mailed_code()
        assert confirm("AAAA-AAAA") == 400
        assert state_of(LEFT) == UnreachableState.PAUSED
        assert confirm(code) == accepted
    assert UnreachableAddress.objects.get().closed_as == UnreachableEnding.CODE


def test_two_workspaces_decide_on_one_address_apart() -> None:
    system = mailed_system()
    neighbour = second_workspace(system)
    schedule = save_forecast_schedule(system, [LEFT, PLANNER])
    other = save_forecast_schedule(neighbour, [LEFT, PLANNER])
    first, second = sent_on_day(schedule, 0), sent_on_day(other, 0)
    now = second.scheduled_for + timedelta(hours=1)
    assert {row.tenant_id for row in sent_to(LEFT, now)} == {system.tenant.pk, neighbour.tenant.pk}
    came_back(system.admin, first, LEFT)
    assert cards(neighbour) == []
    came_back(system.admin, second, LEFT)
    (mine,), (theirs,) = cards(system), cards(neighbour)
    assert decide_over_http(system, theirs["id"], "works").status_code == 404
    assert decide_over_http(system, mine["id"], "works").status_code == 204
    assert len(cards(neighbour)) == 1
    code_typed(LEFT, timezone.now())
    assert cards(neighbour) == []


def test_viewers_learn_nothing() -> None:
    system = mailed_system()
    viewer = member(system, PLANNER)
    member(system, LEFT)
    schedule = save_forecast_schedule(system, [], include=True)
    delivery = sent_on_day(schedule, 0)
    came_back(system.admin, delivery, LEFT)
    client = signed_in(viewer)
    workspace_path = f"/api/tenants/{system.tenant.pk}/"
    assert client.get(f"{workspace_path}unreachable-addresses/").status_code == 403
    assert decide_over_http(system, entry_of(LEFT).pk, "works", viewer).status_code == 403
    path = f"{workspace_path}regions/{system.region.pk}/reminders/"
    (seen,) = client.get(path).json()["deliveries"]
    assert seen["returned"] is None
    assert LEFT not in client.get(path).content.decode()
    (shown,) = signed_in(system.member).get(path).json()["deliveries"]
    assert shown["returned"] == [{"address": LEFT, "kind": "gone"}]


def test_a_return_needs_a_recorded_email_of_the_last_days() -> None:
    system = mailed_system()
    schedule = save_forecast_schedule(system, [LEFT, PLANNER])
    unsent = queue_forecast_slot(schedule, 0)
    now = unsent.scheduled_for + timedelta(hours=1)
    assert sent_to(LEFT, now) == []
    with pytest.raises(DomainError, match="was not on that email"):
        came_back(system.admin, unsent, LEFT)
    leave(unsent)
    with pytest.raises(DomainError, match="was not on that email"):
        came_back(system.admin, unsent, "stranger@firm.example")
    with pytest.raises(DomainError, match="was not on that email"):
        came_back(system.admin, unsent, LEFT, after=timedelta(days=7, minutes=1))
    for day in (date(2026, 11, 9), date(2026, 11, 11)):
        with pytest.raises(DomainError) as refusal:
            record_return(
                Platform(system.admin),
                unsent.pk,
                LEFT,
                kind=ReturnKind.GONE,
                returned_on=day,
                now=now,
            )
        assert refusal.value.field == "returned_on"
    trash_region(Member(system.member), system.tenant.pk, system.region.pk)
    assert sent_to(LEFT, now) == []


def test_only_an_operator_outside_a_support_visit_records() -> None:
    system = mailed_system()
    schedule = save_forecast_schedule(system, [LEFT, PLANNER])
    delivery = sent_on_day(schedule, 0)
    with pytest.raises(ForbiddenError):
        came_back(system.member, delivery, LEFT)
    now = timezone.now()
    SupportVisit.objects.create(
        user=system.admin,
        tenant_id=system.tenant.pk,
        workspace=system.tenant.name,
        reason="Checking a screen",
        session_digest="a" * 64,
        started_at=now,
        ends_at=now + timedelta(minutes=30),
    )
    with pytest.raises(DomainError, match="End the active support visit"):
        came_back(system.admin, delivery, LEFT)
    assert not MailReturn.objects.exists()


def test_a_mistake_takes_the_record_back_and_the_address_starts_afresh() -> None:
    system = mailed_system()
    schedule = save_forecast_schedule(system, [LEFT, PLANNER])
    first, second = sent_on_day(schedule, 0), sent_on_day(schedule, 1)
    came_back(system.admin, first, LEFT)
    now = came_back(system.admin, second, LEFT)
    entry = entry_of(LEFT)
    with pytest.raises(DomainError) as refusal:
        close_as_mistake(Platform(system.admin), entry.pk, "  ", now)
    assert refusal.value.field == "reason"
    close_as_mistake(Platform(system.admin), entry.pk, "Wrong address", now)
    with pytest.raises(DomainError, match="decided on meanwhile"):
        close_as_mistake(Platform(system.admin), entry.pk, "Wrong address", now)
    assert not MailReturn.objects.exists()
    came_back(system.admin, second, LEFT, after=timedelta(hours=2))
    assert state_of(LEFT) == UnreachableState.TOLD


def test_paused_addresses_still_count_towards_the_limit() -> None:
    system = mailed_system()
    schedule = save_forecast_schedule(system, [LEFT, PLANNER])
    for day in range(2):
        came_back(system.admin, sent_on_day(schedule, day), LEFT)
    set_recipient_limit(system.admin, 1, expected=recipient_limit())
    assert queue_forecast_slot(schedule, 2).status == NotificationDeliveryStatus.SKIPPED


def test_a_frozen_email_drops_the_address_paused_after_it() -> None:
    """As the emails the release before had already written."""
    system = mailed_system()
    schedule = save_forecast_schedule(system, [LEFT, PLANNER])
    first, second = sent_on_day(schedule, 0), sent_on_day(schedule, 1)
    frozen = queue_forecast_slot(schedule, 2)
    untouched = save_forecast_schedule(another_plant(system), [ADVISER])
    came_back(system.admin, first, LEFT)
    came_back(system.admin, second, LEFT)
    assert set(frozen.recipient_rows.values_list("key", flat=True)) == {LEFT, PLANNER}
    assert leave(frozen) == {PLANNER}
    assert leave(queue_forecast_slot(untouched, 2)) == {ADVISER}


def test_a_return_waits_for_the_removal_that_overtakes_it() -> None:
    system = mailed_system()
    leaver = member(system, LEFT)
    schedule = save_forecast_schedule(system, [PLANNER], include=True)
    delivery = sent_on_day(schedule, 0)
    behind_open_transaction(
        lambda: remove_workspace_member(Member(system.member), system.tenant.pk, leaver.pk),
        lambda: came_back(system.admin, delivery, LEFT),
    )
    assert MailReturn.objects.get().entry is None
    assert not UnreachableAddress.objects.exists()


def test_a_return_of_an_earlier_email_does_not_undo_still_works() -> None:
    system = mailed_system()
    member(system, LEFT)
    schedule = save_forecast_schedule(system, [PLANNER], include=True)
    first, second = sent_on_day(schedule, 0), sent_on_day(schedule, 1)
    came_back(system.admin, first, LEFT)
    entry = entry_of(LEFT)
    now = second.scheduled_for + timedelta(minutes=30)
    behind_open_transaction(
        lambda: decide(Member(system.member), system.tenant.pk, entry.pk, Decision.WORKS, now),
        lambda: came_back(system.admin, second, LEFT),
    )
    assert cards(system) == []
    assert MailReturn.objects.filter(delivery=second, entry=None).exists()


def test_a_return_of_an_earlier_email_does_not_add_to_the_card_opened_since() -> None:
    system = mailed_system()
    schedule = save_forecast_schedule(system, [LEFT, PLANNER])
    late, returned, fresh = (sent_on_day(schedule, day) for day in range(3))
    now = came_back(system.admin, returned, LEFT)
    decide(Member(system.member), system.tenant.pk, entry_of(LEFT).pk, Decision.WORKS, now)
    came_back(system.admin, fresh, LEFT, ReturnKind.REFUSED)
    came_back(system.admin, late, LEFT, after=timedelta(days=3))
    assert MailReturn.objects.get(delivery=late).entry is None
    assert state_of(LEFT) == UnreachableState.REFUSED
    came_back(system.admin, fresh, LEFT)
    assert state_of(LEFT) == UnreachableState.PAUSED


def test_a_mistake_is_no_decision_about_earlier_emails() -> None:
    system = mailed_system()
    schedule = save_forecast_schedule(system, [LEFT, PLANNER])
    first, second = sent_on_day(schedule, 0), sent_on_day(schedule, 1)
    now = came_back(system.admin, second, LEFT)
    close_as_mistake(Platform(system.admin), entry_of(LEFT).pk, "Another company", now)
    came_back(system.admin, first, LEFT, after=timedelta(days=2))
    assert state_of(LEFT) == UnreachableState.TOLD


def test_an_attempt_that_never_left_does_not_speak_for_the_domain() -> None:
    system = mailed_system()
    schedule = save_forecast_schedule(system, [LEFT, PLANNER, ADVISER])
    other = save_forecast_schedule(another_plant(system), ["third@firm.example"])
    first = sent_on_day(schedule, 0)
    unsent = queue_forecast_slot(other, 0)

    def refused(_: object) -> None:
        raise NotSentError()

    with replying(refused):
        assert not process_notification(unsent.pk, unsent.available_at)
    unsent.refresh_from_db()
    assert unsent.transmit_started_at is not None
    for address in (LEFT, PLANNER):
        came_back(system.admin, first, address)
    assert {state_of(LEFT), state_of(PLANNER)} == {UnreachableState.DOMAIN}


def test_an_email_waits_for_the_return_that_pauses_its_reader() -> None:
    system = mailed_system()
    schedule = save_forecast_schedule(system, [LEFT, PLANNER])
    first, second = sent_on_day(schedule, 0), sent_on_day(schedule, 1)
    came_back(system.admin, first, LEFT)
    third = queue_forecast_slot(schedule, 2)
    went_to: list[set[str]] = []
    behind_open_transaction(
        lambda: came_back(system.admin, second, LEFT),
        lambda: went_to.append(leave(third)),
    )
    assert went_to == [{PLANNER}]


def test_a_deleted_workspace_takes_its_entries_along() -> None:
    system = mailed_system()
    schedule = save_forecast_schedule(system, [LEFT, PLANNER])
    came_back(system.admin, sent_on_day(schedule, 0), LEFT)
    assert delete_workspace(Platform(system.admin), system.tenant.pk)
    for _cycle in range(2):
        purge_bin(timezone.now() + timedelta(days=60))
    assert not Tenant.objects.filter(pk=system.tenant.pk).exists()
    assert not UnreachableAddress.objects.exists()
    assert not MailReturn.objects.exists()


def test_a_deleted_plant_ends_what_only_it_listed() -> None:
    system = mailed_system()
    member(system, LEFT)
    gone_plant = another_plant(system)
    schedule = save_forecast_schedule(gone_plant, [ADVISER, LEFT, PLANNER])
    save_forecast_schedule(system, [PLANNER])
    delivery = sent_on_day(schedule, 0)
    for address in (ADVISER, LEFT, PLANNER):
        came_back(system.admin, delivery, address)
    trash_region(Member(system.member), system.tenant.pk, gone_plant.region.pk)
    # The plant may come back with its list.
    assert close_unlisted_addresses(timezone.now(), 10) == 0
    assert ADVISER not in [card["address"] for card in cards(system)]
    purge_bin(timezone.now() + timedelta(days=60))
    assert not MailReturn.objects.exists()
    assert close_unlisted_addresses(timezone.now(), 10) == 1
    assert set(UnreachableAddress.objects.filter(closed_at=None).values_list("key", flat=True)) == {
        LEFT,
        PLANNER,
    }


def test_returns_and_ended_matters_are_kept_for_their_time() -> None:
    system = mailed_system()
    schedule = save_forecast_schedule(system, [LEFT, ADVISER, PLANNER])
    delivery = sent_on_day(schedule, 0)
    came_back(system.admin, delivery, LEFT)
    now = came_back(system.admin, delivery, ADVISER)
    decide(Member(system.member), system.tenant.pk, entry_of(LEFT).pk, Decision.WORKS, now)
    sent = delivery.scheduled_for
    assert trim_rendered_mail(sent, 10) == purge_closed_unreachable(now, 10) == 0
    assert MailReturn.objects.count() == 2
    assert trim_rendered_mail(sent + timedelta(seconds=1), 10) == 1
    assert purge_closed_unreachable(now + timedelta(seconds=1), 10) == 1
    assert not MailReturn.objects.exists()
    assert state_of(ADVISER) == UnreachableState.TOLD


def sweep(system: System, day: int) -> None:
    now = SLOT + timedelta(days=day)
    for entry in RETENTION:
        if entry.sweep in (trim_rendered_mail, close_unlisted_addresses, purge_closed_unreachable):
            entry.run(now)


def test_an_address_on_no_list_and_of_no_member_leaves_with_its_emails() -> None:
    system = mailed_system()
    changed = member(system, LEFT)
    member(system, "stays@works.example")
    schedule = save_forecast_schedule(
        system, [LEFT, PLANNER, ADVISER, "stays@works.example", "fourth@fourth.example"]
    )
    delivery = sent_on_day(schedule, 0)
    for address in (LEFT, PLANNER, ADVISER, "stays@works.example"):
        now = came_back(system.admin, delivery, address)
    close_as_mistake(Platform(system.admin), entry_of(PLANNER).pk, "Another company", now)
    pending_address_change(changed, "new@works.example")()
    save_forecast_schedule(system, ["new@works.example", "fourth@fourth.example"])

    def remembered() -> set[str]:
        return set(UnreachableAddress.objects.values_list("key", flat=True))

    sweep(system, 89)
    # Nothing came back from the planner after all, so there is nothing to keep.
    assert remembered() == {LEFT, ADVISER, "stays@works.example"}
    # Changing the address does not end the question whether the person is still there.
    assert LEFT in [card["address"] for card in cards(system)]
    sweep(system, 91)
    assert remembered() == {"stays@works.example"}
    assert [card["address"] for card in cards(system)] == ["stays@works.example"]


def test_an_erased_account_leaves_no_address_behind() -> None:
    system = mailed_system()
    leaver = member(system, LEFT)
    neighbour = second_workspace(system)
    schedule = save_forecast_schedule(system, [PLANNER], include=True)
    other = save_forecast_schedule(neighbour, [LEFT, PLANNER])
    first, second = sent_on_day(schedule, 0), sent_on_day(other, 0)
    came_back(system.admin, first, LEFT)
    came_back(system.admin, second, LEFT)
    came_back(system.admin, first, PLANNER)
    came_back(system.admin, sent_on_day(schedule, 1), LEFT, ReturnKind.FULL)
    erase_account(leaver.pk, execute=True)
    assert list(UnreachableAddress.objects.values_list("key", flat=True)) == [PLANNER]
    assert list(MailReturn.objects.values_list("key", flat=True)) == [PLANNER]
