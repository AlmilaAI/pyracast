import time
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta
from threading import Barrier
from types import SimpleNamespace
from typing import Any

import pytest
from allauth.account import utils as account_utils
from allauth.account.internal.flows.email_verification import (
    consume_email_verification_rate_limit,
)
from allauth.account.models import EmailAddress
from allauth.core.internal import ratelimit
from allauth.socialaccount.models import SocialAccount
from django.contrib.auth.models import User
from django.core import mail
from django.core.mail import EmailMultiAlternatives
from django.db import IntegrityError, connections
from django.test import Client, RequestFactory, override_settings
from django.utils import timezone

from pyracast.accounts import provider_signup
from pyracast.accounts import signup as signup_module
from pyracast.accounts.authorization import Member
from pyracast.accounts.invitations import (
    invite_workspace_member,
    reissue_workspace_invitation,
    revoke_workspace_invitation,
)
from pyracast.accounts.models import (
    Membership,
    OutboundMail,
    OutboundMailKind,
    Tenant,
    TermsAcceptance,
    UserLanguagePreference,
    WorkspaceInvitation,
    WorkspaceRole,
)
from pyracast.accounts.terms import TERMS_VERSION
from tests.support.account_sessions import (
    account,
    answer,
    browser,
    capture_security_events,
    session_key,
    session_user,
    totp_clock,
    with_totp,
)
from tests.support.auth_lifecycle import AUTH, PASSWORD, mailed_code, submit, totp_code
from tests.support.company_registration import signup as password_signup
from tests.support.outbox import deliver_mail
from tests.support.social_accounts import (
    PROVIDERS,
    begin,
    complete,
    registration_id,
    serve_provider_profile,
)

pytestmark = pytest.mark.django_db(transaction=True, databases=["default", "auth_cache"])


@pytest.fixture(autouse=True)
def registration_settings() -> Iterator[None]:
    with override_settings(
        SOCIALACCOUNT_PROVIDERS=PROVIDERS,
        MAILERS={"default": {"BACKEND": "django.core.mail.backends.locmem.EmailBackend"}},
    ):
        yield


