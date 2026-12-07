import hashlib
import json
import time
from datetime import timedelta

import pytest
from allauth.mfa.models import Authenticator
from allauth.mfa.totp.internal.auth import TOTP, generate_totp_secret
from django.conf import settings
from django.contrib.auth.models import User
from django.db import IntegrityError, connection, transaction
from django.http import HttpRequest
from django.test.utils import CaptureQueriesContext

from pyracast.accounts import support
from pyracast.accounts.authorization import Member
from pyracast.accounts.models import (
    Membership,
    OutboundMail,
    Tenant,
    WorkspaceInvitation,
)
from pyracast.accounts.session_tag import TAG
from pyracast.notifications.models import NotificationDelivery
from pyracast.plants.capacity import Values
from pyracast.plants.operations import create_plant
from pyracast.plants.parameters import PlantParameters
from tests.support.api import verified_admin
from tests.support.auth_lifecycle import totp_code
from tests.support.domain import make_system, plant_today
from tests.support.step_up import with_proof
from tests.support.support_visits import open_path, operator_session, visits

pytestmark = pytest.mark.django_db(transaction=True, databases=["default", "auth_cache"])


def test_a_console_post_records_one_visit_without_joining_or_sending(
    pyracast_logs: pytest.LogCaptureFixture,
) -> None:
    tenant = make_system().tenant
    client, operator = verified_admin()
    entry = open_path(tenant)
    assert client.get(entry).status_code == 405

    response = client.post(entry, {"reason": "  Ticket 12  "})
    assert (response.status_code, response["Location"]) == (303, f"/app/w/{tenant.pk}/")
    visit = visits().objects.get()
    assert (visit.user_id, visit.tenant_id, visit.workspace, visit.reason) == (
        operator.pk,
        tenant.pk,
        tenant.name,
        "Ticket 12",
    )
    assert visit.session_digest == hashlib.sha256(client.session[TAG].encode()).hexdigest()
    assert visit.closed_at is None
    assert visit.ends_at == visit.started_at + timedelta(minutes=30)

    again = client.post(entry, {"reason": "Second submit"})
    assert (again.status_code, again["Location"]) == (303, response["Location"])
    assert list(visits().objects.values_list("ends_at", "reason")) == [
        (visit.ends_at, visit.reason)
    ]
    page = client.get(entry.removesuffix("open/"))
    assert b"Return to visit" in page.content
    assert b'name="reason"' not in page.content

    lines = [
        record.message for record in pyracast_logs.records if "support_entered" in record.message
    ]
    assert len(lines) == 1
    assert tenant.name not in lines[0]
    assert "Ticket 12" not in lines[0]
    assert client.session[TAG] not in lines[0]
    line = json.loads(lines[0])
    assert (line["tenant_id"], line["target_id"]) == (tenant.pk, visit.pk)
    assert not Membership.objects.filter(user=operator).exists()
    assert not WorkspaceInvitation.objects.exists()
    assert not OutboundMail.objects.exists()
    assert not NotificationDelivery.objects.exists()


@pytest.mark.parametrize("reason", [" ", "x" * 201])
def test_the_entry_requires_a_short_reason(reason: str) -> None:
    tenant = make_system().tenant
    client, _ = verified_admin()
    response = client.post(open_path(tenant), {"reason": reason})
    assert response.status_code == 400
    assert "tenant.html" in " ".join(template.name or "" for template in response.templates)
    assert not visits().objects.exists()


def test_the_workspace_form_verifies_the_code_and_preserves_the_reason_on_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tenant = make_system().tenant
    client, operator = verified_admin(confirmed=False)
    Authenticator.objects.filter(user=operator).delete()
    secret = generate_totp_secret()
    factor = TOTP.activate(operator, secret).instance
    with_proof(
        client, operator, "mfa", age=60, reauthenticated=False, type=factor.type, id=factor.pk
    )
    now = time.time()
    monkeypatch.setattr("allauth.mfa.totp.internal.auth.time.time", lambda: now)
    valid = totp_code(secret, now)
    invalid = "000001" if valid == "000000" else "000000"
    entry = open_path(tenant)

    assert b'name="code"' in client.get(entry.removesuffix("open/")).content
    blank = client.post(entry, {"reason": " ", "code": valid})
    assert blank.status_code == 400
    assert b'name="code"' in blank.content
    assert not visits().objects.exists()

    missing = client.post(entry, {"reason": "Ticket 12"})
    assert missing.status_code == 400
    assert b'value="Ticket 12"' in missing.content
    assert not visits().objects.exists()

    with CaptureQueriesContext(connection) as captured:
        wrong = client.post(entry, {"reason": "Ticket 12", "code": invalid})
    assert wrong.status_code == 400
    destination = entry.removesuffix("open/").replace("/", "%2F")
    assert f'?next={destination}" data-console-confirm'.encode() in wrong.content
    sql = [query["sql"] for query in captured.captured_queries]
    locked = next(
        index
        for index, query in enumerate(sql)
        if "FOR NO KEY UPDATE" in query and 'FROM "auth_user"' in query
    )
    committed = sql.index("COMMIT", locked)
    rendered = next(
        index for index, query in enumerate(sql) if 'FROM "accounts_membership"' in query
    )
    assert committed < rendered
    assert b'value="Ticket 12"' in wrong.content
    assert "admin/workspace/confirm.html" not in {template.name for template in wrong.templates}
    assert not visits().objects.exists()

    right = client.post(entry, {"reason": "Ticket 12", "code": valid})
    assert (right.status_code, right["Location"]) == (303, f"/app/w/{tenant.pk}/")
    assert visits().objects.get().reason == "Ticket 12"


