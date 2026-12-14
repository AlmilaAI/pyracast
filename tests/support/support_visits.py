from __future__ import annotations

from typing import TYPE_CHECKING, Any

from allauth.mfa.models import Authenticator
from django.apps import apps
from django.contrib.auth.models import User
from django.test import Client

from pyracast.accounts.models import Tenant
from pyracast.accounts.session_tag import TAG
from tests.support.api import verified_admin
from tests.support.passkeys import PasskeyDevice
from tests.support.step_up import with_proof

if TYPE_CHECKING:
    from pyracast.accounts.models import SupportChange, SupportEditing, SupportRead, SupportVisit

EDITING = "/api/session/support/editing/"


def visits() -> type[SupportVisit]:
    return apps.get_model("accounts", "SupportVisit")


def reads() -> type[SupportRead]:
    return apps.get_model("accounts", "SupportRead")


def editings() -> type[SupportEditing]:
    return apps.get_model("accounts", "SupportEditing")


def changes() -> type[SupportChange]:
    return apps.get_model("accounts", "SupportChange")


def open_path(tenant: Tenant) -> str:
    return f"/admin/workspaces/{tenant.pk}/open/"


def operator_in_visit(tenant: Tenant) -> tuple[Client, SupportVisit]:
    client, operator = verified_admin()
    response = client.post(open_path(tenant), {"reason": "Ticket 12"})
    assert response.status_code == 303
    return client, visits().objects.get(user=operator, tenant_id=tenant.pk)


def operator_session(operator: User) -> Client:
    client = Client()
    client.force_login(operator)
    factors = Authenticator.objects.filter(user=operator)
    factor = factors.filter(type=Authenticator.Type.WEBAUTHN).first() or factors.get(
        type=Authenticator.Type.TOTP
    )
    with_proof(client, operator, "mfa", age=0, reauthenticated=True, type=factor.type, id=factor.pk)
    return client


def support_headers(client: Client, visit: SupportVisit) -> dict[str, str]:
    return {"X-Session-Tag": client.session[TAG], "X-Support-Visit": str(visit.pk)}


def confirm_with_passkey(client: Client, operator: User) -> None:
    key = Authenticator.objects.filter(
        user=operator, type=Authenticator.Type.WEBAUTHN
    ).first() or PasskeyDevice().seed(operator, "Console key")
    with_proof(client, operator, "mfa", age=0, reauthenticated=True, type=key.type, id=key.pk)


def switch_editing(client: Client, visit: SupportVisit, editing: bool) -> Any:
    return client.post(
        EDITING,
        {"editing": editing},
        content_type="application/json",
        headers=support_headers(client, visit),
    )


def editing_on(client: Client, visit: SupportVisit) -> None:
    confirm_with_passkey(client, visit.user)
    response = switch_editing(client, visit, True)
    assert response.status_code == 200, response.content
    assert response.json()["support"]["editing"] is True
