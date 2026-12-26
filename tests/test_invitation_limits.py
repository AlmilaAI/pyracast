import json
import logging
from collections import OrderedDict
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier
from typing import Any

import pytest
from allauth.account.models import EmailAddress
from django.contrib.auth.models import User
from django.db import close_old_connections, connections
from django.test import Client, override_settings
from django.utils import timezone

from pyracast.accounts.audit import logger, refusal_throttle
from pyracast.accounts.models import Membership, Tenant, WorkspaceInvitation, WorkspaceRole
from pyracast.accounts.operations import reassign_workspace_admin
from tests.support.workspaces import invitation_token

pytestmark = pytest.mark.django_db(transaction=True, databases=["default", "auth_cache"])

GUEST = "guest@example.com"


@pytest.fixture(autouse=True)
def local_mail() -> Iterator[None]:
    with override_settings(
        MAILERS={"default": {"BACKEND": "django.core.mail.backends.locmem.EmailBackend"}}
    ):
        yield


@pytest.fixture
def security_log(
    caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> pytest.LogCaptureFixture:
    monkeypatch.setattr(logger, "handlers", [caplog.handler])
    monkeypatch.setattr(logger, "propagate", False)
    caplog.set_level(logging.INFO, logger="pyracast.security")
    return caplog


def security_lines(log: pytest.LogCaptureFixture) -> list[dict[str, Any]]:
    return [
        line
        for record in log.records
        if record.name == "pyracast.security"
        and (line := json.loads(record.message))["event"] != "login_succeeded"
    ]


def workspace(name: str) -> tuple[Tenant, User]:
    tenant = Tenant.objects.create(name=name)
    administrator = User.objects.create_user(username=f"{name}-admin", email=f"{name}@example.com")
    Membership.objects.create(tenant=tenant, user=administrator, role=WorkspaceRole.ADMIN)
    return tenant, administrator


def invite(administrator: User, tenant: Tenant, email: str = GUEST) -> Any:
    client = Client(enforce_csrf_checks=True)
    client.force_login(administrator)
    token = client.get("/api/session/").json()["csrf_token"]
    return client.post(
        f"/api/tenants/{tenant.pk}/invitations/",
        {"email": email},
        content_type="application/json",
        HTTP_X_CSRFTOKEN=token,
    )


def earlier_invitations(
    tenant: Tenant, sender: User, ages: list[timedelta], email: str | None = None
) -> None:
    now = timezone.now()
    rows = WorkspaceInvitation.objects.bulk_create(
        WorkspaceInvitation(
            tenant=tenant,
            created_by=sender,
            email=email or f"earlier-{index}@example.com",
            token_hash=f"{tenant.pk:08x}{index:056x}",
            expires_at=now,
            revoked_at=now,
        )
        for index in range(len(ages))
    )
    for row, age in zip(rows, ages, strict=True):
        WorkspaceInvitation.objects.filter(pk=row.pk).update(created_at=now - age)


def assert_wait(response: Any, low: int, high: int) -> None:
    assert response.status_code == 429
    body = response.json()
    assert body["code"] == "invitation_rate_limited"
    assert low <= body["retry_after"] <= high
    assert response["Retry-After"] == str(body["retry_after"])


def test_workspaces_of_two_firms_invite_one_person_on_one_day_and_both_are_joined() -> None:
    first, first_admin = workspace("first")
    second, second_admin = workspace("second")
    guest = User.objects.create_user(username="guest", email=GUEST)
    EmailAddress.objects.create(user=guest, email=GUEST, primary=True, verified=True)

    for tenant, administrator in ((first, first_admin), (second, second_admin)):
        answer = invite(administrator, tenant)
        assert answer.status_code == 201, answer.json()
        assert accept(guest, invitation_token()).json() == {
            "tenant_id": tenant.pk,
            "role": WorkspaceRole.VIEWER,
        }

    assert set(Membership.objects.filter(user=guest).values_list("tenant_id", "role")) == {
        (first.pk, WorkspaceRole.VIEWER),
        (second.pk, WorkspaceRole.VIEWER),
    }


def test_one_address_gets_six_invitations_a_day_from_all_workspaces_together() -> None:
    for name in ("first", "second"):
        tenant, administrator = workspace(name)
        earlier_invitations(
            tenant,
            administrator,
            [timedelta(hours=20), timedelta(hours=10), timedelta(hours=5)],
            email=GUEST,
        )
    third, third_admin = workspace("third")

    refused = invite(third_admin, third)

    assert_wait(refused, 14_390, 14_400)
    assert refused.json()["message"] == "Too many invitations were sent. Try again later."
    assert not WorkspaceInvitation.objects.filter(tenant=third).exists()
    WorkspaceInvitation.objects.filter(tenant__name="first").update(
        created_at=timezone.now() - timedelta(hours=25)
    )
    assert invite(third_admin, third).status_code == 201


def test_two_workspaces_inviting_one_address_at_once_share_its_last_invitation_of_the_day() -> None:
    for name, count in (("earlier", 3), ("later", 2)):
        tenant, administrator = workspace(name)
        earlier_invitations(tenant, administrator, [timedelta(hours=5)] * count, email=GUEST)
    pairs = [workspace("first"), workspace("second")]
    start = Barrier(2)

    def send(pair: tuple[Tenant, User]) -> int:
        close_old_connections()
        try:
            start.wait(timeout=10)
            return int(invite(pair[1], pair[0]).status_code)
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=2) as pool:
        statuses = sorted(pool.map(send, pairs))

    assert statuses == [201, 429]
    assert WorkspaceInvitation.objects.filter(email=GUEST).count() == 6


