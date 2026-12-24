import re
import time
from collections.abc import Callable, Iterator
from types import SimpleNamespace
from typing import Any
from urllib.parse import parse_qs, urlsplit

import pytest
from allauth.account.models import EmailAddress
from allauth.mfa.models import Authenticator
from allauth.mfa.recovery_codes.internal.auth import RecoveryCodes
from allauth.mfa.totp.internal import auth as totp_auth
from allauth.mfa.totp.internal.auth import TOTP, generate_totp_secret
from django.conf import settings
from django.contrib.admin.models import LogEntry
from django.contrib.auth.models import User
from django.db import connection
from django.test import Client, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import URLPattern, URLResolver, reverse

from pyracast.accounts import middleware as account_middleware
from pyracast.accounts.console_proof import has_console_proof
from pyracast.accounts.models import Language, UserLanguagePreference
from pyracast.languages import LANGUAGE_COOKIE
from pyracast.notifications.models import NotificationSettings
from pyracast.platform_admin.site import site
from tests.support.account_sessions import (
    arrive,
    carrying_key,
    elsewhere,
    lasting_session_cookie,
    moment,
    session_cookie,
    session_key,
)
from tests.support.api import expired_admin, verified_admin
from tests.support.auth_lifecycle import PASSWORD, totp_code
from tests.support.passkeys import CONFIRM, PasskeyDevice
from tests.support.step_up import call, with_proof

pytestmark = pytest.mark.django_db
CONFIRMATION = "admin/workspace/confirm.html"
# Sign-out, confirm/ and the support entry check their own proof; passkey removal answers with
# its own page (test_operator_passkeys.py pins which passkey it then asks for).
UNGUARDED = {"logout", "workspace_confirm", "workspace_support_open"}
REMOVAL = "workspace_passkey_removal"
REMOVAL_PAGE = "admin/workspace/passkey_removal.html"
REDIRECTS = {"login"}
SAMPLES = {"app_label": "regions", "url": "unknown/"}
SESSION_TABLES = ('"django_session"', '"usersessions_usersession"')
BOUND = settings.PYRACAST_CONSOLE_PROOF_SECONDS
STALE = ["sign-in", "confirmation"]


def console_routes(
    patterns: list[URLPattern | URLResolver] | None = None, prefix: str = ""
) -> Iterator[tuple[str, str]]:
    for pattern in site.get_urls() if patterns is None else patterns:
        if isinstance(pattern, URLResolver):
            yield from console_routes(pattern.url_patterns, prefix + str(pattern.pattern))
        else:
            yield prefix + str(pattern.pattern), pattern.name or "catch_all"


ROUTES = sorted(console_routes())


def concrete(route: str) -> str:
    route = re.sub(r"\(\?P<(\w+)>[^)]*\)", lambda match: SAMPLES[match[1]], route)
    route = re.sub(r"<(?:\w+:)?\w+>", "1", route)
    return "/admin/" + route.replace("^", "").replace("$", "")


def refused(response: Any) -> bool:
    return response.status_code == 403 and CONFIRMATION in {
        template.name for template in response.templates
    }


def writes(queries: CaptureQueriesContext) -> list[str]:
    return [
        query["sql"]
        for query in queries.captured_queries
        if re.match(r"\s*(INSERT|UPDATE|DELETE)\b", query["sql"], re.IGNORECASE)
        and not any(table in query["sql"] for table in SESSION_TABLES)
    ]


def test_the_routes_that_need_no_confirmation_are_console_routes() -> None:
    assert {name for _route, name in ROUTES} >= UNGUARDED | REDIRECTS | {REMOVAL}


def stale_admin(evidence: str) -> tuple[Client, User]:
    return verified_admin(confirmed=evidence == "confirmation", proof_age=BOUND)


