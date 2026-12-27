import json
import time
from collections.abc import Callable
from datetime import timedelta
from io import StringIO
from typing import Any
from urllib.parse import parse_qs, urlsplit

import pytest
from allauth.account.models import EmailAddress
from django.contrib.auth.models import User
from django.core.checks import Tags, run_checks
from django.core.mail import EmailMultiAlternatives
from django.core.management import call_command
from django.db import connection
from django.http import HttpResponse
from django.test import Client, override_settings
from django.urls import reverse
from django.utils import timezone

from pyracast.accounts.invitations import accept_workspace_invitation, invitation_digest
from pyracast.accounts.models import Membership, WorkspaceInvitation
from pyracast.notifications.jobs import process_notification
from pyracast.notifications.models import (
    DeliveryRecipient,
    NotificationDelivery,
    NotificationSettings,
    ReminderSchedule,
)
from pyracast.notifications.recipients import Headers
from pyracast.notifications.scheduler import enqueue_due
from pyracast.regions.models import AuditAction, AuditEvent
from tests.support.account_sessions import totp_clock, with_totp
from tests.support.api import verified_admin
from tests.support.auth_lifecycle import AUTH, PASSWORD, mailed_code, submit, totp_code
from tests.support.concurrency import (
    behind_open_transaction,
    row_locked_elsewhere,
    short_lock_timeout,
)
from tests.support.domain import NOW, System, make_system
from tests.support.notification_groups import member, second_workspace
from tests.support.notification_transmission import replying
from tests.support.notifications import (
    LOCAL_MAIL,
    SLOT,
    confirmed_put,
    mailboxes,
    member_bound,
    parsed,
    pending_address_change,
    ties,
)
from tests.support.support_visits import changes, editing_on, operator_in_visit, support_headers

pytestmark = pytest.mark.django_db(transaction=True, databases=["default", "auth_cache"])

OLD = "shared@example.com"
NEW = "personal@example.com"
OUTSIDE = "outside@example.org"
FIRST = "first@example.org"
ADMIN = "admin@example.com"


