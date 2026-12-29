import time
from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from allauth.account.internal.flows.email_verification_by_code import (
    EMAIL_VERIFICATION_CODE_SESSION_KEY,
    EmailVerificationProcess,
)
from allauth.account.internal.stagekit import LOGIN_SESSION_KEY
from allauth.account.models import EmailAddress
from allauth.headless.constants import Client as HeadlessClient
from allauth.socialaccount.models import SocialAccount, SocialLogin
from django.contrib.auth.models import AnonymousUser, User
from django.core.mail import EmailMultiAlternatives
from django.db import transaction
from django.http import HttpResponse
from django.test import RequestFactory, override_settings

from pyracast.accounts import account_mail, headless
from pyracast.accounts.models import OutboundMail, OutboundMailKind
from pyracast.accounts.provider_signup import (
    DEFERRED_PROCESS_TYPE,
    DEFERRED_SCHEMA_VERSION,
    DEFERRED_STATE_KEY,
    REGISTRATION_ID_KEY,
    DeferredSignupUnavailableError,
    _provider_label,
    abort_deferred_provider_signup,
    active_deferred_provider_signup,
    active_registration_id,
    bind_pending_provider_signup,
    complete_deferred_provider_signup,
    connect_deferred_signup_cleanup,
    deferred_profile_names,
    discard_stale_deferred_provider_signup,
    ensure_pending_registration_id,
    has_deferred_provider_signup_marker,
    matches_deferred_provider_signup,
    matches_pending_provider_signup,
    parse_deferred_payload,
    resend_deferred_provider_signup,
    start_deferred_provider_signup,
    with_registration_id,
)
from pyracast.accounts.social import authoritative_provider_email, is_vouched_provider_email
from pyracast.accounts.terms import TERMS_VERSION
from pyracast.erasure import _holds_flow_of
from pyracast.errors import DomainError, ErrorCode
from tests.support.social_accounts import PROVIDERS


class _MemorySession(dict[str, Any]):
    modified = False

    def save(self) -> None:
        self.modified = False


def _request(session_data: dict[str, Any] | None = None, body: bytes = b"{}") -> Any:
    request = RequestFactory().post(
        "/api/auth/browser/v1/auth/email/verify",
        data=body,
        content_type="application/json",
    )
    request.user = AnonymousUser()
    request.session = _MemorySession(session_data or {})  # type: ignore[assignment]
    request.allauth = SimpleNamespace(headless=SimpleNamespace(client=HeadlessClient.BROWSER))  # type: ignore[attr-defined]
    return request


def _valid_payload(now: float) -> dict[str, Any]:
    return {
        "type": DEFERRED_PROCESS_TYPE,
        "version": DEFERRED_SCHEMA_VERSION,
        "registration_id": "reg-token-1",
        "provider": "microsoft",
        "uid": "microsoft-uid-1",
        "app_client_id": "microsoft-client",
        "extra_data": {"email": "person@example.com"},
        "first_name": "Ada",
        "last_name": "Lovelace",
        "email": "person@example.com",
        "company_name": "Solar Co",
        "invitation_id": None,
        "invitation_digest": None,
        "language": "tr",
        "terms_version": TERMS_VERSION.isoformat(),
        "created_at": now,
        "expires_at": now + 600,
    }


def _valid_session(now: float) -> dict[str, Any]:
    payload = _valid_payload(now)
    return {
        LOGIN_SESSION_KEY: {
            "user_pk": None,
            "email": "person@example.com",
            "signup": True,
            "initiated_at": now,
            "state": {
                "stages": {"current": "verify_email"},
                DEFERRED_STATE_KEY: payload,
            },
        },
        EMAIL_VERIFICATION_CODE_SESSION_KEY: {
            "at": now,
            "failed_attempts": 0,
            "resend_count": 0,
            "change_count": 0,
            "email": "person@example.com",
            "code": "ABCD-1234",
            "type": DEFERRED_PROCESS_TYPE,
            "version": DEFERRED_SCHEMA_VERSION,
            "registration_id": "reg-token-1",
            "expires_at": now + 600,
        },
    }