@pytest.mark.parametrize("evidence", STALE)
@pytest.mark.parametrize(("route", "name"), ROUTES, ids=[route for route, _ in ROUTES])
def test_a_console_write_with_an_expired_proof_is_refused_and_stores_nothing(
    route: str, name: str, evidence: str
) -> None:
    client, user = stale_admin(evidence)
    address = concrete(route)
    if name == REMOVAL:
        keys = [PasskeyDevice().seed(user, label) for label in ("Computer", "Phone")]
        address = reverse(f"admin:{REMOVAL}", args=[keys[0].pk])
    client.get("/admin/")

    with CaptureQueriesContext(connection) as queries:
        response = client.post(address, {"action": "approve", "language": "tr"})

    if name == REMOVAL:
        assert response.status_code == 403
        assert REMOVAL_PAGE in {template.name for template in response.templates}
        assert writes(queries) == []
        assert Authenticator.objects.filter(pk__in=[key.pk for key in keys]).count() == 2
    elif name in REDIRECTS:
        assert response.status_code == 302
        assert writes(queries) == []
    elif name in UNGUARDED:
        assert not refused(response)
    else:
        assert refused(response)
        assert writes(queries) == []


@pytest.mark.parametrize(
    "action", ["epias_connect", "epias_reconnect", "epias_retry", "epias_disconnect", "approve"]
)
def test_plant_review_actions_require_a_current_passkey_proof(action: str) -> None:
    client, user = expired_admin()
    key = PasskeyDevice().seed(user, "Console")
    with_proof(client, user, "mfa", age=BOUND, reauthenticated=True, type=key.type, id=key.pk)
    address = reverse("admin:workspace_plant", args=(1,))
    with CaptureQueriesContext(connection) as queries:
        response = client.post(address, {"action": action})
    assert refused(response)
    assert writes(queries) == []


@pytest.mark.parametrize("method", ["put", "patch", "delete"])
def test_every_unsafe_method_needs_a_current_proof(method: str) -> None:
    client, _ = expired_admin()

    assert refused(getattr(client, method)(reverse("admin:workspace_settings")))


@pytest.mark.django_db(databases=["default", "auth_cache"], transaction=True)
@pytest.mark.parametrize("evidence", STALE)
@pytest.mark.parametrize("factor", ["authenticator", "passkey"])
def test_a_refused_console_save_returns_to_the_stored_limit_without_replaying(
    evidence: str, factor: str
) -> None:
    NotificationSettings.objects.update_or_create(pk=1, defaults={"max_recipients": 5})
    client, user = expired_admin()
    Authenticator.objects.filter(user=user).delete()
    device = PasskeyDevice() if factor == "passkey" else None
    if device is None:
        TOTP.activate(user, generate_totp_secret())
        code = RecoveryCodes.activate(user).generate_codes()[0]
    else:
        device.seed(user, "Phone")
    confirmed = evidence == "confirmation"
    with_proof(client, user, "mfa", age=BOUND, reauthenticated=confirmed, **factor_of(user))

    path = reverse("admin:workspace_settings")
    confirm = reverse("admin:workspace_confirm")
    change = {"max_recipients": 8, "expected_max_recipients": 5}

    response = client.post(path, change, HTTP_REFERER=path, HTTP_ACCEPT="application/json")

    assert refused(response)
    assert response.context["next"] == path
    refused_message = (
        f"Nothing was saved. Confirm with your {factor}, then submit the change again."
    ).encode()
    assert refused_message in response.content
    assert (b"Use passkey" if device else b"Authenticator code") in response.content
    confirmation_url = response.headers["X-Console-Confirmation"]
    destination = urlsplit(confirmation_url)
    assert not destination.scheme
    assert not destination.netloc
    assert destination.path == confirm
    assert parse_qs(destination.query) == {"next": [path], "refused": ["1"]}
    confirmation_page = client.get(confirmation_url)
    assert confirmation_page.status_code == 200
    assert confirmation_page.context["next"] == path
    assert refused_message in confirmation_page.content
    assert NotificationSettings.objects.get().max_recipients == 5
    assert not LogEntry.objects.exists()

    if device is None:
        confirmation = {"code": code, "next": path}
    else:
        proof = device.verify(client, CONFIRM)
        assert proof.status_code == 200
        assert proof.json()["status"] == 200
        assert proof.json()["meta"]["is_authenticated"] is True
        confirmation = {"passkey": "1", "next": path}
    returned = client.post(confirm, confirmation, follow=True)

    assert returned.redirect_chain == [(path, 302)]
    assert returned.wsgi_request.method == "GET"
    assert returned.context["settings_form"]["max_recipients"].value() == 5
    assert NotificationSettings.objects.get().max_recipients == 5
    assert not LogEntry.objects.exists()

    assert client.post(path, change).status_code == 302
    assert NotificationSettings.objects.get().max_recipients == 8
    assert LogEntry.objects.count() == 1