@pytest.fixture(autouse=True)
def saved_at_now(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(timezone, "now", lambda: NOW)


def client_for(user: User) -> Client:
    client = Client()
    client.force_login(user)
    return client


def membership(system: System, user: User) -> int:
    return Membership.objects.get(tenant=system.tenant, user=user).pk


def url(system: System) -> str:
    return f"/api/tenants/{system.tenant.pk}/regions/{system.region.pk}/reminders/"


def schedule(system: System) -> ReminderSchedule:
    return ReminderSchedule.objects.get(region=system.region)


def draft(system: System, addresses: list[str], **settings: Any) -> dict[str, Any]:
    return {
        "enabled": True,
        "include_workspace_members": False,
        "hide_recipients": True,
        "language": "en",
        "recipients": addresses,
        "expected_revision": ReminderSchedule.objects.filter(region=system.region)
        .values_list("revision", flat=True)
        .first()
        or 0,
    } | settings


def save(system: System, addresses: list[str], **settings: Any) -> dict[str, Any]:
    response = confirmed_put(
        client_for(system.member), url(system), draft(system, addresses, **settings)
    )
    assert response.status_code == 200, response.content
    answer: dict[str, Any] = response.json()
    return answer


def preview(system: System, addresses: list[str], **settings: Any) -> dict[str, Any]:
    client = client_for(system.member)
    answer = client.post(
        url(system) + "preview/",
        member_bound(client, url(system), draft(system, addresses, **settings)),
        content_type="application/json",
    )
    assert answer.status_code == 200, answer.content
    result: dict[str, Any] = answer.json()
    return result


def rows(plan: ReminderSchedule) -> list[tuple[int, str, str, list[int]]]:
    return list(
        plan.recipient_rows.order_by("pk").values_list("pk", "address", "role", "role_members")
    )


def audits(system: System) -> list[tuple[int, int, dict[str, int]]]:
    return list(
        AuditEvent.objects.filter(
            region=system.region, action=AuditAction.REMINDER_SCHEDULE_UPDATED
        )
        .order_by("pk")
        .values_list("actor_id", "revision", "details")
    )


def logged_change(system: System, actor: User, revision: int, visible: int = 0) -> None:
    assert audits(system)[-1] == (
        actor.pk,
        system.region.revision,
        {
            "schedule_revision": revision,
            "send_time": "09:00",
            "updates": "plan",
            "visible_recipients": visible,
            "visible_outside": 0,
        },
    )


def candidate_rows(delivery: NotificationDelivery) -> list[tuple[int, str, str, bool]]:
    return list(
        DeliveryRecipient.objects.filter(delivery=delivery)
        .order_by("pk")
        .values_list("pk", "address", "role", "revoked")
    )


def queued(system: System, day: int) -> NotificationDelivery:
    slot = SLOT + timedelta(days=day)
    enqueue_due(slot)
    return NotificationDelivery.objects.get(schedule__region=system.region, scheduled_for=slot)


def assert_send(delivery: NotificationDelivery, expected: Headers) -> None:
    with replying(lambda message: None) as sent:
        assert process_notification(delivery.pk, delivery.scheduled_for)
    (message,) = sent
    assert (list(message.to), list(message.cc), list(message.bcc)) == expected
    to, cc, bcc = expected
    assert list(message.recipients()) == [*to, *cc, *bcc]
    wire = parsed(message.message().as_bytes())
    assert (mailboxes(wire, "To"), mailboxes(wire, "Cc"), mailboxes(wire, "Bcc")) == (to, cc, [])


def member_url(system: System, user: User) -> str:
    return f"/api/tenants/{system.tenant.pk}/members/{user.pk}/"


def depart(system: System, user: User, entry: str) -> None:
    if entry == "command":
        report = StringIO()
        plan = schedule(system)
        before = rows(plan), plan.revision
        call_command("erase_account", "--account", str(user.pk), stdout=report)
        assert "--execute" in report.getvalue()
        plan.refresh_from_db()
        assert (rows(plan), plan.revision) == before
        assert User.objects.filter(pk=user.pk).exists()
        call_command("erase_account", "--account", str(user.pk), "--execute", stdout=StringIO())
    elif entry == "console":
        console, _ = verified_admin()
        target = reverse("admin:workspace_member_removal", args=(system.tenant.pk, user.pk))
        assert console.get(target).status_code == 200
        assert console.post(target).status_code == 302
    else:
        assert client_for(system.member).delete(member_url(system, user)).status_code == 204
    assert not Membership.objects.filter(tenant=system.tenant, user=user).exists()


@pytest.mark.parametrize(
    ("include", "binding", "entry"),
    [(False, "preview", "api"), (False, "none", "command"), (True, "save", "console")],
)
def test_a_verified_change_keeps_the_order_of_saved_destinations_in_each_of_the_members_workspaces(
    include: bool, binding: str, entry: str
) -> None:
    first = make_system(approved=True)
    second = second_workspace(first)
    foreign = second_workspace(first, "Foreign")
    viewer = member(first, "original@example.com")
    Membership.objects.create(tenant=second.tenant, user=viewer)
    own = [first, second]
    for system in own:
        save(
            system,
            [FIRST, OLD, OUTSIDE],
            include_workspace_members=include,
            address_roles=[{"address": OLD, "role": "bcc", "memberships": []}],
        )
    save(foreign, [OLD, OUTSIDE])
    pending_address_change(viewer, OLD)()
    viewer.refresh_from_db()

    if binding == "save":
        save(
            first,
            [FIRST, OLD, OUTSIDE],
            include_workspace_members=include,
        )
    elif binding == "preview":
        preview(first, [FIRST, OLD, OUTSIDE])
    plans = [schedule(system) for system in own]
    assert [ties(plan) for plan in plans] == [
        {OLD: [membership(first, viewer)]} if binding == "save" else {},
        {},
    ]

    old_rows = [rows(plan) for plan in plans]
    old_revisions = [plan.revision for plan in plans]
    old_ties = [ties(plan) for plan in plans]
    audit_counts = [len(audits(system)) for system in own]
    foreign_plan = schedule(foreign)
    foreign_state = rows(foreign_plan), foreign_plan.revision, audits(foreign)
    foreign_history = queued(foreign, 0)
    assert_send(foreign_history, ([], [], [OLD, OUTSIDE]))
    ended_state = candidate_rows(foreign_history)
    queued_foreign = queued(foreign, 1)
    foreign_candidates = candidate_rows(queued_foreign)
    queued_own = [queued(system, 1) for system in own]

    pending_address_change(viewer, NEW)()
    viewer.refresh_from_db()

    assert viewer.email == NEW
    for index, (system, plan) in enumerate(zip(own, plans, strict=True)):
        starting = old_rows[index]
        old_pk, _, old_role, old_binding = starting[1]
        old_settings = plan.configured_by_id, plan.effective_from
        plan.refresh_from_db()
        assert rows(plan) == [starting[0], (old_pk, NEW, old_role, old_binding), starting[2]]
        expected_ties = {NEW: old_ties[index][OLD]} if old_ties[index] else {}
        assert ties(plan) == expected_ties
        assert plan.revision == old_revisions[index] + 1
        assert (plan.configured_by_id, plan.effective_from) == old_settings
        assert len(audits(system)) == audit_counts[index] + 1
        logged_change(system, viewer, plan.revision)
    foreign_plan.refresh_from_db()
    assert (rows(foreign_plan), foreign_plan.revision, audits(foreign)) == foreign_state
    assert candidate_rows(queued_foreign) == foreign_candidates
    assert candidate_rows(foreign_history) == ended_state

    for system, frozen in zip(own, queued_own, strict=True):
        assert_send(frozen, ([], [], [FIRST, OUTSIDE]))
        assert_send(queued(system, 2), ([], [], [FIRST, NEW, OUTSIDE]))
    assert_send(queued_foreign, ([], [], [OLD, OUTSIDE]))
    assert_send(queued(foreign, 2), ([], [], [OLD, OUTSIDE]))

    depart(first, viewer, entry)

    assert rows(schedule(first)) == [old_rows[0][0], old_rows[0][2]]
    assert_send(queued(first, 3), ([], [], [FIRST, OUTSIDE]))
    assert rows(schedule(foreign)) == foreign_state[0]
    assert candidate_rows(foreign_history) == ended_state
    assert_send(queued(foreign, 3), ([], [], [OLD, OUTSIDE]))


def test_a_renamed_destination_keeps_its_other_tie_until_the_verified_holder_departs() -> None:
    system = make_system(approved=True)
    viewer = User.objects.create(username="viewer", email=OLD)
    EmailAddress.objects.create(user=viewer, email=OLD, primary=True, verified=True)
    client, code = start_change(viewer)
    survivor = member(system, OLD.upper())
    choice = {
        "address": survivor.email,
        "role": "cc",
        "memberships": [membership(system, survivor)],
    }
    save(
        system,
        [OLD, OUTSIDE],
        include_workspace_members=True,
        hide_recipients=False,
        member_roles=[choice],
    )
    Membership.objects.create(tenant=system.tenant, user=viewer)
    plan = schedule(system)
    row_pk = rows(plan)[0][0]
    assert ties(plan) == {OLD: [membership(system, survivor)]}

    assert confirm(client, code).status_code == 200

    assert rows(plan)[0][:2] == (row_pk, NEW)
    assert ties(plan) == {NEW: [membership(system, survivor)]}
    depart(system, viewer, "api")
    assert not plan.recipient_rows.filter(pk=row_pk).exists()
    assert list(plan.member_roles.values_list("membership_id", "role")) == [
        (membership(system, survivor), "cc")
    ]
    assert_send(queued(system, 0), ([], [survivor.email], [OUTSIDE]))


def start_change(user: User, new: str = NEW) -> tuple[Client, str]:
    user.set_password(PASSWORD)
    user.save(update_fields=["password"])
    client = Client(enforce_csrf_checks=True)
    assert (
        submit(client, "auth/login", {"email": user.email, "password": PASSWORD}).status_code == 200
    )
    assert submit(client, "auth/reauthenticate", {"password": PASSWORD}).status_code == 200
    with override_settings(MAILERS=LOCAL_MAIL):
        assert submit(client, "account/email", {"email": new}).status_code == 200
        return client, mailed_code()


def confirm(client: Client, code: str) -> HttpResponse:
    response: HttpResponse = submit(client, "auth/email/verify", {"key": code})
    return response


def test_only_the_previous_verified_primary_follows_a_confirmation() -> None:
    system = make_system(approved=True)
    foreign = second_workspace(system)
    viewer = User.objects.create(username="viewer", email=OLD)
    Membership.objects.create(tenant=system.tenant, user=viewer)
    secondary = EmailAddress.objects.create(
        user=viewer, email="secondary@example.com", verified=True
    )
    primary = EmailAddress.objects.create(user=viewer, email=OLD, primary=True, verified=True)
    pending = EmailAddress.objects.create(user=viewer, email="unverified@example.com")
    assert secondary.pk < primary.pk < pending.pk
    recipients = [secondary.email, OLD, pending.email, OUTSIDE]
    for plant in [system, foreign]:
        save(plant, recipients)
    plan = schedule(system)
    starting = rows(plan)
    before = audits(system)
    own_frozen = queued(system, 0)
    frozen = candidate_rows(own_frozen)
    foreign_state = rows(schedule(foreign)), schedule(foreign).revision, audits(foreign)
    foreign_frozen = queued(foreign, 0)
    other_candidates = candidate_rows(foreign_frozen)
    client, code = start_change(viewer)
    token = client.get("/api/session/").json()["csrf_token"]
    assert (
        client.patch(
            AUTH + "account/email",
            {"email": "unsupported@example.com"},
            content_type="application/json",
            HTTP_X_CSRFTOKEN=token,
        ).status_code
        == 405
    )

    assert confirm(client, code).status_code == 200

    assert list(
        EmailAddress.objects.filter(user=viewer).values_list("email", "verified", "primary")
    ) == [(NEW, True, True)]
    old_pk, _, old_role, old_binding = starting[1]
    assert rows(plan) == [starting[0], (old_pk, NEW, old_role, old_binding), *starting[2:]]
    assert candidate_rows(own_frozen) == [row for row in frozen if row[1] != OLD]
    assert confirm(client, code).status_code == 409
    assert audits(system)[:-1] == before
    logged_change(system, viewer, plan.revision + 1)
    assert (rows(schedule(foreign)), schedule(foreign).revision, audits(foreign)) == foreign_state
    assert candidate_rows(foreign_frozen) == other_candidates


def test_the_email_change_requires_single_address_mode() -> None:
    assert "accounts.E008" not in {check.id for check in run_checks(tags=[Tags.compatibility])}
    with override_settings(
        ACCOUNT_CHANGE_EMAIL=False, ACCOUNT_EMAIL_VERIFICATION_BY_CODE_ENABLED=False
    ):
        errors = {check.id: check for check in run_checks(tags=[Tags.compatibility])}
    assert {"accounts.E007", "accounts.E008"} <= errors.keys()
    single_address_error = errors["accounts.E008"]
    assert "ACCOUNT_CHANGE_EMAIL" in f"{single_address_error.msg} {single_address_error.hint}"


def test_an_error_after_the_first_plant_event_reverts_identity_and_recipient_changes() -> None:
    system = make_system(approved=True)
    second = second_workspace(system)
    viewer = member(system, OLD)
    Membership.objects.create(tenant=second.tenant, user=viewer)
    for plant in [system, second]:
        save(plant, [OLD, OUTSIDE])
    client, code = start_change(viewer)
    first_delivery, second_delivery = queued(system, 0), queued(second, 0)

    def state(plant: System, delivery: NotificationDelivery) -> tuple[object, ...]:
        plan = schedule(plant)
        return rows(plan), ties(plan), plan.revision, audits(plant), candidate_rows(delivery)

    before = state(system, first_delivery), state(second, second_delivery)
    addresses = list(
        EmailAddress.objects.filter(user=viewer).values_list("pk", "email", "verified")
    )

    def fail_after_event(execute: Callable[..., Any], sql: str, *args: Any) -> Any:
        result = execute(sql, *args)
        if sql.startswith('INSERT INTO "regions_auditevent"'):
            assert first_delivery.schedule.recipient_rows.filter(address=NEW).exists()
            raise RuntimeError("plant event interrupted")
        return result

    with (
        connection.execute_wrapper(fail_after_event),
        pytest.raises(RuntimeError, match="plant event interrupted"),
    ):
        confirm(client, code)

    viewer.refresh_from_db()
    assert viewer.email == OLD
    assert (
        list(EmailAddress.objects.filter(user=viewer).values_list("pk", "email", "verified"))
        == addresses
    )
    assert (state(system, first_delivery), state(second, second_delivery)) == before


@pytest.mark.parametrize("hidden", [True, False], ids=["hidden", "visible"])
def test_confirmation_refuses_a_draft_that_was_opened_on_the_previous_list(hidden: bool) -> None:
    system = make_system(approved=True)
    viewer = member(system, OLD)
    before = save(system, [OLD, OUTSIDE], hide_recipients=hidden)
    client = client_for(system.member)
    stale = draft(system, [OLD, OUTSIDE], hide_recipients=hidden)
    stale |= {"expected_member_set": before["member_set"]}
    reviewed = preview(system, [OLD, OUTSIDE], hide_recipients=hidden)
    if not hidden:
        stale["disclosure"] = reviewed["disclosure"]

    pending_address_change(viewer, NEW)()

    for response in [
        client.post(url(system) + "preview/", stale, content_type="application/json"),
        client.put(url(system), stale, content_type="application/json"),
    ]:
        assert (response.status_code, response.json().get("code")) == (
            409,
            "reminder_schedule_changed",
        )
    current = client.get(url(system)).json()
    assert current["revision"] == before["revision"] + 1
    assert current["member_set"] == before["member_set"]
    assert current["addresses"]["recipients"] == [NEW, OUTSIDE]
    assert len(audits(system)) == 2


def test_a_support_save_records_the_operator_and_refuses_a_draft_from_before_confirmation() -> None:
    system = make_system(approved=True)
    viewer = member(system, OLD)
    before = save(system, [OLD])
    client, visit = operator_in_visit(system.tenant)
    headers = support_headers(client, visit)
    endpoint = url(system)
    body = draft(system, [OLD, OUTSIDE], expected_member_set=before["member_set"])

    def put() -> Any:
        return client.put(endpoint, body, content_type="application/json", headers=headers)

    assert client.get(endpoint, headers=headers).json()["addresses"] == before["addresses"]
    refused = put()
    assert (refused.status_code, refused.json()["code"]) == (403, "support_read_only")
    editing_on(client, visit)
    pending_address_change(viewer, NEW)()
    logged_change(system, viewer, before["revision"] + 1)
    stale = put()
    assert (stale.status_code, stale.json()["code"]) == (409, "reminder_schedule_changed")
    assert not changes().objects.filter(visit=visit).exists()
    assert len(audits(system)) == 2

    current = client.get(endpoint, headers=headers).json()
    assert current["addresses"]["recipients"] == [NEW]
    body.update(
        recipients=[NEW, OUTSIDE],
        expected_revision=current["revision"],
        expected_member_set=current["member_set"],
        hide_recipients=False,
        address_roles=[
            {"address": NEW, "role": "to", "memberships": [membership(system, viewer)]},
            {"address": OUTSIDE, "role": "cc", "memberships": []},
        ],
    )
    reviewed = client.post(
        endpoint + "preview/", body, content_type="application/json", headers=headers
    )
    assert reviewed.status_code == 200, reviewed.content
    body["disclosure"] = reviewed.json()["disclosure"]
    saved = put()
    assert saved.status_code == 200, saved.content
    assert list(
        changes().objects.filter(visit=visit).values_list("method", "resource", "site_id")
    ) == [
        ("PUT", "regions/reminders", system.region.pk),
    ]
    assert audits(system)[-1] == (
        visit.user_id,
        system.region.revision,
        {
            "schedule_revision": before["revision"] + 2,
            "send_time": "09:00",
            "updates": "plan",
            "visible_recipients": 2,
            "visible_outside": 1,
        },
    )
    assert len(audits(system)) == 3


@pytest.mark.parametrize("save_first", [True, False], ids=["save-first", "confirmation-first"])
def test_a_first_save_and_the_administrators_confirmation_follow_commit_order(
    save_first: bool,
) -> None:
    system = make_system(approved=True)
    administrator = system.member
    administrator.email = OLD
    administrator.save(update_fields=["email"])
    EmailAddress.objects.create(user=administrator, email=OLD, primary=True, verified=True)
    confirm_change = pending_address_change(administrator, NEW)
    client = client_for(administrator)
    endpoint = url(system)
    body = member_bound(client, endpoint, draft(system, [OLD, OUTSIDE]))
    reviewed = client.post(endpoint + "preview/", body, content_type="application/json")
    assert reviewed.status_code == 200, reviewed.content
    body["disclosure"] = reviewed.json()["disclosure"]

    def first_save() -> int:
        response = client.put(endpoint, body, content_type="application/json")
        assert response.status_code == 200, response.content
        return int(response.json()["revision"])

    if save_first:
        saved_revision, _ = behind_open_transaction(first_save, confirm_change)
    else:
        _, saved_revision = behind_open_transaction(confirm_change, first_save)

    plan = schedule(system)
    assert saved_revision == 1
    assert [row[1] for row in rows(plan)] == [NEW if save_first else OLD, OUTSIDE]
    assert plan.configured_by_id == administrator.pk
    assert plan.revision == (2 if save_first else 1)
    assert [entry[0] for entry in audits(system)] == [administrator.pk] * plan.revision


def test_confirmation_can_commit_while_the_recipient_limit_row_is_exclusively_locked() -> None:
    system = make_system(approved=True)
    viewer = member(system, OLD)
    save(system, [OLD, OUTSIDE], enabled=False)
    plan = schedule(system)
    confirm_change = pending_address_change(viewer, NEW)

    with row_locked_elsewhere(NotificationSettings, 1), short_lock_timeout():
        confirm_change()
        viewer.refresh_from_db()
        assert viewer.email == NEW

    assert [row[1] for row in rows(plan)] == [NEW, OUTSIDE]
    assert schedule(system).revision == plan.revision + 1


def test_a_viewer_can_confirm_their_new_address_without_acquiring_settings_access() -> None:
    system = make_system(approved=True)
    viewer = member(system, OLD)
    member_id = membership(system, viewer)
    save(system, [OLD, OUTSIDE])
    client, code = start_change(viewer)
    assert confirm(client, code).status_code == 200

    response = client.get(url(system))
    body = response.json()
    assert response.status_code == 200
    assert body["addresses"] is None
    assert "@" not in json.dumps(body)
    token = client.get("/api/session/").json()["csrf_token"]
    assert client.delete(member_url(system, viewer), HTTP_X_CSRFTOKEN=token).status_code == 403
    assert (
        client.post(
            url(system) + "preview/", {}, content_type="application/json", HTTP_X_CSRFTOKEN=token
        ).status_code
        == 403
    )
    assert (
        client.put(
            url(system), {}, content_type="application/json", HTTP_X_CSRFTOKEN=token
        ).status_code
        == 403
    )
    assert membership(system, viewer) == member_id
    for day in [0, 1]:
        assert_send(queued(system, day), ([], [], [NEW, OUTSIDE]))

    depart(system, viewer, "api")
    viewer.refresh_from_db()
    WorkspaceInvitation.objects.create(
        tenant=system.tenant,
        email=viewer.email,
        token_hash=invitation_digest("join-again"),
        created_by=system.member,
        expires_at=NOW + timedelta(days=7),
    )
    rejoined = accept_workspace_invitation(viewer, "join-again")
    assert rejoined.pk != member_id
    assert [row[1] for row in rows(schedule(system))] == [OUTSIDE]


def test_a_platform_accounts_own_confirmation_keeps_workspace_destinations(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system = make_system(approved=True)
    operator = system.admin
    operator.email = OLD
    operator.set_password(PASSWORD)
    operator.save(update_fields=["email", "password"])
    EmailAddress.objects.create(user=operator, email=OLD, primary=True, verified=True)
    now = time.time()
    totp_clock(monkeypatch, now)
    secret = with_totp(operator)
    session = Client(enforce_csrf_checks=True)
    assert submit(session, "auth/login", {"email": OLD, "password": PASSWORD}).status_code == 401
    assert (
        submit(session, "auth/2fa/authenticate", {"code": totp_code(secret, now)}).status_code
        == 200
    )
    later = now + 30
    totp_clock(monkeypatch, later)
    assert (
        submit(session, "auth/2fa/reauthenticate", {"code": totp_code(secret, later)}).status_code
        == 200
    )
    save(system, [OLD, OUTSIDE])
    plan = schedule(system)
    frozen = queued(system, 0)
    before = rows(plan), plan.revision, audits(system), candidate_rows(frozen)

    with override_settings(MAILERS=LOCAL_MAIL):
        assert submit(session, "account/email", {"email": NEW}).status_code == 200
        code = mailed_code()
    assert confirm(session, code).status_code == 200

    operator.refresh_from_db()
    plan.refresh_from_db()
    assert operator.email == NEW
    assert not Membership.objects.filter(user=operator).exists()
    assert (rows(plan), plan.revision, audits(system), candidate_rows(frozen)) == before


def role_for(address: str, role: str | None, *members: int) -> dict[str, Any]:
    return {"address": address, "role": role, "memberships": sorted(members)}


def placements(answer: dict[str, Any], kind: str = "added") -> list[tuple[str, str | None, str]]:
    return [(row["address"], row["role"], row["placement"]) for row in answer["addresses"][kind]]


@pytest.mark.parametrize("tied_old", [False, True], ids=["untied", "tied"])
def test_an_inherited_blind_copy_hides_the_new_mailbox_and_preserves_a_bystanders_to(
    tied_old: bool,
) -> None:
    system = make_system(approved=True)
    foreign = second_workspace(system)
    administrator = system.member
    administrator.email = ADMIN
    administrator.save(update_fields=["email"])
    EmailAddress.objects.create(user=administrator, email=ADMIN, primary=True, verified=True)
    new_spelling = "PERSONAL@example.com"
    EmailAddress.objects.create(user=administrator, email=new_spelling, verified=True)
    viewer = member(system, OLD if tied_old else "original@example.com")
    admin_id = membership(system, administrator)
    viewer_id = membership(system, viewer)
    visible = {"hide_recipients": False, "include_workspace_members": True}
    save(
        system,
        [OLD, new_spelling, OUTSIDE],
        **visible,
        address_roles=[role_for(OLD, "bcc", *([viewer_id] if tied_old else []))],
        member_roles=[role_for(ADMIN, "to", admin_id)],
    )
    save(foreign, [OLD, OUTSIDE])
    if not tied_old:
        pending_address_change(viewer, OLD)()
        viewer.refresh_from_db()
    assert ties(schedule(system)) == {NEW: [admin_id]} | ({OLD: [viewer_id]} if tied_old else {})
    plan = schedule(system)
    start = rows(plan)
    before_revision, configurer = plan.revision, plan.configured_by_id
    history = queued(system, 0)
    assert_send(history, ([ADMIN], [], [OLD, new_spelling, OUTSIDE]))
    old_history = candidate_rows(history)
    frozen = queued(system, 1)
    foreign_frozen = queued(foreign, 1)
    old_foreign = candidate_rows(foreign_frozen)

    pending_address_change(viewer, NEW)()

    plan.refresh_from_db()
    survivor_id, address, _, binding = start[1]
    assert rows(plan) == [(survivor_id, address, "bcc", binding), start[2]]
    assert ties(plan) == {NEW: [admin_id]}
    assert list(plan.member_roles.values_list("membership_id", "role")) == [(admin_id, "to")]
    assert (plan.revision, plan.configured_by_id) == (before_revision + 1, configurer)
    assert len(audits(system)) == 2
    logged_change(system, viewer, plan.revision, visible=1)
    assert candidate_rows(history) == old_history
    assert candidate_rows(foreign_frozen) == old_foreign

    fresh_addresses = [new_spelling, OUTSIDE]
    admin = client_for(administrator)
    read = admin.get(url(system)).json()
    expected = [(new_spelling, "bcc", "bcc"), (OUTSIDE, None, "bcc")]
    assert placements(read) == placements(preview(system, fresh_addresses, **visible)) == expected
    assert placements(read, "members") == [(ADMIN, "to", "to"), (NEW, None, "bcc")]
    past = next(record for record in read["deliveries"] if record["id"] == history.pk)
    assert past["recipient_roles"] == [
        {"address": item, "role": role} for _, item, role, _ in old_history
    ]
    member_read = client_for(viewer).get(url(system)).json()
    assert member_read["addresses"] is None
    assert "@" not in json.dumps(member_read)
    expected_wire: Headers = ([ADMIN], [], [new_spelling, OUTSIDE])
    assert_send(frozen, expected_wire)
    assert_send(queued(system, 2), expected_wire)
    assert_send(foreign_frozen, ([], [], [OLD, OUTSIDE]))
    assert_send(queued(foreign, 2), ([], [], [OLD, OUTSIDE]))

    time_change = save(system, fresh_addresses, **visible)
    assert placements(time_change) == expected
    assert placements(time_change, "members") == [(ADMIN, "to", "to"), (NEW, None, "bcc")]
    frozen_before_restore = queued(system, 3)
    restored = save(system, [new_spelling, OUTSIDE, OLD], **visible)
    assert placements(restored) == [*expected, (OLD, None, "bcc")]
    assert_send(frozen_before_restore, expected_wire)
    assert_send(queued(system, 4), ([ADMIN], [], [new_spelling, OUTSIDE, OLD]))

    default = save(
        system, fresh_addresses, **visible, address_roles=[role_for(new_spelling, None, viewer_id)]
    )
    assert placements(default) == [(new_spelling, None, "cc"), (OUTSIDE, None, "bcc")]
    explicit_bcc = save(
        system, fresh_addresses, **visible, address_roles=[role_for(new_spelling, "bcc", viewer_id)]
    )
    assert placements(explicit_bcc, "members") == [(ADMIN, "to", "bcc"), (NEW, None, "bcc")]
    assert_send(queued(system, 5), ([], [], [new_spelling, OUTSIDE, ADMIN]))


@pytest.mark.parametrize("new_first", [False, True], ids=["old-first", "new-first"])
def test_a_collision_keeps_the_existing_destinations_explicit_choice_and_its_own_ties(
    new_first: bool,
) -> None:
    system = make_system(approved=True)
    viewer = member(system, OLD)
    bystander = member(system, "bystander@example.com")
    new_spelling = "PERSONAL@example.com"
    holder = member(system, new_spelling, active=new_first)
    new_role, old_role = ("to", "bcc") if new_first else ("bcc", "to")
    old_id = membership(system, viewer)
    holder_id = membership(system, holder)
    bystander_id = membership(system, bystander)
    addresses = [new_spelling, OLD, OUTSIDE] if new_first else [OLD, new_spelling, OUTSIDE]
    save(
        system,
        addresses,
        hide_recipients=False,
        include_workspace_members=new_first,
        address_roles=[
            role_for(OLD, old_role, old_id),
            role_for(new_spelling, new_role, *([holder_id] if new_first else [])),
        ],
        member_roles=[role_for(bystander.email, "to", bystander_id)],
    )
    plan = schedule(system)
    before = [row for row in rows(plan) if row[1] != OLD]
    assert ties(plan) == {OLD: [old_id], NEW: [holder_id]}

    pending_address_change(viewer, NEW)()

    assert rows(plan) == before
    assert ties(plan) == {NEW: [holder_id]}
    assert list(plan.member_roles.values_list("membership_id", "role")) == [(bystander_id, "to")]
    expected: Headers = (
        ([bystander.email], [new_spelling], [OUTSIDE]) if new_first else ([], [], [OUTSIDE])
    )
    assert_send(queued(system, 0), expected)


def test_an_inherited_blind_copy_follows_a_second_collision_and_a_visibility_change() -> None:
    system = make_system(approved=True)
    viewer = member(system, OLD)
    bystander = member(system, ADMIN)
    final_spelling = "FINAL@example.org"
    EmailAddress.objects.create(user=bystander, email=final_spelling, verified=True)
    viewer_id = membership(system, viewer)
    bystander_id = membership(system, bystander)
    save(
        system,
        [OLD, NEW, final_spelling, OUTSIDE],
        include_workspace_members=True,
        address_roles=[role_for(OLD, "bcc", viewer_id)],
        member_roles=[role_for(ADMIN, "to", bystander_id)],
    )
    plan = schedule(system)
    before = rows(plan)
    pending_address_change(viewer, NEW)()
    assert rows(plan) == [(before[1][0], NEW, "bcc", []), *before[2:]]
    viewer.refresh_from_db()

    pending_address_change(viewer, final_spelling.lower())()

    assert rows(plan) == [(before[2][0], final_spelling, "bcc", []), before[3]]
    assert ties(plan) == {final_spelling.lower(): [bystander_id]}
    visible = save(
        system, [final_spelling, OUTSIDE], hide_recipients=False, include_workspace_members=True
    )
    assert placements(visible) == [(final_spelling, "bcc", "bcc"), (OUTSIDE, None, "bcc")]
    assert_send(queued(system, 0), ([ADMIN], [], [final_spelling, OUTSIDE]))


def sent(delivery: NotificationDelivery) -> EmailMultiAlternatives:
    with replying(lambda _: None) as messages:
        assert process_notification(delivery.pk, delivery.scheduled_for)
    (message,) = messages
    assert isinstance(message, EmailMultiAlternatives)
    return message


def stop_by_link(delivery: NotificationDelivery, address: str) -> None:
    """The reader's own press on the page the mail links to, without an account."""
    link = next(line.split()[-1] for line in sent(delivery).body.splitlines() if "#token=" in line)
    token = parse_qs(urlsplit(link).fragment)["token"][0]
    client = Client()
    csrf = client.get("/api/session/").json()["csrf_token"]
    response = client.post(
        "/api/forecast-email/stop/",
        {"token": token, "address": address},
        content_type="application/json",
        HTTP_X_CSRFTOKEN=csrf,
    )
    assert response.status_code == 204, response.content


def company() -> tuple[System, User]:
    system = make_system(approved=True)
    system.member.email = ADMIN
    system.member.save(update_fields=["email"])
    EmailAddress.objects.create(user=system.member, email=ADMIN, primary=True, verified=True)
    return system, member(system, OLD)


def next_round(system: System, day: int = 1) -> set[str]:
    return set(sent(queued(system, day)).recipients())


@pytest.mark.parametrize("listed_as", ["typed address", "workspace member"])
def test_a_stop_follows_its_person_to_the_new_address(listed_as: str) -> None:
    system, person = company()
    if listed_as == "typed address":
        save(system, [OLD, OUTSIDE])
    else:
        save(system, [OUTSIDE], include_workspace_members=True)
    stop_by_link(queued(system, 0), OLD)

    pending_address_change(person, NEW)()

    assert NEW not in next_round(system)
    assert schedule(system).stopped_recipients == [NEW]


def test_a_person_who_stopped_one_of_two_copies_keeps_the_other() -> None:
    system, person = company()
    save(system, [OLD, NEW])
    stop_by_link(queued(system, 0), OLD)

    pending_address_change(person, NEW)()

    assert next_round(system) == {NEW}
    assert schedule(system).stopped_recipients == []


def test_a_stop_of_the_new_address_by_its_earlier_reader_does_not_silence_its_new_one() -> None:
    system, person = company()
    save(system, [NEW, OUTSIDE])
    stop_by_link(queued(system, 0), NEW)
    save(system, [OLD, OUTSIDE])
    assert schedule(system).stopped_recipients == [NEW]

    pending_address_change(person, NEW)()

    assert next_round(system) == {NEW, OUTSIDE}
    assert schedule(system).stopped_recipients == []


def test_a_stop_stays_for_the_member_who_keeps_the_old_spelling() -> None:
    system, person = company()
    confirm_change = pending_address_change(person, NEW)
    member(system, "SHARED@example.com")
    save(system, [OUTSIDE], include_workspace_members=True)
    stop_by_link(queued(system, 0), OLD)

    confirm_change()

    assert next_round(system) == {ADMIN, OUTSIDE}
    assert sorted(schedule(system).stopped_recipients) == [NEW, OLD]


def test_a_member_who_already_receives_at_the_new_address_is_not_stopped() -> None:
    system, person = company()
    member(system, "PERSONAL@example.com")
    save(system, [OUTSIDE], include_workspace_members=True)
    stop_by_link(queued(system, 0), OLD)

    pending_address_change(person, NEW)()

    assert next_round(system) == {ADMIN, NEW, OUTSIDE}
    assert schedule(system).stopped_recipients == []
