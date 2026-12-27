import pytest
from django.contrib.auth.models import User
from django.test import Client

from pyracast.accounts.models import Membership, Tenant, TermsAcceptance, WorkspaceRole
from pyracast.accounts.operations import register_account
from pyracast.accounts.terms import TERMS_VERSION
from pyracast.erasure import erase_account
from tests.support.budgets import count_queries
from tests.support.support_visits import operator_in_visit, support_headers
from tests.support.workspaces import administered_workspace

pytestmark = pytest.mark.django_db(transaction=True, databases=["default", "auth_cache"])


def _terms_by_tenant(client: Client, headers: dict[str, str] | None = None) -> dict[int, object]:
    response = client.get("/api/tenants/", headers=headers)
    assert response.status_code == 200
    return {row["id"]: row["terms_to_accept"] for row in response.json()["results"]}


def test_only_the_current_workspace_administrator_can_accept_the_current_terms() -> None:
    tenant, administrator = administered_workspace()
    other = Tenant.objects.create(name="Another company")
    viewer = User.objects.create_user(username="viewer")
    Membership.objects.create(tenant=tenant, user=viewer, role=WorkspaceRole.VIEWER)
    path = f"/api/tenants/{tenant.pk}/terms/"
    body = {"version": str(TERMS_VERSION)}
    client = Client()
    client.force_login(viewer)
    assert client.get(path).status_code == 405
    assert _terms_by_tenant(client) == {tenant.pk: None}
    assert client.post(path, body, content_type="application/json").status_code == 403

    client.force_login(administrator)
    assert client.get(path).status_code == 405
    assert _terms_by_tenant(client) == {tenant.pk: str(TERMS_VERSION)}
    assert (
        client.post(
            f"/api/tenants/{other.pk}/terms/", body, content_type="application/json"
        ).status_code
        == 403
    )
    assert (
        client.post(path, {"version": "2020-01-01"}, content_type="application/json").status_code
        == 400
    )
    assert not TermsAcceptance.objects.exists()
    assert client.post(path, body, content_type="application/json").status_code == 204
    first = TermsAcceptance.objects.get()
    assert (first.account_id, first.version, first.way) == (
        administrator.pk,
        TERMS_VERSION,
        "notice",
    )
    assert _terms_by_tenant(client) == {tenant.pk: None}
    assert client.post(path, body, content_type="application/json").status_code == 204
    assert TermsAcceptance.objects.get().accepted_at == first.accepted_at


def test_tenants_answer_reports_terms_to_accept_for_roles_visit_post_and_constant_queries() -> None:
    first, administrator = administered_workspace()
    viewer_workspace = Tenant.objects.create(name="Viewer workspace")
    Membership.objects.create(
        tenant=viewer_workspace, user=administrator, role=WorkspaceRole.VIEWER
    )
    visitor, visit = operator_in_visit(first)
    assert _terms_by_tenant(visitor, support_headers(visitor, visit)) == {first.pk: None}

    client = Client()
    client.force_login(administrator)
    assert _terms_by_tenant(client) == {
        first.pk: str(TERMS_VERSION),
        viewer_workspace.pk: None,
    }
    created = client.post(
        "/api/tenants/", {"name": "Opened workspace"}, content_type="application/json"
    )
    assert created.status_code == 201
    assert created.json()["terms_to_accept"] == str(TERMS_VERSION)

    assert (
        client.post(
            f"/api/tenants/{first.pk}/terms/",
            {"version": str(TERMS_VERSION)},
            content_type="application/json",
        ).status_code
        == 204
    )
    created_after = client.post(
        "/api/tenants/", {"name": "After acceptance"}, content_type="application/json"
    )
    assert created_after.status_code == 201
    assert created_after.json()["terms_to_accept"] is None
    assert all(value is None for value in _terms_by_tenant(client).values())

    def read_tenants() -> None:
        assert client.get("/api/tenants/").status_code == 200

    small = count_queries(read_tenants)
    for index in range(10):
        extra = Tenant.objects.create(name=f"Extra {index}")
        Membership.objects.create(tenant=extra, user=administrator, role=WorkspaceRole.ADMIN)
    many = count_queries(read_tenants)
    assert many == small


def test_anonymising_an_account_keeps_the_acceptance_without_its_identity() -> None:
    account = User.objects.create_user(username="recipient", email="recipient@example.com")
    register_account(account, language="en", workspace_name=None)
    acceptance = TermsAcceptance.objects.get(account=account)

    erase_account(account.pk, execute=True)

    account.refresh_from_db()
    assert account.username == f"erased-{account.pk}"
    assert account.email == ""
    assert TermsAcceptance.objects.get(account=account).pk == acceptance.pk
