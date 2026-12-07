import json
import logging
import secrets
from datetime import timedelta
from typing import Any

import pytest
from allauth.account.models import EmailAddress
from django.contrib.auth.models import User
from django.contrib.messages import get_messages
from django.test import Client, RequestFactory
from django.utils import timezone

from pyracast.accounts.audit import logger
from pyracast.accounts.invitations import invitation_digest
from pyracast.accounts.models import (
    InvitationState,
    Membership,
    OutboundMail,
    OutboundMailKind,
    Tenant,
    WorkspaceInvitation,
    WorkspaceRole,
)
from tests.support.api import verified_admin
from tests.support.step_up import stamped
from tests.support.workspaces import (
    ACCEPT,
    administered_workspace,
    post,
    signed_in,
    verified_account,
)

pytestmark = pytest.mark.django_db(transaction=True, databases=["default", "auth_cache"])

JOIN_CODE = "platform_account_cannot_join"
JOIN_MESSAGE = "Platform administrator accounts cannot join a workspace."
OWN_ADDRESS = "Enter the email of the person you are inviting."


@pytest.fixture
def security_log(
    caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> pytest.LogCaptureFixture:
    monkeypatch.setattr(logger, "handlers", [caplog.handler])
    monkeypatch.setattr(logger, "propagate", False)
    caplog.set_level(logging.INFO, logger=logger.name)
    return caplog


def security_events(log: pytest.LogCaptureFixture, name: str) -> list[dict[str, Any]]:
    return [
        event
        for record in log.records
        if record.name == logger.name
        and (event := json.loads(record.getMessage()))["event"] == name
    ]


def invitation_address(user: User, kind: str) -> str:
    if kind == "account":
        return user.email
    return EmailAddress.objects.create(
        user=user, email=f"{user.username}-alias@example.com", verified=kind == "verified"
    ).email


@pytest.mark.parametrize("kind", ["account", "verified", "unverified"])
@pytest.mark.parametrize(
    ("staff", "superuser", "active"),
    [(True, False, True), (False, True, True), (True, True, True), (True, True, False)],
)
@pytest.mark.parametrize(
    "door", ["api invite", "api resend", "console invite", "console create", "console resend"]
)
def test_invitation_doors_treat_platform_and_customer_addresses_alike(
    kind: str,
    staff: bool,
    superuser: bool,
    active: bool,
    door: str,
    security_log: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = timezone.now()
    monkeypatch.setattr(timezone, "now", lambda: now)
    platform = User.objects.create_user(
        username="platform",
        email="platform@example.com",
        is_staff=staff,
        is_superuser=superuser,
        is_active=active,
    )
    ordinary = User.objects.create_user(username="ordinary", email="ordinary@example.com")
    tenant, administrator = administered_workspace()
    member_client = signed_in(administrator)
    console, operator = verified_admin()
    before = Tenant.objects.count()
    results = []

    for person in (ordinary, platform):
        address = invitation_address(person, kind)
        response, workspace = send_invitation(
            door, tenant, administrator, member_client, operator, console, address, person.username
        )
        sent = WorkspaceInvitation.objects.filter(tenant=workspace, email=address).order_by("pk")
        expected_states = [InvitationState.SUPERSEDED] if door.endswith("resend") else []
        assert [row.state_at(now) for row in sent] == [*expected_states, InvitationState.PENDING]
        invitation = sent.last()
        assert invitation is not None
        assert invitation.role == (
            WorkspaceRole.ADMIN if door == "console create" else WorkspaceRole.VIEWER
        )
        assert list(
            OutboundMail.objects.filter(recipient=address).values_list("invitation_id", "kind")
        ) == [(invitation.pk, OutboundMailKind.WORKSPACE_INVITATION)]
        assert [
            line["target_id"]
            for line in security_events(security_log, "invitation_sent")
            if line["target_id"] == invitation.pk
        ] == [invitation.pk]
        limited = (
            post(
                member_client,
                f"/api/tenants/{workspace.pk}/invitations/{invitation.pk}/resend/",
                {},
            )
            if door.startswith("api")
            else console.post(
                f"/admin/workspaces/{workspace.pk}/invitations/{invitation.pk}/reissue/"
            )
        )
        if door.startswith("api"):
            assert (limited.status_code, limited.json()["code"]) == (429, "invitation_rate_limited")
            budget: object = limited["Retry-After"]
        else:
            assert limited.status_code == 302
            assert any(
                "Too many invitations were sent." in str(message)
                for message in get_messages(limited.wsgi_request)
            )
            budget = True
        assert sent.count() == len(expected_states) + 1
        results.append((response, invitation.expires_at - invitation.created_at, budget))

    assert results[0] == results[1]
    assert len(security_events(security_log, "invitation_sent")) == 2
    assert Tenant.objects.count() == before + (2 if door == "console create" else 0)


def send_invitation(
    door: str,
    tenant: Tenant,
    administrator: User,
    member_client: Client,
    operator: User,
    console: Client,
    address: str,
    name: str,
) -> tuple[object, Tenant]:
    workspace = tenant
    api_path = f"/api/tenants/{tenant.pk}/invitations/"
    console_path = f"/admin/workspaces/{tenant.pk}/"
    if door.endswith("resend"):
        old = WorkspaceInvitation.objects.create(
            tenant=tenant,
            email=address,
            created_by=administrator if door.startswith("api") else operator,
            expires_at=timezone.now() + timedelta(days=1),
        )
        WorkspaceInvitation.objects.filter(pk=old.pk).update(
            created_at=timezone.now() - timedelta(minutes=2)
        )
    if door.startswith("api"):
        response = (
            post(member_client, f"{api_path}{old.pk}/resend/", {})
            if door == "api resend"
            else post(member_client, api_path, {"email": address.upper()})
        )
        assert response.status_code == 201
        body = response.json()
        assert set(body) == {
            "id",
            "email",
            "role",
            "state",
            "created_at",
            "expires_at",
            "delivery_status",
        }
        assert body["email"] == address
        return tuple(body[key] for key in ("role", "state", "delivery_status")), workspace

    match door:
        case "console create":
            response = console.post(
                "/admin/workspaces/new/",
                {"name": name, "administrator_email": address.upper(), "language": "en"},
            )
            assert response.status_code == 302
            workspace = Tenant.objects.get(name=name)
            destination = f"/admin/workspaces/{workspace.pk}/"
        case "console resend":
            response = console.post(f"{console_path}invitations/{old.pk}/reissue/")
            destination = f"{console_path}#invitations-title"
        case _:
            response = console.post(
                f"{console_path}invitations/new/", {"email": address.upper(), "language": "en"}
            )
            destination = f"{console_path}#invitations-title"
    assert (response.status_code, response["Location"]) == (302, destination)
    notice = f"The invitation to {address} is being sent; its state appears in the list."
    assert notice in [str(message) for message in get_messages(response.wsgi_request)]
    return response.status_code, workspace


@pytest.mark.parametrize("pending", [True, False], ids=["pending", "closed"])
@pytest.mark.parametrize("matches", [True, False], ids=["matching-address", "other-address"])
def test_platform_acceptance_only_refuses_a_pending_invitation(
    pending: bool, matches: bool, security_log: pytest.LogCaptureFixture
) -> None:
    tenant, administrator = administered_workspace()
    actor = verified_account("operator", "operator@example.com")
    token = secrets.token_urlsafe()
    now = timezone.now()
    invite = WorkspaceInvitation.objects.create(
        tenant=tenant,
        email=actor.email if matches else "other@example.com",
        created_by=administrator,
        expires_at=now + timedelta(days=1) if pending else now,
        token_hash=invitation_digest(token),
    )
    User.objects.filter(pk=actor.pk).update(is_staff=True, is_superuser=True)
    answer = post(signed_in(actor), ACCEPT, {"token": token})

    assert answer.status_code == 400
    assert answer.json()["code"] == (JOIN_CODE if pending else "invitation_unavailable")
    if pending:
        assert answer.json()["message"] == JOIN_MESSAGE
        reasons = [line["reason"] for line in security_events(security_log, "invitation_denied")]
        assert reasons == ["platform_account"]
    invite.refresh_from_db()
    assert invite.state_at(now) == (InvitationState.PENDING if pending else InvitationState.EXPIRED)
    assert not Membership.objects.filter(tenant=tenant, user=actor).exists()
    assert not OutboundMail.objects.exists()


@pytest.mark.parametrize("creation", [False, True], ids=["invite", "create"])
@pytest.mark.parametrize("kind", ["account", "verified"])
def test_console_forms_refuse_the_signed_in_operators_own_address(
    creation: bool,
    kind: str,
    security_log: pytest.LogCaptureFixture,
) -> None:
    tenant = Tenant.objects.create(name="Customer workspace")
    console, operator = verified_admin()
    operator.email = "operator@example.com"
    operator.save(update_fields=["email"])
    address = invitation_address(operator, kind).upper()
    request = RequestFactory().get("/admin/")
    request.user = operator
    request.session = console.session
    stamped(request, operator)
    request.session.save()
    data = {"language": "tr"}
    if creation:
        field, path = "administrator_email", "/admin/workspaces/new/"
        data["name"] = "Another workspace"
    else:
        field, path = "email", f"/admin/workspaces/{tenant.pk}/invitations/new/"
        data["role"] = WorkspaceRole.ADMIN
    data[field] = address

    response = console.post(path, data)

    assert response.status_code == 400
    form = response.context["form"]
    assert list(form.errors[field]) == [OWN_ADDRESS]
    assert all(form[key].value() == value for key, value in data.items())
    assert list(Tenant.objects.values_list("pk", flat=True)) == [tenant.pk]
    assert not WorkspaceInvitation.objects.exists()
    assert not OutboundMail.objects.exists()
    assert not security_events(security_log, "invitation_sent")