def factor_of(user: User) -> dict[str, Any]:
    authenticator = Authenticator.objects.filter(user=user).first()
    assert authenticator is not None
    return {"type": authenticator.type, "id": authenticator.pk}


# Evidence: method, age, whether it is a confirmation, and what it opens: console, password change.
CHANGE_WINDOW = settings.ACCOUNT_REAUTHENTICATION_TIMEOUT
EVIDENCE: dict[str, tuple[str, float, bool, bool, bool]] = {
    "signed in now": ("mfa", 0, False, True, False),
    "confirmed now": ("mfa", 0, True, True, True),
    "confirmed inside the change window": ("mfa", CHANGE_WINDOW - 5, True, True, True),
    "confirmed at the change window": ("mfa", CHANGE_WINDOW, True, True, False),
    "confirmed at the console window": ("mfa", BOUND, True, False, False),
    "confirmed in the future": ("mfa", -60, True, False, False),
    "confirmed by password": ("password", 0, True, False, False),
}


@pytest.mark.django_db(databases=["default", "auth_cache"], transaction=True)
@pytest.mark.parametrize("evidence", EVIDENCE)
def test_a_password_change_needs_a_newer_proof_than_the_console(evidence: str) -> None:
    method, age, reauthenticated, console_opens, password_changes = EVIDENCE[evidence]
    NotificationSettings.objects.update_or_create(pk=1, defaults={"max_recipients": 5})
    client, user = expired_admin()
    user.set_password(PASSWORD)
    user.save(update_fields=["password"])
    client.force_login(user)
    with_proof(client, user, "mfa", age=BOUND, reauthenticated=False, **factor_of(user))
    extra = factor_of(user) if method == "mfa" else {}
    with_proof(client, user, method, age=age, reauthenticated=reauthenticated, **extra)

    console = client.post(
        reverse("admin:workspace_settings"), {"max_recipients": 8, "expected_max_recipients": 5}
    )
    api = call(
        client,
        "post",
        "account/password/change",
        {"current_password": PASSWORD, "new_password": PASSWORD + "-new"},
    )

    assert api.status_code == 401
    user.refresh_from_db()
    assert refused(console) is not console_opens
    assert NotificationSettings.objects.get().max_recipients == (8 if console_opens else 5)
    assert user.check_password(PASSWORD + "-new" if password_changes else PASSWORD)
    if not password_changes:
        assert [error["code"] for error in api.json()["errors"]] == [
            "mfa_reauthentication_required"
        ]


def test_evidence_of_a_removed_authenticator_is_not_recent() -> None:
    client, user = verified_admin(confirmed=False)
    user.set_password(PASSWORD)
    user.save(update_fields=["password"])
    client.force_login(user)
    with_proof(client, user, "mfa", age=0, reauthenticated=False, **factor_of(user))
    codes = Authenticator.objects.create(user=user, type="recovery_codes", data={})
    with_proof(client, user, "mfa", age=0, reauthenticated=True, type=codes.type, id=codes.pk)
    codes.delete()

    api = call(
        client,
        "post",
        "account/password/change",
        {"current_password": PASSWORD, "new_password": PASSWORD + "-new"},
    )
    console = client.post(reverse("admin:workspace_settings"), {})

    assert api.status_code == 401
    assert refused(console)


