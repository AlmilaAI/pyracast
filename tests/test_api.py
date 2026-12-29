import logging
import re
from time import time
from typing import Any

import pytest
from allauth.account.models import EmailAddress
from allauth.mfa.totp.internal.auth import TOTP, generate_totp_secret
from django.contrib.auth.models import AnonymousUser, User
from django.core.exceptions import ObjectDoesNotExist, ValidationError
from django.test import Client, RequestFactory
from rest_framework.exceptions import ValidationError as APIValidationError

from pyracast.accounts.authorization import Member
from pyracast.accounts.models import Membership, Tenant, WorkspaceRole
from pyracast.api.errors import exception_handler
from pyracast.api.serializers import RegionInput
from pyracast.api.views import TenantsView
from pyracast.platform_admin.records import ReadOnlyAdmin
from pyracast.platform_admin.site import site
from pyracast.regions.models import Region
from pyracast.regions.operations import submit_region
from tests.support.account_sessions import totp_clock
from tests.support.api import verified_admin
from tests.support.auth_lifecycle import totp_code

pytestmark = pytest.mark.django_db


@pytest.fixture
def customer() -> tuple[Client, User, Tenant]:
    user = User.objects.create_user(username="customer")
    tenant = Tenant.objects.create(name="Customer")
    Membership.objects.create(user=user, tenant=tenant, role=WorkspaceRole.ADMIN)
    client = Client()
    client.force_login(user)
    return client, user, tenant


def region_input() -> dict[str, Any]:
    return {"name": "Reference", "latitude": 39.9, "longitude": 32.8}


@pytest.mark.django_db(transaction=True)
def test_tenant_isolation_and_read_only_ownership(customer: tuple[Client, User, Tenant]) -> None:
    client, user, tenant = customer
    region = submit_region(Member(user), tenant.pk, **region_input())
    own = f"/api/tenants/{tenant.pk}/regions/{region.pk}/"
    reminders = "reminders/"
    assert client.get(f"{own}location-change-requests/").json()["count"] == 0
    other = Tenant.objects.create(name="Other")
    other_user = User.objects.create_user(username="other")
    Membership.objects.create(user=other_user, tenant=other, role=WorkspaceRole.ADMIN)
    client.force_login(other_user)
    assert client.get(f"{own}location-change-requests/").status_code == 403
    assert client.get(own + reminders).status_code == 403
    assert client.delete(own).status_code == 403
    foreign = f"/api/tenants/{other.pk}/regions/{region.pk}/"
    assert client.get(f"{foreign}location-change-requests/").status_code == 404
    assert client.get(foreign + reminders).status_code == 404
    assert Client().get(own + reminders).status_code == 401
    csrf = Client(enforce_csrf_checks=True)
    csrf.force_login(user)
    assert csrf.delete(own).status_code == 403
    assert (
        csrf.post(
            "/api/auth/browser/v1/auth/login",
            {"email": "customer@example.com", "password": "test"},
            content_type="application/json",
        ).status_code
        == 403
    )
    region.refresh_from_db()
    assert region.deleted_at is None


def test_mfa_and_admin_read_only_boundaries() -> None:
    user = User.objects.create_user(username="unverified", is_staff=True, is_superuser=True)
    client = Client()
    client.force_login(user)
    assert client.get("/admin/").status_code == 302
    _, admin_user = verified_admin()
    request = RequestFactory().post("/admin/")
    request.user = admin_user
    read_only = ReadOnlyAdmin(Region, site)
    assert not read_only.has_add_permission(request)
    assert not read_only.has_change_permission(request)
    assert not read_only.has_delete_permission(request)
    request.user = AnonymousUser()
    assert not site.has_permission(request)


@pytest.mark.parametrize(
    ("error", "status"),
    [
        (ObjectDoesNotExist(), 404),
        (ValidationError("invalid"), 400),
        (APIValidationError("invalid"), 400),
    ],
)
def test_stable_errors(error: Exception, status: int) -> None:
    response = exception_handler(error, {})
    assert response is not None
    assert response.status_code == status
    assert "secret" not in str(response.data)