@pytest.mark.parametrize("flag", ["is_staff", "is_superuser"])
def test_console_entry_requires_both_platform_flags(flag: str) -> None:
    tenant = make_system().tenant
    client, operator = verified_admin()
    entry = open_path(tenant)
    assert client.get(entry.removesuffix("open/")).status_code == 200
    setattr(operator, flag, False)
    operator.save(update_fields=[flag])
    assert client.post(entry, {"reason": "Ticket 12"}).status_code == 302
    assert not visits().objects.exists()


@pytest.mark.parametrize("same_session", [True, False])
def test_opening_another_workspace_replaces_the_previous_visit(same_session: bool) -> None:
    first = make_system().tenant
    second = Tenant.objects.create(name="Second customer")
    client, operator = verified_admin()
    other = client if same_session else operator_session(operator)
    assert client.post(open_path(first), {"reason": "First"}).status_code == 303
    assert other.post(open_path(second), {"reason": "Second"}).status_code == 303
    original, current = visits().objects.order_by("pk")
    assert (original.tenant_id, original.closing) == (first.pk, "replaced")
    assert (current.tenant_id, current.closed_at) == (second.pk, None)
    with pytest.raises(IntegrityError, match="supportvisit_one_open_uniq"), transaction.atomic():
        visits().objects.create(
            user=operator,
            tenant_id=first.pk,
            workspace=first.name,
            reason="Third",
            session_digest=current.session_digest,
            started_at=current.started_at,
            ends_at=current.ends_at,
        )


def test_a_rolled_back_entry_does_not_alert(pyracast_logs: pytest.LogCaptureFixture) -> None:
    tenant = make_system().tenant
    client, _ = verified_admin()
    with transaction.atomic():
        assert client.post(open_path(tenant), {"reason": "Ticket 12"}).status_code == 303
        transaction.set_rollback(True)
    assert not visits().objects.exists()
    assert not any('"support_entered"' in record.message for record in pyracast_logs.records)


@pytest.mark.parametrize(("reason", "unknown"), [(" ", False), ("Ticket 12", False), (" ", True)])
def test_entry_with_stale_console_proof_hides_workspace_details(reason: str, unknown: bool) -> None:
    system = make_system()
    system.member.email = "customer-private@example.test"
    system.member.save(update_fields=["email"])
    system.tenant.name = "Confidential customer"
    system.tenant.save(update_fields=["name"])
    plant = create_plant(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        PlantParameters(
            name="Confidential array", production_start=plant_today(), mounting_type="fixed"
        ),
        Values(10, 10),
    )
    client, operator = verified_admin(confirmed=False)
    Authenticator.objects.filter(user=operator).delete()
    secret = generate_totp_secret()
    factor = TOTP.activate(operator, secret).instance
    invalid = "invalid-code"
    with_proof(
        client,
        operator,
        "mfa",
        age=settings.PYRACAST_CONSOLE_PROOF_SECONDS + 1,
        reauthenticated=False,
        type=factor.type,
        id=factor.pk,
    )
    tenant_id = system.tenant.pk + int(unknown)
    workspace = f"/admin/workspaces/{tenant_id}/"
    with CaptureQueriesContext(connection) as captured:
        response = client.post(workspace + "open/", {"reason": reason, "code": invalid})
    assert response.status_code == 403
    assert "admin/workspace/confirm.html" in {template.name for template in response.templates}
    assert response.context["refused"] is True
    assert response.context["next"] == workspace
    assert system.tenant.name.encode() not in response.content
    assert system.member.email.encode() not in response.content
    assert plant.name.encode() not in response.content
    assert not any('FROM "accounts_tenant"' in item["sql"] for item in captured.captured_queries)
    assert not visits().objects.exists()


@pytest.mark.parametrize(
    ("change", "status"), [("demotion", 403), ("factor removal", 403), ("workspace deletion", 404)]
)
def test_entry_rechecks_authority_and_workspace_when_it_locks_the_account(
    change: str,
    status: int,
    monkeypatch: pytest.MonkeyPatch,
    pyracast_logs: pytest.LogCaptureFixture,
) -> None:
    tenant = Tenant.objects.create(name="Customer workspace")
    client, operator = verified_admin()
    open_visit = support.open_visit

    def change_before_entry(request: HttpRequest, tenant_id: int, reason: str) -> object:
        if change == "demotion":
            User.objects.filter(pk=operator.pk).update(is_superuser=False)
        elif change == "factor removal":
            Authenticator.objects.filter(user=operator).delete()
        else:
            Tenant.objects.get(pk=tenant_id).delete()
        return open_visit(request, tenant_id, reason)

    monkeypatch.setattr(support, "open_visit", change_before_entry)
    assert client.post(open_path(tenant), {"reason": "Ticket 12"}).status_code == status
    assert not visits().objects.exists()
    assert not any('"support_entered"' in record.message for record in pyracast_logs.records)