@pytest.mark.parametrize("factor", ["passkey", "authenticator"])
def test_a_console_page_shows_no_notice_about_a_confirmation(factor: str) -> None:
    client, user = verified_admin(confirmed=False)
    if factor == "passkey":
        Authenticator.objects.filter(user=user).delete()
        PasskeyDevice().seed(user, "Phone")
        with_proof(client, user, "mfa", age=0, reauthenticated=False, **factor_of(user))

    page = client.get(reverse("admin:index"))

    assert page.status_code == 200
    assert reverse("admin:workspace_confirm").encode() not in page.content


@pytest.fixture
def operator(monkeypatch: pytest.MonkeyPatch) -> tuple[Client, str, float]:
    now = time.time()
    monkeypatch.setattr(totp_auth, "time", SimpleNamespace(time=lambda: now))
    client, user = verified_admin(confirmed=False)
    Authenticator.objects.filter(user=user).delete()
    secret = generate_totp_secret()
    factor = TOTP.activate(user, secret).instance
    with_proof(client, user, "mfa", age=60, reauthenticated=False, type=factor.type, id=factor.pk)
    return client, secret, now


def wrong_code(secret: str, now: float) -> str:
    # allauth's tolerance is zero, so the pinned clock accepts only the current step's code.
    return "000001" if totp_code(secret, now) == "000000" else "000000"


CODE_LIMITS = pytest.mark.django_db(databases=["default", "auth_cache"], transaction=True)


@CODE_LIMITS
def test_confirming_with_the_authenticator_allows_console_writes(
    operator: tuple[Client, str, float], monkeypatch: pytest.MonkeyPatch
) -> None:
    client, secret, now = operator
    confirm = reverse("admin:workspace_confirm")
    settings_path = reverse("admin:workspace_settings")
    later(monkeypatch, BOUND)

    page = client.get(confirm, {"next": settings_path})
    wrong = client.post(confirm, {"code": wrong_code(secret, now), "next": settings_path})
    still = client.post(settings_path, {})
    right = client.post(confirm, {"code": totp_code(secret, now), "next": settings_path})

    assert page.status_code == 200
    assert CONFIRMATION in {template.name for template in page.templates}
    assert wrong.status_code == 400
    assert refused(still)
    assert right.status_code == 302
    assert right["Location"] == settings_path
    assert not refused(client.post(settings_path, {}))