def test_a_resend_waits_out_the_minute_of_the_previous_invitation() -> None:
    tenant, administrator = workspace("solar")
    earlier_invitations(tenant, administrator, [timedelta(seconds=20)], email=GUEST)

    assert_wait(invite(administrator, tenant), 39, 40)


def test_the_hourly_workspace_budget_answers_when_its_oldest_invitation_leaves() -> None:
    tenant, administrator = workspace("solar")
    earlier_invitations(
        tenant, administrator, [timedelta(minutes=50)] + [timedelta(minutes=5)] * 19
    )

    assert_wait(invite(administrator, tenant), 599, 600)


def test_the_daily_sender_budget_spans_the_senders_workspaces() -> None:
    first, sender = workspace("first")
    second = Tenant.objects.create(name="second")
    Membership.objects.create(tenant=second, user=sender, role=WorkspaceRole.ADMIN)
    earlier_invitations(first, sender, [timedelta(hours=23)] + [timedelta(hours=2)] * 24)
    earlier_invitations(second, sender, [timedelta(hours=3)] * 25)

    assert_wait(invite(sender, second), 3_599, 3_600)
    other, other_admin = workspace("other")
    assert invite(other_admin, other).status_code == 201


def test_revoked_invitations_count_towards_the_daily_budget_of_a_workspace_and_an_address() -> None:
    tenant, administrator = workspace("solar")
    earlier_invitations(
        tenant,
        administrator,
        [timedelta(hours=20), timedelta(hours=10), timedelta(hours=5)],
        email=GUEST,
    )

    assert_wait(invite(administrator, tenant), 14_399, 14_400)
    assert invite(administrator, tenant, "another@example.com").status_code == 201
    other, other_admin = workspace("other")
    assert invite(other_admin, other).status_code == 201


def test_an_address_longer_than_the_stored_column_is_a_field_error() -> None:
    tenant, administrator = workspace("solar")
    address = "a" * 64 + "@" + ".".join(["b" * 63, "c" * 63, "d" * 57]) + ".test"
    assert len(address) == 255

    response = invite(administrator, tenant, address)

    assert response.status_code == 400
    assert set(response.json()["fields"]) == {"email"}
    assert not WorkspaceInvitation.objects.exists()


def test_a_refused_invitation_is_recorded_without_the_address(
    security_log: pytest.LogCaptureFixture,
) -> None:
    tenant, administrator = workspace("solar")
    earlier_invitations(tenant, administrator, [timedelta(hours=5)] * 3, email=GUEST)
    security_log.clear()

    assert invite(administrator, tenant).status_code == 429

    [line] = security_lines(security_log)
    assert line["event"] == "invitation_limited"
    assert (line["user_id"], line["tenant_id"], line["reason"]) == (
        administrator.pk,
        tenant.pk,
        "recipient_workspace",
    )
    assert len(line["subject"]) == 16
    assert GUEST not in security_log.text


