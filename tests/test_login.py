import pytest
from django.contrib.auth.models import User
from django.test import Client

from pyracast.accounts.models import Membership, Tenant, WorkspaceRole
from pyracast.accounts.terms import TERMS_VERSION

pytestmark = pytest.mark.django_db


def test_tenant_list_includes_only_authenticated_users_memberships() -> None:
    user = User.objects.create_user(username="member")
    other = User.objects.create_user(username="other")
    first = Tenant.objects.create(name="First")
    hidden = Tenant.objects.create(name="Hidden")
    second = Tenant.objects.create(name="Second")
    Membership.objects.create(user=user, tenant=second)
    Membership.objects.create(user=user, tenant=first, role=WorkspaceRole.ADMIN)
    Membership.objects.create(user=other, tenant=hidden)
    client = Client()
    client.force_login(user)

    response = client.get("/api/tenants/")

    assert response.status_code == 200
    assert response.json() == {
        "count": 2,
        "next": None,
        "previous": None,
        "results": [
            {
                "id": first.pk,
                "name": "First",
                "role": "admin",
                "pending_review_count": 0,
                "unread_outcome_count": 0,
                "support_changed_at": None,
                "terms_to_accept": str(TERMS_VERSION),
            },
            {
                "id": second.pk,
                "name": "Second",
                "role": "viewer",
                "pending_review_count": None,
                "unread_outcome_count": 0,
                "support_changed_at": None,
                "terms_to_accept": None,
            },
        ],
    }


@pytest.mark.parametrize("platform", [False, True])
def test_tenant_list_is_empty_without_memberships(platform: bool) -> None:
    user = User.objects.create_user(username="outsider", is_staff=platform, is_superuser=platform)
    Tenant.objects.create(name="Hidden")
    client = Client()
    client.force_login(user)

    response = client.get("/api/tenants/")

    assert response.status_code == 200
    assert response.json()["count"] == 0
    assert response.json()["results"] == []


def test_anonymous_tenant_listing_is_denied() -> None:
    response = Client().get("/api/tenants/")

    assert response.status_code == 401
    assert response["WWW-Authenticate"] == "Session"


@pytest.mark.parametrize("method", ["put", "patch", "delete"])
def test_tenant_list_does_not_allow_unsupported_writes(method: str) -> None:
    user = User.objects.create_user(username="customer")
    client = Client()
    client.force_login(user)

    response = getattr(client, method)("/api/tenants/", {}, content_type="application/json")

    assert response.status_code == 405
    assert not Tenant.objects.exists()


def test_tenant_list_post_requires_a_workspace_name() -> None:
    user = User.objects.create_user(username="customer")
    client = Client()
    client.force_login(user)

    response = client.post("/api/tenants/", {}, content_type="application/json")

    assert response.status_code == 400
    assert response.json()["code"] == "invalid_request"
    assert not Tenant.objects.exists()
