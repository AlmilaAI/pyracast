from typing import Any

import pytest
from allauth.mfa.models import Authenticator
from allauth.mfa.webauthn.internal.auth import STATE_SESSION_KEY
from django.contrib.auth.models import User
from django.core.exceptions import PermissionDenied
from django.http import HttpRequest
from django.test import Client, override_settings
from fido2.webauthn import AuthenticatorData, CollectedClientData

from pyracast.accounts.mfa import MFAAdapter
from pyracast.accounts.models import Membership, Tenant, WorkspaceRole
from pyracast.accounts.passkey_views import AUTOFILL_STATE
from tests.support.account_sessions import (
    account,
    browser,
    capture_security_events,
    session_user,
    signed_in,
)
from tests.support.auth_lifecycle import AUTH, PASSWORD, submit
from tests.support.passkeys import (
    CONFIRM,
    LOGIN,
    MANAGE,
    SECOND,
    PasskeyDevice,
    assert_only_passkey_failure,
    capture_mfa_failure_signals,
    receive_mfa_failure_signals,
)
from tests.support.step_up import proofs

pytestmark = pytest.mark.django_db(transaction=True, databases=["default", "auth_cache"])


def remove(client: Client, key_id: int) -> Any:
    token = client.get("/api/session/").json()["csrf_token"]
    return client.delete(
        AUTH + MANAGE,
        {"authenticators": [key_id]},
        content_type="application/json",
        HTTP_X_CSRFTOKEN=token,
    )


def test_discoverable_sign_in_second_factor_step_up_and_revocation() -> None:
    user = account("owner")
    other_session = signed_in(user)
    enrolling = signed_in(user, reauthenticated=True)
    device = PasskeyDevice()
    added = device.enroll(enrolling)
    assert added.status_code == 200
    assert len(added.json()["meta"]["recovery_codes"]) == 10
    assert session_user(other_session) is None
    key_id = added.json()["data"]["id"]
    assert enrolling.get(AUTH + MANAGE).status_code == 401
    assert device.verify(enrolling, CONFIRM).status_code == 200
    second_key = PasskeyDevice().enroll(enrolling)
    assert second_key.status_code == 200
    assert "recovery_codes" not in second_key.json().get("meta", {})

    customer = browser()
    assert device.verify(customer, LOGIN).status_code == 200
    assert session_user(customer) == user.pk
    workspace = Tenant.objects.create(name="My workspace")
    Membership.objects.create(user=user, tenant=workspace, role=WorkspaceRole.ADMIN)
    other = Tenant.objects.create(name="Another customer")
    assert customer.get(f"/api/tenants/{workspace.pk}/members/").status_code == 200
    assert customer.get(f"/api/tenants/{other.pk}/members/").status_code == 403
    assert customer.get(AUTH + LOGIN).status_code == 409
    assert remove(customer, key_id).status_code == 401
    assert device.verify(customer, CONFIRM).status_code == 200

    password_login = browser()
    pending = submit(password_login, "auth/login", {"email": user.email, "password": PASSWORD})
    assert pending.status_code == 401
    assert password_login.get(AUTH + LOGIN).status_code == 409
    assert device.verify(password_login, SECOND).status_code == 200
    assert session_user(password_login) == user.pk
    assert remove(customer, key_id).status_code == 200
    assert session_user(password_login) is None
    assert device.verify(browser(), LOGIN).status_code == 400


def test_passkeys_require_fresh_proof_and_verified_customer_and_never_open_console() -> None:
    user = account("customer")
    client = signed_in(user)
    assert client.get(AUTH + MANAGE).status_code == 401
    assert submit(client, "auth/reauthenticate", {"password": PASSWORD}).status_code == 200
    device = PasskeyDevice()
    enrolled = device.enroll(client)
    assert enrolled.status_code == 200
    assert not client.get("/api/session/").json()["user"]["can_admin"]

    passkey_session = browser()
    assert device.verify(passkey_session, LOGIN).status_code == 200
    recovered = browser()
    assert (
        submit(recovered, "auth/login", {"email": user.email, "password": PASSWORD}).status_code
        == 401
    )
    recovery_code = enrolled.json()["meta"]["recovery_codes"][0]
    assert submit(recovered, "auth/2fa/authenticate", {"code": recovery_code}).status_code == 200
    assert session_user(recovered) == user.pk
    assert not passkey_session.get("/api/session/").json()["user"]["can_admin"]
    assert not recovered.get("/api/session/").json()["user"]["can_admin"]

    unverified = account("unverified", verified=False)
    client.force_login(unverified)
    assert client.get(AUTH + MANAGE).status_code == 403
    assert not Authenticator.objects.filter(user=unverified).exists()