@CODE_LIMITS
@pytest.mark.parametrize("order", ["processed before", "processed after"])
def test_a_confirmation_sends_its_rotated_key_once_and_the_next_console_writes_use_it(
    operator: tuple[Client, str, float], order: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The confirmation rotates the session key; an answer for the old key arriving after it
    # leaves the rotated key, and the confirmed writes that follow send no session cookie.
    client, secret, now = operator
    user = User.objects.get(username="operator")
    NotificationSettings.objects.update_or_create(pk=1, defaults={"max_recipients": 5})
    settings_path = reverse("admin:workspace_settings")
    old = session_key(client)
    stale = carrying_key(old, enforce_csrf_checks=False)

    def confirm() -> Any:
        return client.post(
            reverse("admin:workspace_confirm"),
            {"code": totp_code(secret, now), "next": settings_path},
        )

    if order == "processed before":
        # The background page records its activity, so it saves the session it carries.
        monkeypatch.setattr(account_middleware, "time", moment(time.time() + 61))
        late = stale.get(reverse("admin:index"))
        confirmed = confirm()
        assert late.status_code == 200
    else:
        confirmed = confirm()
        late = stale.get(reverse("admin:index"))
        assert late.status_code == 302
    assert confirmed.status_code == 302
    assert lasting_session_cookie(confirmed)[0] == session_key(client)
    jar = carrying_key(old, enforce_csrf_checks=False)

    arrive(jar, confirmed, late)
    language = jar.post(reverse("admin:workspace_language"), {"language": "tr", "next": "/admin/"})
    write = jar.post(settings_path, {"max_recipients": 8, "expected_max_recipients": 5})

    assert session_key(jar) == session_key(client) != old
    assert language.status_code == 302
    assert LANGUAGE_COOKIE in language.cookies
    assert UserLanguagePreference.objects.get(user=user).language == Language.TR
    assert write.status_code == 302
    assert NotificationSettings.objects.get().max_recipients == 8
    assert session_cookie(language) is None
    assert session_cookie(write) is None


def recovery_codes_removed(user: User) -> None:
    Authenticator.objects.filter(user=user, type="recovery_codes").delete()


def recovery_codes_reset(user: User) -> None:
    recovery_codes_removed(user)
    RecoveryCodes.activate(user)


def password_set(user: User) -> None:
    user.set_password("operator-only-" + "harbour-lantern-58")
    user.save(update_fields=["password"])


def address_added(user: User) -> None:
    EmailAddress.objects.create(user=user, email="elsewhere@example.com", verified=False)


# Credential changes made outside the confirmed session; only a password change ends the session.
CONSOLE_CHANGES: dict[str, Callable[[User], object]] = {
    "password-set": password_set,
    "factor-added": RecoveryCodes.activate,
    "factor-removed": recovery_codes_removed,
    "factor-reset": recovery_codes_reset,
    "address-added": address_added,
}


@CODE_LIMITS
@pytest.mark.parametrize("change", ["unchanged", *CONSOLE_CHANGES])
def test_a_console_proof_holds_only_while_the_credential_state_it_was_given_under_holds(
    operator: tuple[Client, str, float], change: str
) -> None:
    client, secret, now = operator
    user = User.objects.get(username="operator")
    if change != "factor-added":
        RecoveryCodes.activate(user)
    NotificationSettings.objects.update_or_create(pk=1, defaults={"max_recipients": 5})
    settings_path = reverse("admin:workspace_settings")
    confirmed = client.post(
        reverse("admin:workspace_confirm"), {"code": totp_code(secret, now), "next": settings_path}
    )
    assert confirmed.status_code == 302
    if change != "unchanged":
        CONSOLE_CHANGES[change](user)

    response = client.post(settings_path, {"max_recipients": 8, "expected_max_recipients": 5})

    if change == "unchanged":
        assert response.status_code == 302
        assert NotificationSettings.objects.get().max_recipients == 8
        return
    assert NotificationSettings.objects.get().max_recipients == 5
    assert not LogEntry.objects.exists()
    if change == "password-set":
        # A password change ends every session of the account, and the confirmation with it.
        assert client.get("/api/session/").json()["user"] is None
        return
    assert refused(response)
    assert refused(client.get(reverse("admin:index")))
    assert client.get("/api/session/").json()["user"] is not None


# Credential changes another session commits while a console write runs, with that session's
# answer; a password change also ends every session of the account.
CHANGES_ELSEWHERE: dict[str, tuple[Callable[[Client], Any], int]] = {
    "password-changed": (
        lambda other: call(
            other,
            "post",
            "account/password/change",
            {"current_password": PASSWORD, "new_password": PASSWORD + "-new"},
        ),
        401,
    ),
    "address-removed": (
        lambda other: call(other, "delete", "account/email", {"email": "second@example.com"}),
        200,
    ),
}


@CODE_LIMITS
@pytest.mark.parametrize("change", CHANGES_ELSEWHERE)
def test_a_console_write_that_passed_its_check_completes_and_the_next_one_is_refused(
    operator: tuple[Client, str, float], monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    # A console write of business data checks its proof before its view runs: a credential
    # change committed later ends the proof for the next request.
    client, secret, now = operator
    user = User.objects.get(username="operator")
    user.set_password(PASSWORD)
    user.save(update_fields=["password"])
    client.force_login(user)
    with_proof(client, user, "mfa", age=60, reauthenticated=False, **factor_of(user))
    RecoveryCodes.activate(user)
    EmailAddress.objects.create(
        user=user, email="operator@example.com", verified=True, primary=True
    )
    EmailAddress.objects.create(user=user, email="second@example.com", verified=True)
    NotificationSettings.objects.update_or_create(pk=1, defaults={"max_recipients": 5})
    settings_path = reverse("admin:workspace_settings")
    confirmed = client.post(
        reverse("admin:workspace_confirm"), {"code": totp_code(secret, now), "next": settings_path}
    )
    assert confirmed.status_code == 302
    other = Client(enforce_csrf_checks=True)
    other.force_login(user)
    with_proof(other, user, "mfa", age=0, reauthenticated=True, **factor_of(user))
    checked = has_console_proof
    answers: list[int] = []
    commit, answer = CHANGES_ELSEWHERE[change]

    def changed_after_the_check(request: Any) -> bool:
        proven = checked(request)
        if request.path == settings_path and not answers:
            elsewhere(lambda: answers.append(commit(other).status_code))
        return proven

    monkeypatch.setattr("pyracast.platform_admin.site.has_console_proof", changed_after_the_check)

    response = client.post(settings_path, {"max_recipients": 8, "expected_max_recipients": 5})
    following = client.post(settings_path, {"max_recipients": 9, "expected_max_recipients": 8})

    assert answers == [answer]
    assert response.status_code == 302
    assert NotificationSettings.objects.get().max_recipients == 8
    if change == "password-changed":
        user.refresh_from_db()
        assert user.check_password(PASSWORD + "-new")
        assert following.status_code == 302
        assert following["Location"].startswith(reverse("admin:login"))
        assert client.get("/api/session/").json()["user"] is None
    else:
        assert refused(following)
    assert NotificationSettings.objects.get().max_recipients == 8


@CODE_LIMITS
@pytest.mark.parametrize(
    "destination", ["https://elsewhere.example/admin/", "/app/", "//elsewhere.example/admin/"]
)
def test_a_confirmation_returns_only_to_a_console_page(
    operator: tuple[Client, str, float], destination: str
) -> None:
    client, secret, now = operator

    response = client.post(
        reverse("admin:workspace_confirm"), {"code": totp_code(secret, now), "next": destination}
    )

    assert response.status_code == 302
    assert response["Location"] == reverse("admin:index")


@pytest.mark.parametrize("method", ["put", "delete"])
def test_the_confirmation_answers_only_get_and_post(method: str) -> None:
    client, _ = verified_admin(confirmed=False)

    assert getattr(client, method)(reverse("admin:workspace_confirm")).status_code == 405


def test_a_refused_write_returns_to_its_page_or_leaves_the_console() -> None:
    client, _ = expired_admin()
    origin = reverse("admin:workspace_settings")

    response = client.post(origin, {}, HTTP_REFERER=f"http://testserver{origin}")

    assert refused(response)
    assert f'name="next" value="{origin}"'.encode() in response.content
    assert cancel_destination(response) == "/app/"


def test_a_language_choice_needs_a_current_proof_and_signing_out_needs_none() -> None:
    client, user = expired_admin()
    choice = {"language": "tr", "next": "/admin/"}

    stale = client.post(reverse("admin:workspace_language"), choice)
    assert refused(stale)
    assert LANGUAGE_COOKIE not in stale.cookies
    assert not UserLanguagePreference.objects.filter(user=user).exists()
    with_proof(client, user, "mfa", age=0, reauthenticated=True, **factor_of(user))
    confirmed = client.post(reverse("admin:workspace_language"), choice)
    signed_out = client.post(reverse("admin:logout"))

    assert confirmed.status_code == 302
    assert UserLanguagePreference.objects.get(user=user).language == Language.TR
    assert signed_out.status_code == 302
    assert client.get("/api/session/").json()["user"] is None


def later(monkeypatch: pytest.MonkeyPatch, seconds: float) -> None:
    moved = time.time() + seconds
    monkeypatch.setattr(time, "time", lambda: moved)


def cancel_destination(response: Any) -> str:
    found = re.search(rb'<a class="text-link" href="([^"]*)">Cancel</a>', response.content)
    assert found is not None
    return found[1].decode()


@pytest.mark.parametrize("confirmed", [False, True], ids=["signed in", "confirmed"])
@pytest.mark.parametrize("method", ["get", "post"])
@pytest.mark.parametrize(
    ("elapsed", "opens"), [(119 * 60, True), (7199, True), (7200, False), (121 * 60, False)]
)
def test_the_console_is_read_and_changed_for_two_hours_after_a_proof(
    confirmed: bool, method: str, elapsed: int, opens: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    NotificationSettings.objects.update_or_create(pk=1, defaults={"max_recipients": 5})
    proved = time.time()
    monkeypatch.setattr(time, "time", lambda: proved)
    client, _ = verified_admin(confirmed=confirmed)
    path = reverse("admin:workspace_settings")
    monkeypatch.setattr(time, "time", lambda: proved + elapsed)

    change = {"max_recipients": 8, "expected_max_recipients": 5}
    response = getattr(client, method)(path, change, HTTP_REFERER=path)

    changed = opens and method == "post"
    assert NotificationSettings.objects.get().max_recipients == (8 if changed else 5)
    if opens:
        assert response.status_code == (302 if method == "post" else 200)
        return
    assert refused(response)
    assert response.context["next"].partition("?")[0] == path
    assert (b"Nothing was saved." in response.content) is (method == "post")


@CODE_LIMITS
def test_after_two_hours_the_code_page_cancels_to_the_application_and_a_code_opens_the_page_asked(
    operator: tuple[Client, str, float], monkeypatch: pytest.MonkeyPatch
) -> None:
    client, secret, now = operator
    path = reverse("admin:workspace_settings")
    confirm = reverse("admin:workspace_confirm")
    later(monkeypatch, BOUND)

    asked = client.get(path)
    wrong = client.post(confirm, {"code": wrong_code(secret, now), "next": path})
    confirmed = client.post(confirm, {"code": totp_code(secret, now), "next": path})

    assert refused(asked)
    assert wrong.status_code == 400
    for page in (asked, wrong):
        assert cancel_destination(page) == "/app/"
        assert f'name="next" value="{path}"'.encode() in page.content
    assert (confirmed.status_code, confirmed["Location"]) == (302, path)
    assert client.get(path).status_code == 200


@pytest.mark.parametrize("method", ["get", "post"], ids=["read", "write"])
def test_a_shortened_proof_window_applies_to_the_next_console_request(
    method: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    client, _ = verified_admin(confirmed=True)
    path = reverse("admin:workspace_settings")
    later(monkeypatch, 120)

    assert not refused(getattr(client, method)(path))
    with override_settings(PYRACAST_CONSOLE_PROOF_SECONDS=60):
        assert refused(getattr(client, method)(path))


@pytest.mark.parametrize(
    "flags",
    [
        {"is_superuser": False},
        {"is_staff": False},
        {"is_staff": False, "is_superuser": False},
    ],
    ids=["staff only", "superuser only", "member"],
)
def test_an_account_without_the_console_right_is_sent_away_whatever_its_proof(
    flags: dict[str, bool],
) -> None:
    client, user = verified_admin(confirmed=True)
    User.objects.filter(pk=user.pk).update(**flags)

    response = client.get(reverse("admin:workspace_settings"))

    assert response.status_code == 302
    assert response["Location"].startswith(reverse("admin:login"))