@pytest.fixture
def profile(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    return serve_provider_profile(monkeypatch)


def _start_provider_form(provider: str = "microsoft") -> tuple[Client, str]:
    client = browser()
    assert complete(client, begin(client, provider), provider).status_code == 401
    return client, registration_id(client)


def _invitation_token() -> str:
    deliver_mail()
    for message in reversed(mail.outbox):
        for line in str(message.body).splitlines():
            if "#token=" in line:
                return line.split("#token=", 1)[1].strip()
    raise AssertionError("No invitation token was delivered.")


def _advance_clock(monkeypatch: pytest.MonkeyPatch, offset_seconds: float) -> None:
    target = time.time() + offset_seconds
    fake_time = SimpleNamespace(time=lambda: target, monotonic=time.monotonic, sleep=time.sleep)
    monkeypatch.setattr(ratelimit, "time", fake_time)
    monkeypatch.setattr(provider_signup, "time", fake_time)


@pytest.mark.usefixtures("profile")
@pytest.mark.parametrize("provider", ["google", "microsoft"])
def test_provider_registration_waits_for_email_confirmation(provider: str) -> None:
    client, reg_id = _start_provider_form(provider)
    old_session = session_key(client)
    prefill = client.get(AUTH + "auth/provider/signup").json()
    assert prefill["meta"]["registration_id"] == reg_id

    response = submit(
        client,
        "auth/provider/signup",
        {
            "email": "fresh@example.com",
            "company_name": "Solar Horizon",
            "registration_id": reg_id,
        },
    )

    assert response.status_code == 401
    assert not User.objects.exists()
    assert not EmailAddress.objects.exists()
    assert not SocialAccount.objects.exists()
    assert not Tenant.objects.exists()
    assert not Membership.objects.exists()
    assert not TermsAcceptance.objects.exists()
    assert not UserLanguagePreference.objects.exists()
    assert session_user(client) is None
    assert old_session is not None

    verified = submit(
        client,
        "auth/email/verify",
        {"key": mailed_code(), "registration_id": reg_id},
    )
    assert verified.status_code == 200
    user = User.objects.get(email="fresh@example.com")
    assert session_user(client) == user.pk
    assert EmailAddress.objects.filter(
        user=user, email="fresh@example.com", primary=True, verified=True
    ).exists()
    assert SocialAccount.objects.filter(user=user, provider=provider).exists()
    assert Membership.objects.filter(
        user=user, tenant__name="Solar Horizon", role=WorkspaceRole.ADMIN
    ).exists()


def test_provider_registration_has_consistent_pending_state(profile: dict[str, Any]) -> None:
    existing = account("existing")
    observed: list[tuple[Any, Any, int, int]] = []
    for typed in ("brand-new@example.com", existing.email):
        profile["id"] = f"ms-{typed}"
        first, reg_id = _start_provider_form("microsoft")
        signup_response = submit(
            first,
            "auth/provider/signup",
            {"email": typed, "company_name": "Solar Co", "registration_id": reg_id},
        )
        second = browser()
        repeat_complete = complete(second, begin(second, "microsoft"), "microsoft")
        repeat_form = second.get(AUTH + "auth/provider/signup")
        first_session = first.get(AUTH + "auth/session")
        observed.append(
            (
                answer(signup_response),
                answer(repeat_complete),
                repeat_form.status_code,
                first_session.status_code,
            )
        )

    assert observed[0][0][0] == 401
    assert observed[0][1][0] == 401
    assert observed[0][2] == 200
    assert observed[0][3] == 401
    assert observed[0] == observed[1]


@pytest.mark.usefixtures("profile")
def test_provider_registration_resend_preserves_the_challenge(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, reg_id = _start_provider_form("microsoft")
    assert (
        submit(
            client,
            "auth/provider/signup",
            {"email": "resend@example.com", "company_name": "Solar Co", "registration_id": reg_id},
        ).status_code
        == 401
    )
    first_code = mailed_code()
    first_expiry = OutboundMail.objects.get().expires_at

    throttled = submit(client, "auth/email/verify/resend", {"registration_id": reg_id})
    assert throttled.status_code == 429

    _advance_clock(monkeypatch, 65)
    mail.outbox.clear()
    resent = submit(client, "auth/email/verify/resend", {"registration_id": reg_id})
    assert resent.status_code == 200
    second_code = mailed_code()
    assert second_code != first_code
    second_expiry = OutboundMail.objects.order_by("pk").last()
    assert second_expiry is not None
    assert second_expiry.expires_at <= first_expiry + timedelta(seconds=2)
    resent_message = mail.outbox[-1]
    assert isinstance(resent_message, EmailMultiAlternatives)
    assert "10 minutes" not in str(resent_message.body)
    assert "9 minutes" in str(resent_message.body)
    assert "9 minutes" in str(resent_message.alternatives[0][0])

    # Reaching the 3-resend cap returns 409 while preserving the latest issued code.
    _advance_clock(monkeypatch, 130)
    assert (
        submit(client, "auth/email/verify/resend", {"registration_id": reg_id}).status_code == 200
    )
    _advance_clock(monkeypatch, 195)
    assert (
        submit(client, "auth/email/verify/resend", {"registration_id": reg_id}).status_code == 200
    )
    latest_code = mailed_code()
    _advance_clock(monkeypatch, 260)
    assert (
        submit(client, "auth/email/verify/resend", {"registration_id": reg_id}).status_code == 409
    )

    assert (
        submit(
            client, "auth/email/verify", {"key": first_code, "registration_id": reg_id}
        ).status_code
        == 400
    )
    assert (
        submit(
            client, "auth/email/verify", {"key": latest_code, "registration_id": reg_id}
        ).status_code
        == 200
    )


@pytest.mark.usefixtures("profile")
def test_provider_registration_completes_once() -> None:
    client, reg_id = _start_provider_form("microsoft")
    assert (
        submit(
            client,
            "auth/provider/signup",
            {"email": "once@example.com", "company_name": "Solar One", "registration_id": reg_id},
        ).status_code
        == 401
    )
    code = mailed_code()

    assert (
        submit(client, "auth/email/verify", {"key": code, "registration_id": reg_id}).status_code
        == 200
    )
    assert (
        submit(client, "auth/email/verify", {"key": code, "registration_id": reg_id}).status_code
        == 409
    )
    assert User.objects.count() == 1
    assert SocialAccount.objects.count() == 1
    assert Tenant.objects.count() == 1
    assert Membership.objects.count() == 1


@pytest.mark.usefixtures("profile")
def test_registration_never_links_an_existing_account() -> None:
    existing = account("owner")
    client, reg_id = _start_provider_form("microsoft")
    assert (
        submit(
            client,
            "auth/provider/signup",
            {"email": existing.email, "company_name": "Other Solar", "registration_id": reg_id},
        ).status_code
        == 401
    )
    code = mailed_code()

    verify = submit(client, "auth/email/verify", {"key": code, "registration_id": reg_id})

    assert verify.status_code == 409
    assert session_user(client) is None
    assert not SocialAccount.objects.exists()
    assert not Tenant.objects.exists()
    assert User.objects.count() == 1


def test_concurrent_registration_preserves_account_ownership(
    profile: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    first, first_reg = _start_provider_form("microsoft")
    second, second_reg = _start_provider_form("microsoft")
    assert (
        submit(
            first,
            "auth/provider/signup",
            {"email": "first@example.com", "company_name": "First", "registration_id": first_reg},
        ).status_code
        == 401
    )
    code_first = mailed_code()
    mail.outbox.clear()
    assert (
        submit(
            second,
            "auth/provider/signup",
            {
                "email": "second@example.com",
                "company_name": "Second",
                "registration_id": second_reg,
            },
        ).status_code
        == 401
    )
    code_second = mailed_code()

    barrier = Barrier(2)
    original_create = SocialAccount.objects.create
    arrivals: list[int] = []

    def synchronized_create(*args: Any, **kwargs: Any) -> Any:
        arrivals.append(barrier.wait(timeout=10))
        return original_create(*args, **kwargs)

    def finish_verify(client: Client, code: str, reg_id: str) -> int:
        try:
            return int(
                submit(
                    client, "auth/email/verify", {"key": code, "registration_id": reg_id}
                ).status_code
            )
        finally:
            connections.close_all()

    with monkeypatch.context() as race_patch:
        race_patch.setattr(SocialAccount.objects, "create", synchronized_create)
        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [
                pool.submit(finish_verify, first, code_first, first_reg),
                pool.submit(finish_verify, second, code_second, second_reg),
            ]
            statuses = sorted(future.result(timeout=15) for future in futures)

    assert sorted(arrivals) == [0, 1]
    assert statuses == [200, 409]
    assert User.objects.count() == 1
    assert SocialAccount.objects.count() == 1
    assert Tenant.objects.count() == 1
    assert Membership.objects.count() == 1

    # A password signup committed before deferred provider verification keeps ownership.
    profile["id"] = "ms-password-race"
    provider_client, provider_reg = _start_provider_form("microsoft")
    shared = "shared-race@example.com"
    assert (
        submit(
            provider_client,
            "auth/provider/signup",
            {"email": shared, "company_name": "Provider Solar", "registration_id": provider_reg},
        ).status_code
        == 401
    )
    provider_code = mailed_code()
    assert (
        password_signup(browser(), {"email": shared, "company_name": "Password Solar"}).status_code
        == 401
    )
    assert (
        submit(
            provider_client,
            "auth/email/verify",
            {"key": provider_code, "registration_id": provider_reg},
        ).status_code
        == 409
    )
    assert not SocialAccount.objects.filter(uid="ms-password-race").exists()
    assert Tenant.objects.filter(name="Password Solar").exists()
    assert not Tenant.objects.filter(name="Provider Solar").exists()

    # An identity connected to another account before verification is refused cleanly.
    profile["id"] = "ms-linked-before-verify"
    linked_client, linked_reg = _start_provider_form("microsoft")
    assert (
        submit(
            linked_client,
            "auth/provider/signup",
            {
                "email": "linked-before@example.com",
                "company_name": "Late Solar",
                "registration_id": linked_reg,
            },
        ).status_code
        == 401
    )
    linked_code = mailed_code()
    existing_holder = account("holder")
    SocialAccount.objects.create(
        user=existing_holder, provider="microsoft", uid="ms-linked-before-verify"
    )
    assert (
        submit(
            linked_client,
            "auth/email/verify",
            {"key": linked_code, "registration_id": linked_reg},
        ).status_code
        == 409
    )
    assert not User.objects.filter(email="linked-before@example.com").exists()


def test_immediate_google_signup_rolls_back_when_verified_address_is_not_stored(
    profile: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    profile.update(sub="google-missing-email", email="authoritative@gmail.com", email_verified=True)
    client, reg_id = _start_provider_form("google")
    monkeypatch.setattr(account_utils, "cleanup_email_addresses", lambda _req, _addrs: ([], None))

    response = submit(
        client,
        "auth/provider/signup",
        {
            "email": "authoritative@gmail.com",
            "company_name": "Solar Co",
            "registration_id": reg_id,
        },
    )

    assert response.status_code == 409
    assert not User.objects.exists()
    assert not SocialAccount.objects.exists()
    assert not Tenant.objects.exists()


@pytest.mark.usefixtures("profile")
def test_registration_rollback_leaves_no_partial_account(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, reg_id = _start_provider_form("microsoft")
    assert (
        submit(
            client,
            "auth/provider/signup",
            {"email": "rollback@example.com", "company_name": "Co", "registration_id": reg_id},
        ).status_code
        == 401
    )
    code = mailed_code()

    def failing_register(*_args: Any, **_kwargs: Any) -> None:
        raise IntegrityError("simulated registration failure")

    monkeypatch.setattr(provider_signup, "register_account", failing_register)

    with pytest.raises(IntegrityError, match="simulated registration failure"):
        submit(client, "auth/email/verify", {"key": code, "registration_id": reg_id})

    assert not User.objects.exists()
    assert not EmailAddress.objects.exists()
    assert not SocialAccount.objects.exists()
    assert not Tenant.objects.exists()
    assert not Membership.objects.exists()
    assert not TermsAcceptance.objects.exists()


@pytest.mark.usefixtures("profile")
def test_pending_registration_ends_with_its_session(monkeypatch: pytest.MonkeyPatch) -> None:
    client, first_reg = _start_provider_form("microsoft")
    assert (
        submit(
            client,
            "auth/provider/signup",
            {"email": "tab1@example.com", "company_name": "Tab One", "registration_id": first_reg},
        ).status_code
        == 401
    )
    code_one = mailed_code()

    # Starting a new provider flow in the same browser session supersedes the previous one.
    assert complete(client, begin(client, "microsoft"), "microsoft").status_code == 401
    second_reg = registration_id(client)
    assert second_reg != first_reg
    assert (
        submit(
            client,
            "auth/provider/signup",
            {"email": "tab1@example.com", "company_name": "Stale", "registration_id": first_reg},
        ).status_code
        == 409
    )
    assert (
        submit(
            client,
            "auth/provider/signup",
            {"email": "tab2@example.com", "company_name": "Tab Two", "registration_id": second_reg},
        ).status_code
        == 401
    )
    code_two = mailed_code()
    assert (
        submit(
            client, "auth/email/verify", {"key": code_one, "registration_id": first_reg}
        ).status_code
        == 409
    )
    assert (
        submit(client, "auth/email/verify/resend", {"registration_id": first_reg}).status_code
        == 409
    )
    # Different session cannot use another session's registration ID.
    other = browser()
    assert (
        submit(
            other, "auth/email/verify", {"key": code_two, "registration_id": second_reg}
        ).status_code
        == 409
    )
    # Logout cleans up pending verification.
    token = client.get("/api/session/").json()["csrf_token"]
    logout = client.delete(AUTH + "auth/session", HTTP_X_CSRFTOKEN=token)
    assert logout.status_code == 401
    assert (
        submit(
            client, "auth/email/verify", {"key": code_two, "registration_id": second_reg}
        ).status_code
        == 409
    )

    # Expiry ends both login and code states cleanly.
    expiring, expiring_reg = _start_provider_form("microsoft")
    assert (
        submit(
            expiring,
            "auth/provider/signup",
            {
                "email": "expired@example.com",
                "company_name": "Expired Co",
                "registration_id": expiring_reg,
            },
        ).status_code
        == 401
    )
    expired_code = mailed_code()
    _advance_clock(monkeypatch, 605)
    session_flows = expiring.get(AUTH + "auth/session").json()["data"]["flows"]
    assert not any(flow.get("is_pending") for flow in session_flows)
    assert (
        submit(
            expiring, "auth/email/verify", {"key": expired_code, "registration_id": expiring_reg}
        ).status_code
        == 409
    )


@pytest.mark.usefixtures("profile")
def test_provider_registration_requires_matching_registration_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, reg_id = _start_provider_form("microsoft")
    for bad_payload in (
        {"email": "req@example.com", "company_name": "Solar"},
        {
            "email": "req@example.com",
            "company_name": "Solar",
            "registration_id": "non-ascii-\u0131",
        },
    ):
        assert submit(client, "auth/provider/signup", bad_payload).status_code == 409
    assert OutboundMail.objects.count() == 0

    assert (
        submit(
            client,
            "auth/provider/signup",
            {"email": "req@example.com", "company_name": "Solar", "registration_id": reg_id},
        ).status_code
        == 401
    )
    code = mailed_code()
    before_mails = OutboundMail.objects.count()

    _advance_clock(monkeypatch, 65)
    for bad_resend in ({}, {"registration_id": "wrong"}, {"registration_id": "non-ascii-\u0131"}):
        assert submit(client, "auth/email/verify/resend", bad_resend).status_code == 409
    assert OutboundMail.objects.count() == before_mails

    # Repeated missing/bad registration_id checks never consume verification attempt counters.
    for _ in range(4):
        assert submit(client, "auth/email/verify", {"key": "WRONG-0000"}).status_code == 409
        assert (
            submit(
                client,
                "auth/email/verify",
                {"key": "WRONG-0000", "registration_id": "non-ascii-\u0131"},
            ).status_code
            == 409
        )
    assert (
        submit(client, "auth/email/verify", {"key": code, "registration_id": reg_id}).status_code
        == 200
    )

    # Normal password verification rejects stale provider registration_id and works without one.
    pw_client = browser()
    assert (
        password_signup(pw_client, {"email": "pw@example.com", "company_name": "PW"}).status_code
        == 401
    )
    pw_code = mailed_code()
    assert (
        submit(
            pw_client,
            "auth/email/verify",
            {"key": pw_code, "registration_id": "stale-provider-id"},
        ).status_code
        == 409
    )
    assert (
        submit(
            pw_client,
            "auth/email/verify/resend",
            {"registration_id": "stale-provider-id"},
        ).status_code
        == 409
    )
    assert submit(pw_client, "auth/email/verify", {"key": pw_code}).status_code == 200


@pytest.mark.parametrize("method", ["password", "provider"])
def test_mfa_login_after_pending_provider_registration_preserves_mfa_stage(
    method: str, profile: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    now = time.time()
    totp_clock(monkeypatch, now)
    mfa_user = account("mfa-owner")
    secret = with_totp(mfa_user)
    if method == "provider":
        SocialAccount.objects.create(user=mfa_user, provider="google", uid="google-mfa-uid")

    client, reg_id = _start_provider_form("microsoft")
    assert (
        submit(
            client,
            "auth/provider/signup",
            {
                "email": "abandoned@example.com",
                "company_name": "Pending",
                "registration_id": reg_id,
            },
        ).status_code
        == 401
    )

    if method == "password":
        started = submit(client, "auth/login", {"email": mfa_user.email, "password": PASSWORD})
    else:
        profile["sub"] = "google-mfa-uid"
        started = complete(client, begin(client, "google"), "google")
    assert started.status_code == 401

    session = client.get(AUTH + "auth/session").json()
    assert any(
        flow["id"] == "mfa_authenticate" and flow.get("is_pending")
        for flow in session["data"]["flows"]
    )
    assert "registration_id" not in session.get("meta", {})
    authenticated = submit(client, "auth/2fa/authenticate", {"code": totp_code(secret, now)})
    assert authenticated.status_code == 200
    assert session_user(client) == mfa_user.pk


@pytest.mark.usefixtures("profile")
@pytest.mark.parametrize("change", ["valid", "revoked", "reissued", "expired", "deleted"])
def test_invited_registration_rechecks_the_invitation(change: str) -> None:
    admin = account("admin")
    tenant = Tenant.objects.create(name="Inviting Workspace")
    Membership.objects.create(tenant=tenant, user=admin, role=WorkspaceRole.ADMIN)
    invited_email = "guest@example.com"
    invitation = invite_workspace_member(Member(admin), tenant.pk, invited_email)
    token = _invitation_token()
    mail.outbox.clear()

    client, reg_id = _start_provider_form("microsoft")
    assert (
        submit(
            client,
            "auth/provider/signup",
            {"email": invited_email, "invitation_token": token, "registration_id": reg_id},
        ).status_code
        == 401
    )
    code = mailed_code()
    assert not User.objects.filter(email=invited_email).exists()

    if change == "valid":
        assert (
            submit(
                client, "auth/email/verify", {"key": code, "registration_id": reg_id}
            ).status_code
            == 200
        )
        guest = User.objects.get(email=invited_email)
        assert session_user(client) == guest.pk
        assert TermsAcceptance.objects.filter(account=guest, version=TERMS_VERSION).exists()
        assert Tenant.objects.count() == 1
        assert Membership.objects.count() == 1
        return
    if change == "revoked":
        revoke_workspace_invitation(Member(admin), tenant.pk, invitation.pk)
    elif change == "reissued":
        WorkspaceInvitation.objects.filter(pk=invitation.pk).update(
            created_at=timezone.now() - timedelta(minutes=2)
        )
        reissue_workspace_invitation(Member(admin), tenant.pk, invitation.pk)
    elif change == "deleted":
        WorkspaceInvitation.objects.filter(pk=invitation.pk).delete()
    else:
        WorkspaceInvitation.objects.filter(pk=invitation.pk).update(
            expires_at=timezone.now() - timedelta(seconds=1)
        )

    assert (
        submit(client, "auth/email/verify", {"key": code, "registration_id": reg_id}).status_code
        == 409
    )
    assert not User.objects.filter(email=invited_email).exists()
    assert Tenant.objects.count() == 1
    assert Membership.objects.count() == 1


def test_registration_keeps_its_language_and_terms(
    profile: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    profile["id"] = "ms-terms-first"
    client, reg_id = _start_provider_form("microsoft")
    client.cookies["pyracast_language"] = "tr"
    assert (
        submit(
            client,
            "auth/provider/signup",
            {"email": "terms@example.com", "company_name": "Solar TR", "registration_id": reg_id},
        ).status_code
        == 401
    )
    code = mailed_code()
    client.cookies["pyracast_language"] = "en"
    assert (
        submit(client, "auth/email/verify", {"key": code, "registration_id": reg_id}).status_code
        == 200
    )
    user = User.objects.get(email="terms@example.com")
    assert UserLanguagePreference.objects.get(user=user).language == "tr"
    acceptance = TermsAcceptance.objects.get(account=user)
    assert (acceptance.version, acceptance.way) == (TERMS_VERSION, "signup")

    # A terms version change before verification ends a fresh pending registration.
    profile["id"] = "ms-terms-changed"
    other, other_reg = _start_provider_form("microsoft")
    assert (
        submit(
            other,
            "auth/provider/signup",
            {
                "email": "terms-changed@example.com",
                "company_name": "Solar New",
                "registration_id": other_reg,
            },
        ).status_code
        == 401
    )
    other_code = mailed_code()
    monkeypatch.setattr(provider_signup, "TERMS_VERSION", date(2027, 1, 1))
    assert (
        submit(
            other, "auth/email/verify", {"key": other_code, "registration_id": other_reg}
        ).status_code
        == 409
    )
    assert not User.objects.filter(email="terms-changed@example.com").exists()


def test_registration_records_each_security_event_once(
    profile: dict[str, Any],
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    existing = account("taken")
    gmail_existing = User.objects.create_user(username="gmail-taken", email="gmail-taken@gmail.com")
    EmailAddress.objects.create(
        user=gmail_existing, email=gmail_existing.email, primary=True, verified=True
    )
    events = capture_security_events(caplog, monkeypatch)
    for email in ("fresh-events@example.com", existing.email):
        assert consume_email_verification_rate_limit(RequestFactory().post("/"), email)
        throttled_client, throttled_reg = _start_provider_form("microsoft")
        before = len(events())
        response = submit(
            throttled_client,
            "auth/provider/signup",
            {"email": email, "company_name": "Solar", "registration_id": throttled_reg},
        )
        emitted = [
            e["event"]
            for e in events()[before:]
            if e["event"] == "authentication_request_throttled"
        ]
        assert (response.status_code, len(emitted)) == (429, 1)

    # An authoritative Google signup hitting confirm_email rate limit also records one event.
    profile.update(sub="google-throttled", email=gmail_existing.email, email_verified=True)
    assert consume_email_verification_rate_limit(RequestFactory().post("/"), gmail_existing.email)
    google_client, google_reg = _start_provider_form("google")
    before_google = len(events())
    google_resp = submit(
        google_client,
        "auth/provider/signup",
        {"email": gmail_existing.email, "company_name": "Solar", "registration_id": google_reg},
    )
    google_emitted = [
        e["event"]
        for e in events()[before_google:]
        if e["event"] == "authentication_request_throttled"
    ]
    assert (google_resp.status_code, len(google_emitted)) == (429, 1)

    client, reg_id = _start_provider_form("microsoft")
    assert (
        submit(
            client,
            "auth/provider/signup",
            {
                "email": "audited@example.com",
                "company_name": "Solar Audit",
                "registration_id": reg_id,
            },
        ).status_code
        == 401
    )
    code = mailed_code()
    before_verify = len(events())
    assert (
        submit(
            client, "auth/email/verify", {"key": "WRONG-0000", "registration_id": reg_id}
        ).status_code
        == 400
    )
    assert (
        submit(client, "auth/email/verify", {"key": code, "registration_id": reg_id}).status_code
        == 200
    )
    recorded = [event["event"] for event in events()[before_verify:]]
    assert recorded == ["email_code_rejected", "email_verified", "signup", "login_succeeded"]


@pytest.mark.usefixtures("profile")
def test_provider_registration_mail_uses_the_same_delivery_policy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    existing = account("existing-mail")
    UserLanguagePreference.objects.create(user=existing, language="tr")
    waits: list[float] = []
    readings = iter((100.0, 100.2, 200.0, 200.2))
    monkeypatch.setattr(
        signup_module,
        "time",
        SimpleNamespace(monotonic=readings.__next__, sleep=waits.append),
    )

    with override_settings(PYRACAST_SIGNUP_MINIMUM_ANSWER_SECONDS=1.0):
        for email in ("new-mail@example.com", existing.email):
            client, reg_id = _start_provider_form("microsoft")
            client.cookies["pyracast_language"] = "en"
            response = submit(
                client,
                "auth/provider/signup",
                {"email": email, "company_name": "Solar Mail", "registration_id": reg_id},
            )
            assert response.status_code == 401

    assert waits == [pytest.approx(0.8), pytest.approx(0.8)]
    rows = list(OutboundMail.objects.order_by("pk"))
    assert len(rows) == 2
    assert all(row.kind == OutboundMailKind.EMAIL_CONFIRMATION_SIGNUP for row in rows)
    assert all(row.language == "en" and not row.owner_language for row in rows)
    assert all(row.context == {"provider": "Microsoft"} for row in rows)
    deliver_mail()
    assert len(mail.outbox) == 2
    for message in mail.outbox:
        assert "sign in with your provider again to start over." in str(message.body)
        assert "Forgot password" not in str(message.body)
