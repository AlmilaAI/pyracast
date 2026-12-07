import json
import time
from collections.abc import Callable
from datetime import timedelta
from typing import Any

import pytest
from allauth.account.internal.flows.email_verification_by_code import (
    EMAIL_VERIFICATION_CODE_SESSION_KEY,
)
from allauth.account.models import EmailAddress
from allauth.core.internal import ratelimit
from allauth.mfa.models import Authenticator
from allauth.mfa.webauthn.internal.auth import STATE_SESSION_KEY
from allauth.usersessions.models import UserSession
from django.conf import settings
from django.contrib.auth.models import User
from django.contrib.sessions.models import Session
from django.core.exceptions import ImproperlyConfigured
from django.http import HttpRequest, HttpResponse
from django.test import Client, RequestFactory, override_settings
from django.urls import reverse
from django.utils import timezone

from pyracast import settings as production
from pyracast.accounts import middleware as account_middleware
from pyracast.accounts import passkey_ceremony, passkey_views, security
from pyracast.accounts.models import OutboundMail
from pyracast.accounts.session_cookie import SessionCookie, SessionStore
from tests.support.account_sessions import (
    account,
    arrive,
    browser,
    capture_security_events,
    carrying_key,
    lasting_session_cookie,
    moment,
    session_cookie,
    session_key,
    session_user,
    signed_in,
    totp_clock,
    with_totp,
)
from tests.support.auth_lifecycle import AUTH, PASSWORD, mailed_code, submit, totp_code
from tests.support.concurrency import paused_in
from tests.support.passkeys import CONFIRM, LOGIN, PasskeyDevice
from tests.support.step_up import proofs

pytestmark = pytest.mark.django_db(transaction=True, databases=["default", "auth_cache"])


# tests/settings.py pins PYRACAST_DEBUG=0 before importing pyracast.settings, so this module holds
# the production cookie configuration that the test overlay replaces.
@override_settings(
    SESSION_COOKIE_NAME=production.SESSION_COOKIE_NAME,
    CSRF_COOKIE_NAME=production.CSRF_COOKIE_NAME,
    SESSION_COOKIE_SECURE=production.SESSION_COOKIE_SECURE,
    CSRF_COOKIE_SECURE=production.CSRF_COOKIE_SECURE,
    CSRF_TRUSTED_ORIGINS=["https://testserver"],
)
def test_production_cookie_attributes_satisfy_the_host_prefix() -> None:
    assert production.DEBUG is False
    assert production.SESSION_COOKIE_NAME == "__Host-pyracast-sessionid"
    assert production.CSRF_COOKIE_NAME == "__Host-pyracast-csrftoken"
    user = User.objects.create_user(
        username="member", email="member@example.com", password=PASSWORD
    )
    EmailAddress.objects.create(user=user, email=user.email, primary=True, verified=True)
    client = Client(enforce_csrf_checks=True)

    session = client.get("/api/session/", secure=True)
    token = session.json()["csrf_token"]
    login = client.post(
        "/api/auth/browser/v1/auth/login",
        {"email": user.email, "password": PASSWORD},
        content_type="application/json",
        secure=True,
        headers={"X-CSRFToken": token, "Origin": "https://testserver"},
    )

    assert login.status_code == 200
    cookies = [
        session.cookies[production.CSRF_COOKIE_NAME],
        login.cookies[production.SESSION_COOKIE_NAME],
    ]
    for cookie in cookies:
        header = cookie.OutputString()
        assert cookie["secure"] is True
        assert cookie["path"] == "/"
        assert cookie["domain"] == ""
        assert "; Secure" in header
        assert "Path=/" in header
        assert "Domain" not in header


@override_settings(SESSION_ENGINE="django.contrib.sessions.backends.db")
def test_the_session_cookie_middleware_refuses_a_foreign_session_engine() -> None:
    with pytest.raises(ImproperlyConfigured, match="SESSION_ENGINE must be"):
        SessionCookie(lambda request: HttpResponse())


