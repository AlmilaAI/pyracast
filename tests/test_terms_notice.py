import pytest
from django.contrib.auth.models import User
from django.test import Client

from pyracast.accounts.models import Membership, Tenant, TermsAcceptance, WorkspaceRole
from pyracast.accounts.operations import register_account
from pyracast.accounts.terms import TERMS_VERSION
from pyracast.erasure import erase_account
from tests.support.workspaces import administered_workspace

pytestmark = pytest.mark.django_db(transaction=True)


def test_only_the_current_workspace_administrator_can_accept_the_current_terms() -> None:
    tenant, administrator = administered_workspace()
    other = Tenant.objects.create(name="Another company")
    viewer = User.objects.create_user(username="viewer")
    Membership.objects.create(tenant=tenant, user=viewer, role=WorkspaceRole.VIEWER)
    path = f"/api/tenants/{tenant.pk}/terms/"
    body = {"version": str(TERMS_VERSION)}
    client = Client()
    client.force_login(viewer)
    assert client.get(path).status_code == 403
    assert client.post(path, body, content_type="application/json").status_code == 403

    client.force_login(administrator)
    assert client.get(path).json() == body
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
    assert client.get(path).json() == {"version": None}
    assert client.post(path, body, content_type="application/json").status_code == 204
    assert TermsAcceptance.objects.get().accepted_at == first.accepted_at


def test_anonymising_an_account_keeps_the_acceptance_without_its_identity() -> None:
    account = User.objects.create_user(username="recipient", email="recipient@example.com")
    register_account(account, language="en", workspace_name=None)
    acceptance = TermsAcceptance.objects.get(account=account)

    erase_account(account.pk, execute=True)

    account.refresh_from_db()
    assert account.username == f"erased-{account.pk}"
    assert account.email == ""
    assert TermsAcceptance.objects.get(account=account).pk == acceptance.pk