def test_invitation_and_membership_changes_are_recorded_without_addresses(
    security_log: pytest.LogCaptureFixture,
) -> None:
    tenant, administrator = workspace("solar")
    sent = invite(administrator, tenant)
    assert sent.status_code == 201
    token = invitation_token()
    guest = User.objects.create_user(username="guest", email=GUEST)
    EmailAddress.objects.create(user=guest, email=GUEST, primary=True, verified=True)
    member = Client(enforce_csrf_checks=True)
    member.force_login(guest)
    csrf = member.get("/api/session/").json()["csrf_token"]
    accepted = member.post(
        "/api/invitations/accept/",
        {"token": token},
        content_type="application/json",
        HTTP_X_CSRFTOKEN=csrf,
    )
    assert accepted.status_code == 200
    revoked = invite(administrator, tenant, "later@example.com").json()["id"]
    admin = Client(enforce_csrf_checks=True)
    admin.force_login(administrator)
    csrf = admin.get("/api/session/").json()["csrf_token"]
    path = f"/api/tenants/{tenant.pk}"
    assert admin.delete(f"{path}/invitations/{revoked}/", HTTP_X_CSRFTOKEN=csrf).status_code == 204
    assert admin.delete(f"{path}/members/{guest.pk}/", HTTP_X_CSRFTOKEN=csrf).status_code == 204
    viewer = User.objects.create_user(username="viewer", email="viewer@example.com")
    Membership.objects.create(tenant=tenant, user=viewer)
    operator = User.objects.create_superuser(username="operator", email="operator@example.com")
    reassign_workspace_admin(operator, tenant.pk, viewer.pk, expected_admin_id=administrator.pk)

    lines = [
        (line["event"], line["user_id"], line["tenant_id"], line.get("target_id"))
        for line in security_lines(security_log)
    ]
    assert lines == [
        ("invitation_sent", administrator.pk, tenant.pk, sent.json()["id"]),
        ("invitation_accepted", guest.pk, tenant.pk, sent.json()["id"]),
        ("invitation_sent", administrator.pk, tenant.pk, revoked),
        ("invitation_revoked", administrator.pk, tenant.pk, revoked),
        ("workspace_member_removed", administrator.pk, tenant.pk, guest.pk),
        ("workspace_admin_reassigned", operator.pk, tenant.pk, viewer.pk),
    ]
    assert GUEST not in security_log.text
    assert "later@example.com" not in security_log.text


def accept(user: User, token: str) -> Any:
    client = Client(enforce_csrf_checks=True)
    client.force_login(user)
    csrf = client.get("/api/session/").json()["csrf_token"]
    return client.post(
        "/api/invitations/accept/",
        {"token": token},
        content_type="application/json",
        HTTP_X_CSRFTOKEN=csrf,
    )


@pytest.mark.parametrize(
    ("state", "status", "reason"),
    [
        ("expired", 400, "expired"),
        ("accepted", 400, "accepted"),
        ("other_address", 403, "email_unverified"),
    ],
)
def test_a_refused_acceptance_is_recorded_once_a_minute_with_its_workspace_and_invitation(
    state: str,
    status: int,
    reason: str,
    security_log: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(refusal_throttle, "_seen", OrderedDict())
    tenant, administrator = workspace("solar")
    assert invite(administrator, tenant).status_code == 201
    token = invitation_token()
    invitation = WorkspaceInvitation.objects.get()
    guest = User.objects.create_user(username="guest", email=GUEST)
    address = "other@example.com" if state == "other_address" else GUEST
    EmailAddress.objects.create(user=guest, email=address, primary=True, verified=True)
    if state == "expired":
        WorkspaceInvitation.objects.update(expires_at=timezone.now())
    elif state == "accepted":
        WorkspaceInvitation.objects.update(accepted_at=timezone.now())
    security_log.clear()

    statuses = [accept(guest, token).status_code for _ in range(2)]

    assert statuses == [status, status]
    denied = [line for line in security_lines(security_log) if line["event"] == "invitation_denied"]
    assert denied == [
        {
            "event": "invitation_denied",
            "user_id": guest.pk,
            "client_ip": None,
            "tenant_id": tenant.pk,
            "target_id": invitation.pk,
            "reason": reason,
        }
    ]
    assert not Membership.objects.filter(user=guest).exists()
    assert GUEST not in security_log.text


def _approve_plant(tenant: Tenant) -> None:
    from pyracast.regions.models import Region, RegionStatus

    Region.objects.create(
        tenant=tenant,
        name="GES",
        latitude=39.6,
        longitude=29.0,
        timezone="Europe/Istanbul",
        status=RegionStatus.APPROVED,
        revision=1,
        approved_revision=1,
        approved_at=timezone.now(),
    )


def test_workspaces_without_an_approved_plant_share_hourly_and_daily_invitation_budgets(
    security_log: pytest.LogCaptureFixture,
) -> None:
    from pyracast.accounts.authorization import Platform
    from pyracast.accounts.invitations import invite_workspace_member

    first, first_admin = workspace("unapproved-1")
    second, second_admin = workspace("unapproved-2")
    earlier_invitations(first, first_admin, [timedelta(minutes=10)] * 19)
    security_log.clear()

    # Two unapproved workspaces racing for the 20th hourly slot share it under lock.
    third, third_admin = workspace("unapproved-3")
    pairs = [
        (second, second_admin, "race-1@example.com"),
        (third, third_admin, "race-2@example.com"),
    ]
    start = Barrier(2)

    def send(entry: tuple[Tenant, User, str]) -> int:
        close_old_connections()
        try:
            start.wait(timeout=10)
            return int(invite(entry[1], entry[0], entry[2]).status_code)
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=2) as pool:
        statuses = sorted(pool.map(send, pairs))
    assert statuses == [201, 429]

    # First refusal emits the dedicated budget alarm immediately.
    alarms = [
        line for line in security_lines(security_log) if line["event"] == "mail_budget_reached"
    ]
    assert len(alarms) == 1
    assert alarms[0]["scope"] == "unapproved_invitations"
    assert alarms[0]["reason"] == "hourly"

    # An approved workspace and the platform administrator are unaffected by the shared budget.
    approved_tenant, approved_admin = workspace("approved-firm")
    _approve_plant(approved_tenant)
    assert invite(approved_admin, approved_tenant, "colleague@example.com").status_code == 201
    operator = User.objects.create_superuser(username="platform-op", email="op@example.com")
    invite_workspace_member(Platform(operator), first.pk, "new-member@example.com")

    # Across earlier hours in the same day, the daily cap of 100 holds for unapproved workspaces.
    WorkspaceInvitation.objects.update(created_at=timezone.now() - timedelta(hours=3))
    fourth, fourth_admin = workspace("unapproved-4")
    earlier_invitations(fourth, fourth_admin, [timedelta(hours=4)] * 80)
    security_log.clear()
    refused = invite(second_admin, second, "over-daily@example.com")
    assert refused.status_code == 429
    daily_alarms = [
        line for line in security_lines(security_log) if line["event"] == "mail_budget_reached"
    ]
    assert len(daily_alarms) == 1
    assert daily_alarms[0]["scope"] == "unapproved_invitations"
    assert daily_alarms[0]["reason"] == "daily"
    # Approved customer and platform admin remain unaffected at the daily ceiling too.
    assert invite(approved_admin, approved_tenant, "colleague-2@example.com").status_code == 201
    invite_workspace_member(Platform(operator), second.pk, "op-member@example.com")


