import time
from collections.abc import Callable
from enum import Enum
from typing import Any

import pytest
from allauth.account.internal.flows.login import get_authentication_records
from allauth.account.models import EmailAddress
from django.contrib.auth import get_user
from django.contrib.auth.models import User
from django.db import transaction
from django.test import Client, RequestFactory
from django.utils import timezone
from rest_framework.test import APIRequestFactory

from pyracast.accounts import security, support
from pyracast.accounts.models import Membership, OutboundMail, SupportClosing, Tenant
from pyracast.api.session import SessionSupportEditingView
from tests.support.account_sessions import capture_security_events, moment
from tests.support.passkeys import CONFIRM, PasskeyDevice
from tests.support.step_up import holds_current_authority
from tests.support.support_visits import (
    EDITING,
    confirm_with_passkey,
    editings,
    open_path,
    operator_in_visit,
    operator_session,
    support_headers,
    switch_editing,
    visits,
)

pytestmark = pytest.mark.django_db(transaction=True)


@pytest.fixture
def lines(
    caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> Callable[[], list[dict[str, Any]]]:
    events = capture_security_events(caplog, monkeypatch)
    return lambda: [line for line in events() if line["event"] == "support_editing"]


def editing(client: Client) -> Any:
    return client.get("/api/session/").json()["support"]["editing"]


def states(visit_id: int) -> list[bool]:
    return list(
        editings()
        .objects.filter(visit_id=visit_id)
        .order_by("at", "pk")
        .values_list("editing", flat=True)
    )


def test_editing_is_off_after_entry_and_turning_it_on_needs_a_recent_passkey(
    lines: Callable[[], list[dict[str, Any]]], monkeypatch: pytest.MonkeyPatch
) -> None:
    tenant = Tenant.objects.create(name="Visited workspace")
    client, visit = operator_in_visit(tenant)
    assert editing(client) is False
    PasskeyDevice().seed(visit.user, "Console key")

    stale = switch_editing(client, visit, True)
    assert stale.status_code == 401
    assert stale.json()["data"]["flows"] == [
        {"id": "mfa_reauthenticate", "types": ["totp", "webauthn"]}
    ]
    assert stale.json()["errors"][0]["code"] == "mfa_reauthentication_required"
    assert editing(client) is False
    assert states(visit.pk) == []

    confirm_with_passkey(client, visit.user)
    turned_on = switch_editing(client, visit, True)
    assert turned_on.status_code == 200
    assert turned_on.json()["support"]["editing"] is True
    assert turned_on.json()["support"]["visit_id"] == visit.pk
    assert switch_editing(client, visit, True).json()["support"]["editing"] is True
    assert states(visit.pk) == [True]
    assert editing(client) is True

    monkeypatch.setattr(security, "time", moment(time.time() + security.CONFIRMATION.seconds() + 1))
    turned_off = switch_editing(client, visit, False)
    assert turned_off.status_code == 200
    assert turned_off.json()["support"]["editing"] is False
    assert switch_editing(client, visit, False).status_code == 200
    assert states(visit.pk) == [True, False]
    assert [(line["target_id"], line["tenant_id"], line["reason"]) for line in lines()] == [
        (visit.pk, tenant.pk, "on"),
        (visit.pk, tenant.pk, "off"),
    ]


def test_a_switch_refused_for_stale_confirmation_records_the_denial(
    caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    events = capture_security_events(caplog, monkeypatch)
    tenant = Tenant.objects.create(name="Visited workspace")
    client, visit = operator_in_visit(tenant)
    PasskeyDevice().seed(visit.user, "Console key")
    assert switch_editing(client, visit, True).status_code == 401
    assert [
        (line["user_id"], line["tenant_id"], line["view"], line["reason"])
        for line in events()
        if line["event"] == "authorization_denied"
    ] == [(visit.user_id, tenant.pk, "SessionSupportEditingView", "mfa_reauthentication_required")]
    assert states(visit.pk) == []


@pytest.mark.django_db(transaction=True, databases=["default", "auth_cache"])
def test_a_credential_change_ends_support_confirmation_without_signing_out() -> None:
    operator = User.objects.create_user(
        username="operator", email="operator@example.com", is_staff=True, is_superuser=True
    )
    EmailAddress.objects.create(user=operator, email=operator.email, primary=True, verified=True)
    device = PasskeyDevice()
    device.seed(operator, "Console key")
    client = Client(enforce_csrf_checks=True)
    client.force_login(operator)
    assert device.verify(client, CONFIRM).status_code == 200
    assert holds_current_authority(client, operator.pk)

    request = RequestFactory().post(EDITING)
    request.user = operator
    request.session = client.session
    EmailAddress.objects.create(user=operator, email="secondary@example.com", verified=True)
    assert not holds_current_authority(client, operator.pk)

    with transaction.atomic():
        User.objects.select_for_update().get(pk=operator.pk)
        assert security.has_passkey_evidence(request, within=security.CONFIRMATION)
        assert not support.has_current_passkey_confirmation(request)

    assert get_authentication_records(request, operator)[-1]["reauthenticated"] is False
    assert request.session.modified
    assert get_user(request).pk == operator.pk


def test_an_unknown_editing_result_raises_without_recording_a_denial(
    caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    class FutureSwitch(Enum):
        UNHANDLED = "unhandled"

    tenant = Tenant.objects.create(name="Visited workspace")
    client, visit = operator_in_visit(tenant)
    events = capture_security_events(caplog, monkeypatch)
    monkeypatch.setattr(support, "switch_editing", lambda *_args: FutureSwitch.UNHANDLED)

    request = APIRequestFactory().post(
        EDITING, {"editing": True}, format="json", headers=support_headers(client, visit)
    )
    request.user = visit.user
    request.session = client.session
    view = SessionSupportEditingView()
    with pytest.raises(AssertionError, match="FutureSwitch"):
        view.post(view.initialize_request(request))

    assert events() == []
    assert states(visit.pk) == []


def test_an_account_with_only_the_authenticator_code_cannot_turn_editing_on() -> None:
    tenant = Tenant.objects.create(name="Visited workspace")
    client, visit = operator_in_visit(tenant)
    response = switch_editing(client, visit, True)
    assert (response.status_code, response.json()["code"]) == (403, "passkey_required")
    assert response.json()["message"] == "Add a passkey in the console to make changes."
    assert states(visit.pk) == []


def test_an_ended_visit_is_closed_before_a_passkey_is_asked_for(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tenant = Tenant.objects.create(name="Visited workspace")
    client, visit = operator_in_visit(tenant)
    PasskeyDevice().seed(visit.user, "Console key")
    monkeypatch.setattr(timezone, "now", lambda: visit.ends_at)

    response = switch_editing(client, visit, True)
    assert (response.status_code, response.json()["code"]) == (403, "support_ended")
    visit.refresh_from_db()
    assert visit.closing == SupportClosing.EXPIRED
    assert states(visit.pk) == []


def test_editing_belongs_to_its_session_and_visit_and_starts_off_in_a_new_visit(
    lines: Callable[[], list[dict[str, Any]]],
) -> None:
    tenant = Tenant.objects.create(name="Visited workspace")
    client, visit = operator_in_visit(tenant)
    confirm_with_passkey(client, visit.user)
    other = operator_session(visit.user)
    confirm_with_passkey(other, visit.user)
    response = other.post(
        EDITING,
        {"editing": True},
        content_type="application/json",
        headers=support_headers(other, visit),
    )
    assert (response.status_code, response.json()["code"]) == (403, "support_ended")
    unnamed = client.post(EDITING, {"editing": True}, content_type="application/json")
    assert (unnamed.status_code, unnamed.json()["code"]) == (403, "support_ended")
    assert states(visit.pk) == []

    assert switch_editing(client, visit, True).status_code == 200
    left = client.post(
        "/api/session/support/end/",
        {},
        content_type="application/json",
        headers=support_headers(client, visit),
    )
    assert left.status_code == 204
    late = switch_editing(client, visit, False)
    assert (late.status_code, late.json()["code"]) == (403, "support_ended")
    assert client.post(open_path(tenant), {"reason": "Ticket 13"}).status_code == 303
    current = visits().objects.get(user=visit.user, closed_at__isnull=True)
    assert current.pk != visit.pk
    assert editing(client) is False
    assert states(current.pk) == []
    assert [line["reason"] for line in lines()] == ["on"]
    assert not OutboundMail.objects.exists()
    assert not Membership.objects.exists()


@pytest.mark.parametrize(
    "body", [{}, {"editing": "yes"}, {"editing": 1}, {"editing": True, "extra": 1}]
)
def test_the_switch_takes_one_yes_or_no(body: dict[str, Any]) -> None:
    tenant = Tenant.objects.create(name="Visited workspace")
    client, visit = operator_in_visit(tenant)
    confirm_with_passkey(client, visit.user)
    response = client.post(
        EDITING, body, content_type="application/json", headers=support_headers(client, visit)
    )
    assert (response.status_code, response.json()["code"]) == (400, "invalid_request")
    assert states(visit.pk) == []