def carrying(key: str) -> tuple[Client, str]:
    client = browser()
    client.cookies[settings.SESSION_COOKIE_NAME] = key
    return client, client.get("/api/session/").json()["csrf_token"]


def test_an_activity_refresh_saves_the_session_without_sending_its_cookie(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = signed_in(account("owner"))
    later = time.time() + 61
    monkeypatch.setattr(account_middleware, "time", moment(later))

    response = client.get("/api/session/")

    assert response.status_code == 200
    assert session_cookie(response) is None
    assert client.session["last_activity_at"] == later


def test_a_request_that_starts_a_step_saves_the_session_without_sending_its_cookie() -> None:
    client = signed_in(account("owner"), reauthenticated=True)

    response = submit(client, "account/email", {"email": "changed@example.com"})

    assert response.status_code == 200
    assert session_cookie(response) is None
    assert EMAIL_VERIFICATION_CODE_SESSION_KEY in client.session


def test_a_created_or_rotated_session_key_lasts_for_what_is_left_of_ninety_days() -> None:
    user = account("owner")
    client = browser()
    ninety_days = 90 * 24 * 60 * 60
    ten_days = 10 * 24 * 60 * 60

    signing_in = submit(client, "auth/login", {"email": user.email, "password": PASSWORD})
    created = session_key(client)
    session = client.session
    session["authenticated_at"] -= ten_days
    session.set_expiry(session.get_expiry_date() - timedelta(seconds=ten_days))
    session.save()
    rotating = submit(client, "auth/reauthenticate", {"password": PASSWORD})

    created_value, created_age = lasting_session_cookie(signing_in)
    rotated_value, rotated_age = lasting_session_cookie(rotating)
    assert created_value == created != rotated_value == session_key(client)
    assert ninety_days - 2 <= created_age <= ninety_days
    assert ninety_days - ten_days - 2 <= rotated_age <= ninety_days - ten_days


def test_a_platform_administrator_session_key_lasts_for_what_is_left_of_ninety_days(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    user = account("operator")
    User.objects.filter(pk=user.pk).update(is_staff=True, is_superuser=True)
    secret = with_totp(user)
    now = time.time()
    totp_clock(monkeypatch, now)
    client = browser()

    assert (
        submit(client, "auth/login", {"email": user.email, "password": PASSWORD}).status_code == 401
    )
    signing_in = submit(client, "auth/2fa/authenticate", {"code": totp_code(secret, now)})

    ninety_days = 90 * 24 * 60 * 60
    key, lifetime = lasting_session_cookie(signing_in)
    assert signing_in.status_code == 200
    assert key == session_key(client)
    assert ninety_days - 2 <= lifetime <= ninety_days


def end_by_sign_out(client: Client, monkeypatch: pytest.MonkeyPatch) -> Any:
    token = client.get("/api/session/").json()["csrf_token"]
    return client.delete(AUTH + "auth/session", HTTP_X_CSRFTOKEN=token)


def end_by_password_change(client: Client, monkeypatch: pytest.MonkeyPatch) -> Any:
    change = {"current_password": PASSWORD, "new_password": PASSWORD + "changed"}
    return submit(client, "account/password/change", change)


@pytest.mark.parametrize("end", [end_by_sign_out, end_by_password_change])
def test_a_request_that_ends_its_session_deletes_the_cookie(
    end: Callable[[Client, pytest.MonkeyPatch], Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    client = signed_in(account("owner"))
    key = session_key(client)

    response = end(client, monkeypatch)

    assert session_cookie(response) == ("", 0, "Thu, 01 Jan 1970 00:00:00 GMT")
    assert not Session.objects.filter(session_key=key).exists()


LAPSES = pytest.mark.parametrize(
    "seconds",
    [settings.PYRACAST_SESSION_IDLE_SECONDS, settings.PYRACAST_SESSION_ABSOLUTE_SECONDS],
    ids=["idle", "absolute"],
)


def after_lapse(client: Client, seconds: int, monkeypatch: pytest.MonkeyPatch) -> Any:
    with monkeypatch.context() as later:
        later.setattr(account_middleware, "time", moment(time.time() + seconds))
        return client.get("/api/tenants/")


@LAPSES
def test_a_request_that_finds_its_session_expired_ends_it_and_leaves_the_cookie(
    seconds: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = signed_in(account("owner"))
    key = session_key(client)

    response = after_lapse(client, seconds, monkeypatch)

    assert (response.status_code, response.json()["code"]) == (401, "not_authenticated")
    assert session_cookie(response) is None
    assert not Session.objects.filter(session_key=key).exists()
    assert session_user(client) is None


@LAPSES
def test_a_late_expiry_answer_keeps_the_session_signed_in_after_it(
    seconds: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    user = account("owner")
    client = signed_in(user)
    old = session_key(client)
    background = browser()
    background.cookies[settings.SESSION_COOKIE_NAME] = old

    expiry = after_lapse(background, seconds, monkeypatch)
    signing_in = submit(client, "auth/login", {"email": user.email, "password": PASSWORD})
    assert (expiry.status_code, expiry.json()["code"]) == (401, "not_authenticated")
    assert signing_in.status_code == 200
    jar = browser()
    jar.cookies[settings.SESSION_COOKIE_NAME] = old

    arrive(jar, signing_in, expiry)

    assert session_key(jar) == session_key(client) != old
    assert session_user(jar) == user.pk
    assert not Session.objects.filter(session_key=old).exists()


def test_a_late_activity_answer_of_a_sessions_last_second_keeps_a_newer_sign_in(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    user = account("owner")
    old = session_key(signed_in(user))
    stale, _ = carrying(old)
    session = SessionStore(old)
    ends = timezone.now() + timedelta(hours=1)
    session.set_expiry(ends)
    session.save()
    monkeypatch.setattr(account_middleware, "time", moment(time.time() + 61))

    with monkeypatch.context() as clock:
        clock.setattr(timezone, "now", lambda: ends - timedelta(milliseconds=500))
        late = stale.get("/api/tenants/")
    newer = browser()
    signing_in = submit(newer, "auth/login", {"email": user.email, "password": PASSWORD})
    assert late.status_code == 200
    assert signing_in.status_code == 200
    jar = browser()
    jar.cookies[settings.SESSION_COOKIE_NAME] = old

    arrive(jar, signing_in, late)

    assert session_key(jar) == session_key(newer) != old
    assert session_user(jar) == user.pk


def test_a_confirmation_answered_after_its_sessions_end_sends_no_session_cookie(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = signed_in(account("owner"))
    session = client.session
    ends = timezone.now() + timedelta(hours=1)
    session.set_expiry(ends)
    session.save()
    clock = [ends - timedelta(milliseconds=500)]
    monkeypatch.setattr(timezone, "now", lambda: clock[0])
    rotate = SessionStore.cycle_key

    def rotate_before_the_end(store: SessionStore) -> None:
        rotate(store)
        clock[0] = ends + timedelta(milliseconds=500)

    monkeypatch.setattr(SessionStore, "cycle_key", rotate_before_the_end)

    confirmation = submit(client, "auth/reauthenticate", {"password": PASSWORD})

    assert confirmation.status_code == 200
    assert session_cookie(confirmation) is None


def test_a_new_session_that_has_already_ended_sends_no_cookie() -> None:
    def start_an_ended_session(request: HttpRequest) -> HttpResponse:
        request.session["step"] = "started"
        request.session.set_expiry(timezone.now() - timedelta(seconds=1))
        return HttpResponse()

    response = SessionCookie(start_an_ended_session)(RequestFactory().get("/"))

    assert session_cookie(response) is None


def read_session(client: Client, token: str) -> Any:
    return client.get("/api/session/")


def read_workspaces(client: Client, token: str) -> Any:
    return client.get("/api/tenants/")


def sign_out(client: Client, token: str) -> Any:
    return client.delete(AUTH + "auth/session", HTTP_X_CSRFTOKEN=token)


@pytest.mark.parametrize(
    ("request_", "expected"),
    [
        (read_session, (200, None)),
        (read_workspaces, (401, "not_authenticated")),
        (sign_out, (401, "not_authenticated")),
    ],
)
def test_a_request_whose_session_no_longer_exists_leaves_the_cookie_alone(
    request_: Callable[[Client, str], Any], expected: tuple[int, str | None]
) -> None:
    user = account("owner")
    client = signed_in(user)
    stale, token = carrying(session_key(client))
    assert submit(client, "auth/reauthenticate", {"password": PASSWORD}).status_code == 200

    response = request_(stale, token)

    body = response.json()
    assert (response.status_code, body.get("code")) == expected
    assert body.get("user") is None
    assert session_cookie(response) is None
    assert session_user(client) == user.pk


@pytest.mark.parametrize("order", ["processed before", "processed after"])
def test_a_late_answer_around_a_reauthentication_keeps_the_rotated_session(
    order: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    user = account("owner")
    client = signed_in(user)
    old = session_key(client)
    stale, _ = carrying(old)

    def reauthenticate() -> Any:
        return submit(client, "auth/reauthenticate", {"password": PASSWORD})

    if order == "processed before":
        # The background read records its activity, so it saves the session it carries.
        monkeypatch.setattr(account_middleware, "time", moment(time.time() + 61))
        late = stale.get("/api/tenants/")
        rotation = reauthenticate()
        assert late.status_code == 200
    else:
        rotation = reauthenticate()
        late = stale.get("/api/tenants/")
        assert (late.status_code, late.json()["code"]) == (401, "not_authenticated")
    assert rotation.status_code == 200
    jar = browser()
    jar.cookies[settings.SESSION_COOKIE_NAME] = old

    arrive(jar, rotation, late)

    assert session_key(jar) == session_key(client) != old
    assert session_user(jar) == user.pk
    assert not Session.objects.filter(session_key=old).exists()


@pytest.mark.parametrize("order", ["processed before", "processed after"])
def test_a_late_answer_around_a_sign_in_keeps_the_signed_in_session(
    order: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    user = account("owner", verified=False)
    client = browser()
    credentials = {"email": user.email, "password": PASSWORD}
    assert submit(client, "auth/login", credentials).status_code == 401
    old = session_key(client)
    stale, token = carrying(old)
    monkeypatch.setattr(ratelimit, "time", moment(time.time() + 61))

    def resend() -> Any:
        return stale.post(
            AUTH + "auth/email/verify/resend",
            {},
            content_type="application/json",
            HTTP_X_CSRFTOKEN=token,
        )

    def verify() -> Any:
        return submit(client, "auth/email/verify", {"key": mailed_code()})

    if order == "processed before":
        late = resend()
        signing_in = verify()
        assert late.status_code == 200
    else:
        signing_in = verify()
        late = resend()
        assert (late.status_code, late.json()["code"]) == (409, "conflict")
    assert signing_in.status_code == 200
    jar = browser()
    jar.cookies[settings.SESSION_COOKIE_NAME] = old

    arrive(jar, signing_in, late)

    assert session_key(jar) == session_key(client) != old
    assert session_user(jar) == user.pk
    assert not Session.objects.filter(session_key=old).exists()


@pytest.fixture
def operator_account() -> User:
    user = account("operator")
    user.is_staff = user.is_superuser = True
    user.save(update_fields=["is_staff", "is_superuser"])
    return user


@pytest.fixture
def passkey_sign_in(operator_account: User) -> tuple[Client, User, PasskeyDevice]:
    device = PasskeyDevice()
    device.seed(operator_account, "Laptop")
    client = browser()
    assert device.verify(client, LOGIN).status_code == 200
    return client, operator_account, device


def confirmation_options(response: Any) -> dict[str, Any]:
    assert response.status_code == 200
    return dict(response.json()["data"]["request_options"]["publicKey"])


@pytest.mark.parametrize("latest_first", [False, True], ids=["in-order", "out-of-order"])
def test_passkey_options_keep_the_current_challenge_in_either_delivery_order(
    latest_first: bool,
    passkey_sign_in: tuple[Client, User, PasskeyDevice],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, user, _ = passkey_sign_in
    key = session_key(client)

    def request_options() -> Any:
        return carrying_key(key).get(AUTH + CONFIRM)

    earlier, latest = paused_in(
        monkeypatch,
        passkey_views,
        "bind_ceremony",
        request_options,
        request_options,
        after=True,
        require_blocking=True,
    )
    challenge = confirmation_options(latest)["challenge"]
    assert confirmation_options(earlier)["challenge"] != challenge
    assert session_cookie(earlier) is session_cookie(latest) is None

    replies = (latest, earlier) if latest_first else (earlier, latest)
    for reply in replies:
        arrive(client, reply)
        assert session_key(client) == key
        assert client.session[STATE_SESSION_KEY]["challenge"] == challenge

    assert session_user(client) == user.pk
    assert proofs(client) == []
    assert list(UserSession.objects.filter(user=user).values_list("session_key", flat=True)) == [
        key
    ]


@pytest.mark.parametrize("following", ["confirmation", "sign-in"])
def test_a_delayed_passkey_options_reply_keeps_the_new_session(
    following: str,
    passkey_sign_in: tuple[Client, User, PasskeyDevice],
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, user, device = passkey_sign_in
    peer = browser()
    assert device.verify(peer, LOGIN).status_code == 200
    peer_key = session_key(peer)
    events = capture_security_events(caplog, monkeypatch)
    old = session_key(client)
    late = carrying_key(old).get(AUTH + CONFIRM)
    assert late.status_code == 200
    assert session_cookie(late) is None

    if following == "confirmation":
        active = client
        assert device.verify(active, CONFIRM).status_code == 200
        first_rotation = session_key(active)
        assert first_rotation != old
        completed = device.verify(active, CONFIRM)
        assert not Session.objects.filter(session_key__in=[old, first_rotation]).exists()
    else:
        active = browser()
        completed = device.verify(active, LOGIN)
    assert completed.status_code == 200
    current = session_key(active)
    assert current != old
    observed = active.get("/api/session/").json()
    current_device = UserSession.objects.get(user=user, session_key=current)

    jar = carrying_key(old)
    arrive(jar, completed, late)

    assert session_key(jar) == current
    after = jar.get("/api/session/").json()
    assert int(after["user"]["id"]) == user.pk
    assert (after["session_tag"], after["expires_at"]) == (
        observed["session_tag"],
        observed["expires_at"],
    )
    assert UserSession.objects.get(user=user, session_key=current).pk == current_device.pk
    assert STATE_SESSION_KEY not in jar.session
    assert len(proofs(jar)) == (2 if following == "confirmation" else 0)
    assert UserSession.objects.filter(user=user, session_key=peer_key).exists()
    assert session_user(peer) == user.pk
    assert not [event for event in events() if event["event"] == "sessions_revoked"]


def test_an_expired_passkey_challenge_leaves_the_login_available_for_fresh_options(
    passkey_sign_in: tuple[Client, User, PasskeyDevice], monkeypatch: pytest.MonkeyPatch
) -> None:
    client, user, device = passkey_sign_in
    key = session_key(client)
    now = time.time()
    monkeypatch.setattr(passkey_ceremony, "time", moment(now))
    options = confirmation_options(client.get(AUTH + CONFIRM))
    monkeypatch.setattr(passkey_ceremony, "time", moment(now + 300))

    refused = submit(client, CONFIRM, {"credential": device.assertion(options)})

    assert refused.status_code == 409
    assert session_cookie(refused) is None
    assert STATE_SESSION_KEY not in client.session
    assert proofs(client) == []
    assert session_key(client) == key
    assert session_user(client) == user.pk
    assert UserSession.objects.filter(user=user, session_key=key).exists()
    fresh = confirmation_options(client.get(AUTH + CONFIRM))
    assert fresh["challenge"] != options["challenge"]


@pytest.mark.parametrize(
    "lost", ["creation-options", "verification-options", "verification-answer"]
)
def test_an_abandoned_enrollment_keeps_the_bridge_and_existing_session(
    lost: str,
    operator_account: User,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    user = operator_account
    secret = with_totp(user)
    now = time.time()
    totp_clock(monkeypatch, now)
    client = browser()
    credentials = {"email": user.email, "password": PASSWORD}
    assert submit(client, "auth/login", credentials).status_code == 401
    assert (
        submit(client, "auth/2fa/authenticate", {"code": totp_code(secret, now)}).status_code == 200
    )
    totp_clock(monkeypatch, now + 30)
    add = reverse("admin:workspace_passkey_new")
    confirm = reverse("admin:workspace_confirm")
    token = client.get("/api/session/").json()["csrf_token"]
    confirmed = client.post(
        confirm, {"code": totp_code(secret, now + 30), "next": add}, HTTP_X_CSRFTOKEN=token
    )
    assert (confirmed.status_code, confirmed["Location"]) == (302, add)
    key = session_key(client)
    session = client.session
    timed_markers = {name: session[name] for name in ("authenticated_at", "last_activity_at")}
    monkeypatch.setattr(account_middleware, "time", moment(timed_markers["last_activity_at"] + 1))
    expiry = Session.objects.get(session_key=key).expire_date
    current_proofs = proofs(client)
    assert len(current_proofs) == 1
    factors = list(Authenticator.objects.filter(user=user).values_list("pk", "type"))
    assert [kind for _, kind in factors] == [Authenticator.Type.TOTP]
    notices = OutboundMail.objects.count()
    device = UserSession.objects.get(user=user, session_key=key)

    network = carrying_key(key)
    events = capture_security_events(caplog, monkeypatch)
    before = len(events())
    creation = network.get(add)
    assert creation.status_code == 200
    assert session_cookie(creation) is None
    destination = add
    if lost != "creation-options":
        candidate = PasskeyDevice()
        assert creation.context is not None
        options = json.loads(creation.context["options"])["publicKey"]
        token = network.get("/api/session/").json()["csrf_token"]
        staged = network.post(
            add,
            {"name": "Spare key", "credential": candidate.registration(options)},
            content_type="application/json",
            HTTP_X_CSRFTOKEN=token,
        )
        assert staged.status_code == 200
        assert session_cookie(staged) is None
        if lost == "verification-answer":
            verification = staged.json()["options"]["publicKey"]
            assert client.session[STATE_SESSION_KEY]["challenge"] == verification["challenge"]
            candidate.assertion(verification)
            destination = reverse("admin:workspace_passkeys")

    for reading in (network, client):
        page = reading.get(destination)
        assert page.status_code == 200
        assert session_cookie(page) is None
    assert events()[before:] == []

    assert session_key(client) == key
    assert session_user(client) == user.pk
    assert {name: client.session[name] for name in timed_markers} == timed_markers
    assert Session.objects.get(session_key=key).expire_date == expiry
    assert UserSession.objects.get(user=user, session_key=key).pk == device.pk
    assert list(Authenticator.objects.filter(user=user).values_list("pk", "type")) == factors
    assert OutboundMail.objects.count() == notices
    assert proofs(client) == current_proofs

    monkeypatch.setattr(security, "time", moment(current_proofs[0]["at"] + 300))
    assert client.get(add).status_code == 403
    assert session_user(client) == user.pk