def test_customer_registration_without_an_open_challenge_leaves_authenticators_unchanged(
    caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    user = account("customer")
    client = signed_in(user, reauthenticated=True)
    token = client.get("/api/session/").json()["csrf_token"]
    events = capture_security_events(caplog, monkeypatch)
    before = len(events())
    refused = client.post(
        AUTH + MANAGE, {}, content_type="application/json", HTTP_X_CSRFTOKEN=token
    )
    assert events()[before:] == []
    assert refused.status_code == 409
    assert not Authenticator.objects.filter(user=user).exists()
    assert PasskeyDevice().enroll(client).status_code == 200


def test_autofill_and_explicit_login_challenges_are_independent_and_single_use() -> None:
    user = account("autofill")
    device = PasskeyDevice()
    assert device.enroll(signed_in(user, reauthenticated=True)).status_code == 200
    client = browser()

    def options(path: str) -> Any:
        return client.get(AUTH + path).json()["data"]["request_options"]["publicKey"]

    def answer(options: dict[str, Any]) -> Any:
        return submit(
            client,
            f"{LOGIN}?autofill={options['challenge']}",
            {"credential": device.assertion(options)},
        )

    explicit = options(LOGIN)
    previous = options(f"{LOGIN}?autofill")
    current = options(f"{LOGIN}?autofill")
    assert answer(previous).status_code == 409
    assert submit(client, f"{LOGIN}?autofill={current['challenge']}", {}).status_code == 400
    assert answer(current).status_code == 409
    assert submit(client, LOGIN, {"credential": device.assertion(explicit)}).status_code == 200
    assert session_user(client) == user.pk

    client = browser()
    expired = options(f"{LOGIN}?autofill")
    state = client.session
    state[AUTOFILL_STATE]["expires"] = 0
    state.save()
    assert answer(expired).status_code == 409
    current = options(f"{LOGIN}?autofill")
    options(LOGIN)
    assert answer(current).status_code == 200
    assert session_user(client) == user.pk
    assert answer(current).status_code == 409

    client = browser()
    stale = options(f"{LOGIN}?autofill")
    assert (
        submit(client, "auth/login", {"email": user.email, "password": PASSWORD}).status_code == 401
    )
    second = options(SECOND)
    assert client.get(AUTH + LOGIN + "?autofill").status_code == 409
    assert answer(stale).status_code == 409
    assert submit(client, SECOND, {"credential": device.assertion(second)}).status_code == 200


def test_pending_password_reset_blocks_passkey_autofill() -> None:
    user = account("reset")
    client = browser()
    assert submit(client, "auth/password/request", {"email": user.email}).status_code == 401
    assert client.get(AUTH + LOGIN + "?autofill").status_code == 409


def test_anonymous_options_are_scoped_to_the_public_origin_and_attempt() -> None:
    client = browser()
    with override_settings(PYRACAST_PUBLIC_ORIGIN=""), pytest.raises(PermissionDenied):
        MFAAdapter().get_public_key_credential_rp_entity()
    for path in (MANAGE, SECOND, CONFIRM):
        assert client.get(AUTH + path).status_code == 401
    for path in (LOGIN, SECOND, CONFIRM, MANAGE):
        refused = client.options(AUTH + path)
        assert refused.status_code == 405
        assert refused["Allow"] == ("GET, POST, DELETE" if path == MANAGE else "GET, POST")
    options = client.get(AUTH + LOGIN).json()["data"]["request_options"]["publicKey"]
    assert options["rpId"] == "testserver"
    assert options.get("allowCredentials", []) == []
    assert client.post(AUTH + LOGIN, {}, content_type="application/json").status_code == 403
    assert submit(client, LOGIN, {"credential": {"response": {}}}).status_code == 400
    assert submit(client, LOGIN, {}).status_code == 409
    client.get(AUTH + LOGIN)
    state = client.session
    state[STATE_SESSION_KEY]["expires"] = 0
    state.save()
    assert submit(client, LOGIN, {}).status_code == 409
    client.get(AUTH + LOGIN)
    other_origin = CollectedClientData.create(
        "webauthn.get", options["challenge"], "https://other.test"
    )
    response = submit(
        client, LOGIN, {"credential": {"response": {"clientDataJSON": other_origin.b64}}}
    )
    assert response.status_code == 400
    assert [error["code"] for error in response.json()["errors"]] == ["incorrect_code"]
    assert session_user(client) is None


def second_factor_attempt(user: User) -> tuple[Client, dict[str, Any]]:
    client = browser()
    pending = submit(client, "auth/login", {"email": user.email, "password": PASSWORD})
    assert pending.status_code == 401
    [flow] = [flow for flow in pending.json()["data"]["flows"] if flow.get("is_pending")]
    assert flow["types"] == ["webauthn"]
    options = client.get(AUTH + SECOND)
    assert options.status_code == 200
    return client, dict(options.json()["data"]["request_options"]["publicKey"])


def test_a_refused_known_second_factor_emits_the_persisted_authenticator(
    caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    user = account("customer")
    PasskeyDevice().seed(user, "Other key")
    device = PasskeyDevice()
    attempted_key = device.seed(user, "Attempted key")
    client, options = second_factor_attempt(user)
    answer = device.assertion(options, flags=AuthenticatorData.FLAG.UP)
    received: list[tuple[User, Authenticator]] = []

    def receive(
        sender: object,
        *,
        request: HttpRequest,
        user: User,
        authenticator: Authenticator,
        reauthentication: bool,
        **_arguments: object,
    ) -> None:
        assert sender is Authenticator
        assert (request.method, request.path) == ("POST", AUTH + SECOND)
        assert reauthentication is False
        received.append((user, authenticator))

    events = capture_security_events(caplog, monkeypatch)
    with receive_mfa_failure_signals(receive):
        refused = submit(client, SECOND, {"credential": answer})

    assert refused.status_code == 400
    assert [error["code"] for error in refused.json()["errors"]] == ["incorrect_code"]
    [(actor, factor)] = received
    assert actor == user
    assert isinstance(factor, Authenticator)
    persisted = Authenticator.objects.get(pk=factor.pk, user=user, type=Authenticator.Type.WEBAUTHN)
    assert persisted.pk == attempted_key.pk
    assert persisted.last_used_at is None
    assert_only_passkey_failure(events(), user.pk)
    assert session_user(client) is None
    assert proofs(client) == []


def test_anonymous_passkey_refusal_has_no_identified_factor_or_account(
    caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    user = account("customer")
    device = PasskeyDevice()
    device.seed(user, "Customer key")
    client = browser()
    options = client.get(AUTH + LOGIN)
    assert options.status_code == 200
    answer = device.assertion(
        options.json()["data"]["request_options"]["publicKey"], flags=AuthenticatorData.FLAG.UP
    )
    events = capture_security_events(caplog, monkeypatch)
    with capture_mfa_failure_signals() as signals:
        refused = submit(client, LOGIN, {"credential": answer})

    assert refused.status_code == 400
    assert [error["code"] for error in refused.json()["errors"]] == ["incorrect_code"]
    assert_only_passkey_failure(events(), None)
    assert session_user(client) is None
    assert proofs(client) == []
    assert signals == []


@pytest.mark.parametrize("answer_kind", ["malformed", "foreign", "unknown"])
def test_second_factor_refusal_without_a_matching_key_audits_the_stage_account(
    answer_kind: str, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    user = account("customer")
    PasskeyDevice().seed(user, "Customer key")
    client, options = second_factor_attempt(user)
    device = PasskeyDevice()
    if answer_kind == "foreign":
        device.seed(account("other-customer"), "Other customer's key")
    token = client.get("/api/session/").json()["csrf_token"]
    body: str | dict[str, Any] = (
        "{" if answer_kind == "malformed" else {"credential": device.assertion(options)}
    )
    events = capture_security_events(caplog, monkeypatch)
    with capture_mfa_failure_signals() as signals:
        refused = client.post(
            AUTH + SECOND, body, content_type="application/json", HTTP_X_CSRFTOKEN=token
        )

    assert refused.status_code == 400
    if answer_kind != "malformed":
        assert [error["code"] for error in refused.json()["errors"]] == ["incorrect_code"]
    assert_only_passkey_failure(events(), user.pk)
    assert session_user(client) is None
    assert proofs(client) == []
    assert signals == []


def test_a_malformed_second_factor_answer_without_a_challenge_audits_the_stage_account_once(
    caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    user = account("customer")
    PasskeyDevice().seed(user, "Customer key")
    client = browser()
    pending = submit(client, "auth/login", {"email": user.email, "password": PASSWORD})
    assert pending.status_code == 401
    token = client.get("/api/session/").json()["csrf_token"]
    events = capture_security_events(caplog, monkeypatch)
    with capture_mfa_failure_signals() as signals:
        refused = client.post(
            AUTH + SECOND, "{", content_type="application/json", HTTP_X_CSRFTOKEN=token
        )

    assert refused.status_code == 409
    assert_only_passkey_failure(events(), user.pk)
    assert signals == []
    assert session_user(client) is None
    assert proofs(client) == []