def test_parse_deferred_payload_accepts_company_or_invitation_only() -> None:
    now = 1_700_000_000.0
    company = parse_deferred_payload(_valid_payload(now))
    assert company is not None
    assert (company.email, company.company_name, company.invitation_id) == (
        "person@example.com",
        "Solar Co",
        None,
    )

    invited_raw = _valid_payload(now) | {
        "company_name": None,
        "invitation_id": 42,
        "invitation_digest": "a" * 64,
    }
    invited = parse_deferred_payload(invited_raw)
    assert invited is not None
    assert (invited.company_name, invited.invitation_id, invited.invitation_digest) == (
        None,
        42,
        "a" * 64,
    )

    both_raw = invited_raw | {"company_name": "Solar Co"}
    neither_raw = _valid_payload(now) | {"company_name": None}
    bad_extra = _valid_payload(now) | {"extra_data": {"email": "a@example.com", "token": "secret"}}
    bad_version = _valid_payload(now) | {"version": 99}
    bool_version = _valid_payload(now) | {"version": True}
    float_version = _valid_payload(now) | {"version": 1.0}
    bad_type = _valid_payload(now) | {"type": "other"}
    assert parse_deferred_payload(both_raw) is None
    assert parse_deferred_payload(neither_raw) is None
    assert parse_deferred_payload(bad_extra) is None
    assert parse_deferred_payload(bad_version) is None
    assert parse_deferred_payload(bool_version) is None
    assert parse_deferred_payload(float_version) is None
    assert parse_deferred_payload(bad_type) is None


def test_generic_userless_login_state_is_never_treated_as_deferred() -> None:
    now = time.time()
    request = _request(
        {
            LOGIN_SESSION_KEY: {
                "user_pk": None,
                "email": "person@example.com",
                "signup": True,
                "initiated_at": now,
                "state": {"stages": {"current": "verify_email"}},
            },
            EMAIL_VERIFICATION_CODE_SESSION_KEY: {
                "at": now,
                "failed_attempts": 0,
                "resend_count": 0,
                "change_count": 0,
                "email": "person@example.com",
                "code": "ABCD-1234",
            },
        }
    )
    assert not has_deferred_provider_signup_marker(request)
    assert active_deferred_provider_signup(request, now=now) is None