def test_unapproved_workspace_invitations_leave_mailbox_room_for_due_forecasts() -> None:
    from django.core.mail import EmailMessage

    from pyracast.mail.errors import MailFailure, NotSentError
    from pyracast.notifications.jobs import process_notification
    from tests.support.notification_transmission import BACKEND, OpeningBackend
    from tests.support.notifications import SLOT, ready
    from tests.support.outbox import deliver_mail

    mailbox_day = 150

    def limited(_message: EmailMessage) -> None:
        if len(OpeningBackend.sent) >= mailbox_day:
            raise NotSentError(code=MailFailure.RATE_LIMITED)

    OpeningBackend.action, OpeningBackend.reply, OpeningBackend.sent = None, limited, []
    try:
        with override_settings(MAILERS={"default": {"BACKEND": BACKEND}}):
            accepted = 0
            for number in range(4):
                tenant, admin = workspace(f"new-firm-{number}")
                for guest in range(20):
                    answer = invite(admin, tenant, f"p{number}-{guest}@example.com")
                    accepted += answer.status_code == 201
            assert accepted <= 20
            deliver_mail()
            delivery = ready()
            assert process_notification(delivery.pk, SLOT)
            delivery.refresh_from_db()
            assert delivery.status == "sent"
            assert len(OpeningBackend.sent) <= 21
    finally:
        OpeningBackend.reply = None


def test_unapproved_workspace_invitations_never_block_an_approved_customer_or_platform_admin() -> (
    None
):
    from pyracast.accounts.authorization import Platform
    from pyracast.accounts.invitations import invite_workspace_member

    colleague = "engineer@customer.example"
    for name in ("unapproved-a", "unapproved-b"):
        tenant, admin = workspace(name)
        earlier_invitations(
            tenant,
            admin,
            [timedelta(hours=10), timedelta(hours=6), timedelta(hours=3)],
            email=colleague,
        )
    customer_tenant, customer_admin = workspace("approved-customer")
    _approve_plant(customer_tenant)
    assert invite(customer_admin, customer_tenant, colleague).status_code == 201

    other_unapproved, _ = workspace("other-unapproved")
    operator = User.objects.create_superuser(username="platform-op-2", email="op2@example.com")
    invite_workspace_member(Platform(operator), other_unapproved.pk, colleague)