def test_region_input_rejects_a_list() -> None:
    serializer = RegionInput(data=[])
    assert not serializer.is_valid()


def test_unknown_error_answers_json_with_reference_and_logs_traceback(
    customer: tuple[Client, User, Tenant],
    monkeypatch: pytest.MonkeyPatch,
    pyracast_logs: pytest.LogCaptureFixture,
) -> None:
    _, user, _ = customer

    def fail(*args: object, **kwargs: object) -> None:
        raise RuntimeError("private failure detail")

    monkeypatch.setattr(TenantsView, "get", fail)
    client = Client(raise_request_exception=False)
    client.force_login(user)
    response = client.get("/api/tenants/")
    assert response.status_code == 500
    assert response["Content-Type"] == "application/json"
    assert "no-store" in response["Cache-Control"]
    body = response.json()
    assert set(body) == {"code", "message", "request_id"}
    assert body["code"] == "server_error"
    assert body["message"] == "Something went wrong. Try again."
    assert re.fullmatch(r"[0-9a-f]{32}", body["request_id"])
    assert "private failure detail" not in response.content.decode()
    records = [record for record in pyracast_logs.records if record.name == "pyracast.api"]
    assert len(records) == 1
    assert records[0].levelno == logging.ERROR
    assert records[0].exc_info is None
    payload = records[0].msg
    assert isinstance(payload, dict)
    assert payload["event"] == "api_server_error"
    assert payload["request_id"] == body["request_id"]
    assert payload["method"] == "GET"
    assert payload["path"] == "/api/tenants/"
    assert payload["view"] == "TenantsView"
    assert payload["error_type"] == "RuntimeError"
    assert payload["origin"]
    assert payload["frames"]
    assert "private failure detail" not in str(payload)


def test_missing_object_logs_its_model_and_answers_404(
    pyracast_logs: pytest.LogCaptureFixture,
) -> None:
    response = exception_handler(Region.DoesNotExist(), {})
    assert response is not None
    assert response.status_code == 404
    assert response.data == {"code": "not_found", "message": "The requested item was not found."}
    [record] = [record for record in pyracast_logs.records if record.name == "pyracast.api"]
    assert record.levelno == logging.WARNING
    assert record.msg == {"event": "api_object_not_found", "model": "Region"}


def test_entrypoints(monkeypatch: pytest.MonkeyPatch) -> None:
    from pyracast import cli, wsgi

    seen: list[bool] = []
    monkeypatch.setattr(cli, "execute_from_command_line", lambda: seen.append(True))
    cli.main()
    assert seen == [True]
    assert callable(wsgi.application)


@pytest.mark.django_db(transaction=True, databases=["default", "auth_cache"])
def test_admin_login_requires_password_and_totp(monkeypatch: pytest.MonkeyPatch) -> None:
    now = time()
    totp_clock(monkeypatch, now)
    password = "test-only-" + "x" * 40
    user = User.objects.create_superuser(
        username="mfa-login", email="operator@example.com", password=password
    )
    EmailAddress.objects.create(user=user, email=user.email, primary=True, verified=True)
    secret = generate_totp_secret()
    TOTP.activate(user, secret)
    client = Client(enforce_csrf_checks=True)
    token = client.get("/api/session/").json()["csrf_token"]
    response = client.post(
        "/api/auth/browser/v1/auth/login",
        {"email": user.email, "password": password},
        content_type="application/json",
        HTTP_X_CSRFTOKEN=token,
    )
    assert response.status_code == 401
    assert not response.json()["meta"]["is_authenticated"]
    assert client.get("/admin/").status_code == 302
    response = client.post(
        "/api/auth/browser/v1/auth/2fa/authenticate",
        {"code": totp_code(secret, now)},
        content_type="application/json",
        HTTP_X_CSRFTOKEN=token,
    )
    assert response.status_code == 200, response.json()
    assert client.get("/admin/").status_code == 200