@override_settings(SOCIALACCOUNT_PROVIDERS=PROVIDERS)
def test_active_deferred_provider_signup_checks_expiry_binding_provider_and_terms(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = 1_700_000_000.0
    request = _request(_valid_session(now))
    assert active_deferred_provider_signup(request, now=now + 599) is not None
    assert active_deferred_provider_signup(request, now=now + 601) is None

    mismatch = _valid_session(now)
    mismatch[EMAIL_VERIFICATION_CODE_SESSION_KEY]["registration_id"] = "other-tab"
    assert active_deferred_provider_signup(_request(mismatch), now=now + 10) is None

    for bad_code_version in (True, 1.0):
        invalid_version = _valid_session(now)
        invalid_version[EMAIL_VERIFICATION_CODE_SESSION_KEY]["version"] = bad_code_version
        assert active_deferred_provider_signup(_request(invalid_version), now=now + 10) is None

    bad_state = _valid_session(now)
    bad_state[LOGIN_SESSION_KEY]["state"] = "not-a-dict"
    assert active_deferred_provider_signup(_request(bad_state), now=now + 10) is None

    bad_email = _valid_session(now)
    bad_email[EMAIL_VERIFICATION_CODE_SESSION_KEY]["email"] = "other@example.com"
    assert active_deferred_provider_signup(_request(bad_email), now=now + 10) is None

    bad_attempts = _valid_session(now)
    bad_attempts[EMAIL_VERIFICATION_CODE_SESSION_KEY]["failed_attempts"] = 3
    assert active_deferred_provider_signup(_request(bad_attempts), now=now + 10) is None

    bad_time = _valid_session(now)
    bad_time[EMAIL_VERIFICATION_CODE_SESSION_KEY]["at"] = float("nan")
    assert active_deferred_provider_signup(_request(bad_time), now=now + 10) is None

    bad_client_id = _valid_session(now)
    bad_client_id[LOGIN_SESSION_KEY]["state"][DEFERRED_STATE_KEY]["app_client_id"] = "rotated"
    assert active_deferred_provider_signup(_request(bad_client_id), now=now + 10) is None

    with override_settings(SOCIALACCOUNT_PROVIDERS={}):
        assert active_deferred_provider_signup(request, now=now + 10) is None

    monkeypatch.setattr("pyracast.accounts.provider_signup.TERMS_VERSION", date(2027, 1, 1))
    assert active_deferred_provider_signup(request, now=now + 10) is None


@override_settings(SOCIALACCOUNT_PROVIDERS=PROVIDERS)
def test_discard_stale_clears_expired_deferred_login_and_code_together() -> None:
    old = time.time() - 605
    request = _request(_valid_session(old))
    assert has_deferred_provider_signup_marker(request)

    discard_stale_deferred_provider_signup(request)

    assert LOGIN_SESSION_KEY not in request.session
    assert EMAIL_VERIFICATION_CODE_SESSION_KEY not in request.session


@override_settings(SOCIALACCOUNT_PROVIDERS=PROVIDERS)
def test_discard_stale_preserves_newer_mfa_login_stage_when_old_deferred_code_remains() -> None:
    now = time.time()
    mfa_login = {
        "user_pk": "1",
        "email": "member@example.com",
        "signup": False,
        "initiated_at": now,
        "state": {"stages": {"current": "mfa_authenticate"}},
    }
    auth_records = [{"method": "password", "at": now}]
    session_data = {
        LOGIN_SESSION_KEY: mfa_login,
        "account_authentication_methods": auth_records,
        EMAIL_VERIFICATION_CODE_SESSION_KEY: _valid_session(now)[
            EMAIL_VERIFICATION_CODE_SESSION_KEY
        ],
    }
    request = _request(session_data)

    discard_stale_deferred_provider_signup(request)

    assert EMAIL_VERIFICATION_CODE_SESSION_KEY not in request.session
    assert request.session[LOGIN_SESSION_KEY] == mfa_login
    assert request.session["account_authentication_methods"] == auth_records


@override_settings(SOCIALACCOUNT_PROVIDERS=PROVIDERS)
def test_registration_id_binding_rejects_mismatched_and_non_ascii_values() -> None:
    now = time.time()
    request = _request({"socialaccount_sociallogin": {"state": {}}})
    reg_id = bind_pending_provider_signup(request)
    assert reg_id is not None
    assert request.session["socialaccount_sociallogin"]["state"][REGISTRATION_ID_KEY] == reg_id
    assert matches_pending_provider_signup(request, reg_id)
    assert not matches_pending_provider_signup(request, "wrong-id")
    assert not matches_pending_provider_signup(request, "non-ascii-\u0131\u011f")
    assert not matches_pending_provider_signup(request, "")
    assert not matches_pending_provider_signup(request, None)
    assert active_registration_id(request) == reg_id

    deferred_request = _request(_valid_session(now))
    assert matches_deferred_provider_signup(deferred_request, "reg-token-1")
    assert not matches_deferred_provider_signup(deferred_request, "stale-id")
    assert not matches_deferred_provider_signup(deferred_request, "non-ascii-\u0131\u011f")
    assert not matches_deferred_provider_signup(deferred_request, None)
    assert active_registration_id(deferred_request) == "reg-token-1"


def test_provider_email_authority_requires_exact_authoritative_google_match() -> None:
    assert authoritative_provider_email("google", "owner@gmail.com", {})
    assert authoritative_provider_email("google", "owner@corp.example", {"hd": "corp.example"})
    assert not authoritative_provider_email("google", "owner@corp.example", {})
    assert not authoritative_provider_email("microsoft", "owner@gmail.com", {"hd": "gmail.com"})

    google_login = SocialLogin(
        account=SocialAccount(provider="google", uid="g-1"),
        email_addresses=[EmailAddress(email="owner@gmail.com", verified=True)],
    )
    assert is_vouched_provider_email(google_login, "OWNER@gmail.com")
    assert not is_vouched_provider_email(google_login, "o.wner@gmail.com")
    assert not is_vouched_provider_email(google_login, "owner+alias@gmail.com")
    assert not is_vouched_provider_email(google_login, "other@gmail.com")

    microsoft_login = SocialLogin(
        account=SocialAccount(provider="microsoft", uid="m-1"),
        email_addresses=[EmailAddress(email="owner@gmail.com", verified=True)],
    )
    assert not is_vouched_provider_email(microsoft_login, "owner@gmail.com")


def test_erasure_session_matching_covers_deferred_provider_registration() -> None:
    now = time.time()
    session_data = _valid_session(now)
    assert deferred_profile_names(session_data) == ("Ada", "Lovelace")
    assert deferred_profile_names({LOGIN_SESSION_KEY: {"state": "bad"}}) is None
    assert deferred_profile_names({LOGIN_SESSION_KEY: {"state": {}}}) is None
    assert (
        deferred_profile_names(
            {
                LOGIN_SESSION_KEY: {
                    "state": {
                        DEFERRED_STATE_KEY: {
                            "type": DEFERRED_PROCESS_TYPE,
                            "first_name": 1,
                            "last_name": "Lovelace",
                        }
                    }
                }
            }
        )
        is None
    )
    account_same_name = User(pk=7, first_name="Ada", last_name="Lovelace")
    account_other = User(pk=8, first_name="Grace", last_name="Hopper")
    account_partial_name = User(pk=9, first_name="", last_name="Lovelace")
    assert _holds_flow_of(session_data, account_same_name, set())
    assert _holds_flow_of(session_data, account_other, {"person@example.com"})
    assert not _holds_flow_of(session_data, account_other, {"other@example.com"})
    assert not _holds_flow_of(session_data, account_partial_name, set())


@override_settings(SOCIALACCOUNT_PROVIDERS=PROVIDERS)
def test_deferred_helpers_handle_malformed_and_stale_inputs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    connect_deferred_signup_cleanup()
    connect_deferred_signup_cleanup()

    # Login-only deferred state clears cleanly without touching missing code key.
    now = time.time()
    login_only = _request({LOGIN_SESSION_KEY: _valid_session(now)[LOGIN_SESSION_KEY]})
    abort_deferred_provider_signup(login_only)
    assert LOGIN_SESSION_KEY not in login_only.session

    # Pending signup binding handles absent session entry, non-dict state, and minting on demand.
    empty = _request({})
    assert bind_pending_provider_signup(empty) is None
    assert ensure_pending_registration_id(empty) is None

    malformed_state = _request({"socialaccount_sociallogin": {"state": "bad"}})
    minted = ensure_pending_registration_id(malformed_state)
    assert minted is not None
    assert isinstance(malformed_state.session["socialaccount_sociallogin"]["state"], dict)

    # Response helper ignores non-JSON and non-object payloads.
    raw_text = HttpResponse(b"plain text")
    assert with_registration_id(raw_text, "reg-1").content == b"plain text"
    json_list = HttpResponse(b"[1, 2]")
    assert with_registration_id(json_list, "reg-1").content == b"[1, 2]"

    # Provider label falls back cleanly and start_deferred refuses unavailable providers.
    with override_settings(SOCIALACCOUNT_PROVIDERS={}):
        assert _provider_label(empty, "microsoft") == "Microsoft"
        login = SocialLogin(
            user=User(),
            account=SocialAccount(provider="microsoft", uid="ms-disabled"),
        )
        req = _request({"socialaccount_sociallogin": {"state": {}}})
        disabled = start_deferred_provider_signup(
            req,
            login,
            email="person@example.com",
            company_name="Solar",
            invitation=None,
            invitation_token=None,
        )
        assert disabled.status_code == 409
        assert "socialaccount_sociallogin" not in req.session

    # Expired deferred state is aborted cleanly by resend, completion, and headless views.
    expired_req = _request(_valid_session(now - 605))
    assert resend_deferred_provider_signup(expired_req).status_code == 409
    assert LOGIN_SESSION_KEY not in expired_req.session

    verify_view = headless.VerifyEmailView.as_api_view(client=HeadlessClient.BROWSER)
    expired_verify_req = _request(_valid_session(now - 605))
    assert verify_view(expired_verify_req).status_code == 409
    assert LOGIN_SESSION_KEY not in expired_verify_req.session

    resend_view = headless.ResendEmailVerificationCodeView.as_api_view(
        client=HeadlessClient.BROWSER
    )
    expired_resend_req = _request(_valid_session(now - 605))
    assert resend_view(expired_resend_req).status_code == 409
    assert LOGIN_SESSION_KEY not in expired_resend_req.session

    # complete_deferred_provider_signup rejects expired sessions and mismatched process state.
    expired_complete_req = _request(_valid_session(now - 605))
    expired_process = EmailVerificationProcess(
        request=expired_complete_req,
        state=expired_complete_req.session[EMAIL_VERIFICATION_CODE_SESSION_KEY],
    )
    with pytest.raises(DeferredSignupUnavailableError):
        complete_deferred_provider_signup(expired_complete_req, expired_process)

    valid_req = _request(_valid_session(now))
    mismatched_process = EmailVerificationProcess(
        request=valid_req,
        state={
            **valid_req.session[EMAIL_VERIFICATION_CODE_SESSION_KEY],
            "registration_id": "other-id",
        },
    )
    with pytest.raises(DeferredSignupUnavailableError):
        complete_deferred_provider_signup(valid_req, mismatched_process)

    # Unrelated DomainError propagates from VerifyEmailView._complete_deferred.
    def unexpected_domain_error(*_args: Any, **_kwargs: Any) -> Any:
        raise DomainError(ErrorCode.CONFLICT)

    monkeypatch.setattr(headless, "complete_deferred_provider_signup", unexpected_domain_error)
    monkeypatch.setattr(transaction, "atomic", lambda: _NoopAtomic())
    with pytest.raises(DomainError) as raised:
        headless.VerifyEmailView()._complete_deferred(valid_req, mismatched_process)
    assert raised.value.code == ErrorCode.CONFLICT


class _NoopAtomic:
    def __enter__(self) -> None:
        return None

    def __exit__(self, *_args: Any) -> None:
        return None


@pytest.mark.parametrize(
    ("validity_seconds", "queue_delay_seconds", "expected"),
    [
        (600, 0, "This code expires in 10 minutes. Do not share it."),
        (600, 1, "This code expires in 10 minutes. Do not share it."),
        (535, 0, "This code expires in 9 minutes. Do not share it."),
        (60, 0, "This code expires in 1 minute. Do not share it."),
        (90, 70, "This code expires in less than a minute. Do not share it."),
        (30, 0, "This code expires in less than a minute. Do not share it."),
    ],
)
def test_provider_verification_mail_reports_remaining_validity(
    monkeypatch: pytest.MonkeyPatch,
    validity_seconds: int,
    queue_delay_seconds: int,
    expected: str,
) -> None:
    monkeypatch.setattr(account_mail, "_address_owner", lambda _address: None)
    created_at = datetime(2026, 12, 29, 12, 0, tzinfo=UTC)
    sent_at = created_at + timedelta(seconds=queue_delay_seconds)
    outbound = OutboundMail(
        kind=OutboundMailKind.EMAIL_CONFIRMATION_SIGNUP,
        recipient="person@example.com",
        language="en",
        owner_language=False,
        context={"provider": "Microsoft"},
        created_at=created_at,
        available_at=created_at,
        expires_at=created_at + timedelta(seconds=validity_seconds),
    )

    message = account_mail.compose_account_mail(outbound, "ABCD-1234", now=sent_at)

    assert isinstance(message, EmailMultiAlternatives)
    html_body = str(message.alternatives[0][0])
    assert expected in str(message.body)
    assert expected in html_body
    if validity_seconds - queue_delay_seconds < 570:
        assert "10 minutes" not in str(message.body)
        assert "10 minutes" not in html_body
