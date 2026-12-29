import json
import re
from io import BytesIO
from pathlib import Path
from typing import Any

import pytest
from django.contrib.auth.models import User
from django.core.mail import EmailMultiAlternatives
from django.db import transaction
from django.test import Client
from openpyxl import load_workbook

from pyracast.accounts.invitations import compose_invitation
from pyracast.accounts.models import InvitationDeliveryStatus, WorkspaceInvitation
from pyracast.api.permissions import ROUTE_POLICIES, TENANT
from pyracast.plants.portfolio_csv import CSV_MIME
from pyracast.xlsx import XLSX_MIME
from tests.support.domain import NOW
from tests.support.workspace_screens import WorkspaceScreens, client_for, workspace_screens

pytestmark = pytest.mark.django_db(transaction=True, reset_sequences=True)

SNAPSHOT = Path(__file__).resolve().parent / "snapshots" / "customer_answers.json"
# Session values minted per request or per session, not chosen by the workspace's data.
MINTED = frozenset({"csrf_token", "session_tag", "expires_at", "idle_seconds"})
INVITATION_TOKEN = re.compile(r"#token=[\w-]+")
INVITEE = "new-viewer@example.test"
SESSION = "/api/session/"


def stable(value: Any) -> Any:
    if isinstance(value, dict):
        return {
            key: f"<{key}>" if key in MINTED and child is not None else stable(child)
            for key, child in value.items()
        }
    if isinstance(value, list):
        return [stable(child) for child in value]
    return value


def body(response: Any) -> Any:
    if response.get("Content-Type") == XLSX_MIME:
        return [
            [sheet.title, [list(row) for row in sheet.iter_rows(values_only=True)]]
            for sheet in load_workbook(BytesIO(response.getvalue())).worksheets
        ]
    if response.get("Content-Type") == CSV_MIME:
        return response.content.decode("utf-8")
    return response.json() if response.content else None


def reads(client: Client, screens: WorkspaceScreens) -> dict[str, Any]:
    paths = ["/api/tenants/", SESSION]
    paths += [path for routes in screens.route_reads().values() for path in routes]
    answers = {}
    for path in paths:
        response = client.get(path)
        answer = body(response)
        answers[path] = [response.status_code, stable(answer) if path == SESSION else answer]
    return answers


def writes(client: Client, screens: WorkspaceScreens) -> dict[str, Any]:
    ids = {
        "tenant_id": screens.tenant.pk,
        "region_id": screens.plant.region_id,
        "plant_id": screens.plant.pk,
        "request_id": screens.proposal.pk,
        "invitation_id": screens.invitation.pk,
        "user_id": screens.viewer.pk,
        "incident_id": screens.outage.pk,
        "candidate_id": screens.candidate.pk,
        "job_id": screens.import_id,
        "token_id": 1,
    }
    answers = {}
    for route, methods in ROUTE_POLICIES.items():
        if not route.startswith(TENANT):
            continue
        url = route
        for name, value in ids.items():
            url = url.replace(f"<int:{name}>", str(value))
        for method in methods:
            if method == "GET":
                continue
            response = client.generic(method, "/" + url, b"{}", content_type="application/json")
            answers[f"{method} {route}"] = [response.status_code, body(response)]
    return answers


def rendered(message: EmailMultiAlternatives | object) -> dict[str, Any]:
    assert isinstance(message, EmailMultiAlternatives)
    html = str(message.alternatives[0][0])
    return {
        "subject": message.subject,
        "text": INVITATION_TOKEN.sub("#token=<token>", str(message.body)),
        "html": INVITATION_TOKEN.sub("#token=<token>", html),
    }


def mails(invitation_id: int) -> dict[str, Any]:
    with transaction.atomic():
        return {
            language: rendered(compose_invitation(invitation_id, language, NOW))
            for language in ("en", "tr")
        }


def invitation_mail(admin: Client, screens: WorkspaceScreens) -> dict[str, Any]:
    invitations = screens.base + "invitations/"
    sent = admin.post(invitations, {"email": INVITEE}, content_type="application/json")
    sent_id = sent.json()["id"]
    sent_mail = mails(sent_id)
    WorkspaceInvitation.objects.filter(pk=sent_id).update(
        delivery_status=InvitationDeliveryStatus.FAILED
    )
    resent = admin.post(f"{invitations}{sent_id}/resend/", {}, content_type="application/json")
    return {
        "sent": [sent.status_code, body(sent), sent_mail],
        "resent": [resent.status_code, body(resent), mails(resent.json()["id"])],
    }


def customer_answers(screens: WorkspaceScreens) -> dict[str, Any]:
    people: dict[str, User] = {"administrator": screens.admin, "viewer": screens.viewer}
    clients = {role: client_for(person) for role, person in people.items()}
    answers: dict[str, Any] = {
        "reads": {role: reads(client, screens) for role, client in clients.items()},
        "invitation": invitation_mail(clients["administrator"], screens),
        "writes": {role: writes(clients[role], screens) for role in ("viewer", "administrator")},
    }
    stored: dict[str, Any] = json.loads(json.dumps(answers, default=str))
    return stored


def test_members_and_administrators_get_the_same_answers_and_emails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    expected = json.loads(SNAPSHOT.read_text(encoding="utf-8"))
    assert customer_answers(workspace_screens(monkeypatch)) == expected
