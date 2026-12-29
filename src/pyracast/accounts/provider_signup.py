import hmac
import json
import math
import re
import secrets
import time
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, TypeGuard, cast

from allauth.account import signals as account_signals
from allauth.account.adapter import get_adapter as get_account_adapter
from allauth.account.app_settings import EmailVerificationMethod
from allauth.account.internal.flows.email_verification import (
    consume_email_verification_rate_limit,
    handle_verification_email_rate_limit,
)
from allauth.account.internal.flows.email_verification_by_code import (
    EMAIL_VERIFICATION_CODE_SESSION_KEY,
    EmailVerificationProcess,
)
from allauth.account.internal.flows.login import clear_authentication_records
from allauth.account.internal.flows.manage_email import email_already_exists
from allauth.account.internal.stagekit import LOGIN_SESSION_KEY, clear_login, stash_login
from allauth.account.models import EmailAddress, Login
from allauth.account.stages import EmailVerificationStage, LoginStageController
from allauth.headless.base.response import (
    AuthenticationResponse,
    ConflictResponse,
    RateLimitResponse,
)
from allauth.headless.internal.restkit.response import APIResponse
from allauth.socialaccount.adapter import get_adapter as get_social_adapter
from allauth.socialaccount.internal.flows.signup import (
    clear_pending_signup,
    complete_social_signup,
)
from allauth.socialaccount.models import SocialAccount, SocialLogin
from allauth.socialaccount.providers.base.constants import AuthProcess
from django.conf import settings
from django.contrib.auth.models import User
from django.http import HttpRequest, HttpResponse
from django.utils import timezone, translation

from pyracast.accounts.addresses import is_plain
from pyracast.accounts.invitations import invitation_digest, lock_pending_invitation
from pyracast.accounts.mail_intents import enqueue_mail
from pyracast.accounts.models import Language, OutboundMailKind, WorkspaceInvitation
from pyracast.accounts.operations import register_account
from pyracast.accounts.processes import (
    PROVIDER_SIGNUP_SESSION_KEY,
    lock_account,
    lock_registration_email,
    register_stale_discarder,
)
from pyracast.accounts.session_cookie import persist
from pyracast.accounts.social import UnavailableSocialAppError
from pyracast.accounts.terms import TERMS_VERSION

DEFERRED_STATE_KEY = "pyracast_provider_signup"
DEFERRED_PROCESS_TYPE = "deferred_provider_signup"
DEFERRED_SCHEMA_VERSION = 1
REGISTRATION_ID_KEY = "pyracast_registration_id"
REGISTRATION_ID_FIELD = "registration_id"
_HEX_DIGEST = re.compile(r"^[0-9a-f]{64}$")
_REGISTRATION_ID = re.compile(r"^[A-Za-z0-9_-]{1,64}$")


class DeferredSignupUnavailableError(Exception):
    pass


@dataclass(frozen=True)
class DeferredProviderSignup:
    registration_id: str
    provider: str
    uid: str
    app_client_id: str | None
    provider_email: str
    first_name: str
    last_name: str
    email: str
    company_name: str | None
    invitation_id: int | None
    invitation_digest: str | None
    language: str
    terms_version: str
    created_at: float
    expires_at: float


def _is_finite_number(value: object) -> TypeGuard[int | float]:
    return (
        isinstance(value, int | float)
        and not isinstance(value, bool)
        and math.isfinite(float(value))
    )


def _is_nonempty_str(value: object) -> TypeGuard[str]:
    return isinstance(value, str) and bool(value)


def _is_strict_int(value: object) -> TypeGuard[int]:
    return isinstance(value, int) and not isinstance(value, bool)


def _is_registration_id(value: object) -> TypeGuard[str]:
    return isinstance(value, str) and bool(_REGISTRATION_ID.fullmatch(value))


def parse_deferred_payload(raw: object) -> DeferredProviderSignup | None:
    if not isinstance(raw, Mapping):
        return None
    version = raw.get("version")
    if (
        raw.get("type") != DEFERRED_PROCESS_TYPE
        or not _is_strict_int(version)
        or version != DEFERRED_SCHEMA_VERSION
    ):
        return None
    registration_id = raw.get("registration_id")
    provider = raw.get("provider")
    uid = raw.get("uid")
    app_client_id = raw.get("app_client_id")
    extra_data = raw.get("extra_data")
    first_name = raw.get("first_name")
    last_name = raw.get("last_name")
    email = raw.get("email")
    company_name = raw.get("company_name")
    invitation_id = raw.get("invitation_id")
    inv_digest = raw.get("invitation_digest")
    language = raw.get("language")
    terms_version = raw.get("terms_version")
    created_at = raw.get("created_at")
    expires_at = raw.get("expires_at")
    if not (
        _is_registration_id(registration_id)
        and _is_nonempty_str(provider)
        and _is_nonempty_str(uid)
        and (app_client_id is None or _is_nonempty_str(app_client_id))
        and isinstance(extra_data, Mapping)
        and set(extra_data) == {"email"}
        and isinstance(extra_data.get("email"), str)
        and isinstance(first_name, str)
        and isinstance(last_name, str)
        and _is_nonempty_str(email)
        and email == email.strip().lower()
        and is_plain(email)
        and isinstance(language, str)
        and language in Language.values
        and _is_nonempty_str(terms_version)
        and _is_finite_number(created_at)
        and _is_finite_number(expires_at)
        and float(expires_at) > float(created_at)
    ):
        return None
    has_company = _is_nonempty_str(company_name) and invitation_id is None and inv_digest is None
    has_invitation = (
        company_name is None
        and _is_strict_int(invitation_id)
        and isinstance(inv_digest, str)
        and bool(_HEX_DIGEST.fullmatch(inv_digest))
    )
    if not (has_company or has_invitation):
        return None
    return DeferredProviderSignup(
        registration_id=registration_id,
        provider=provider,
        uid=uid,
        app_client_id=app_client_id,
        provider_email=cast(str, extra_data["email"]),
        first_name=first_name,
        last_name=last_name,
        email=email,
        company_name=cast(str | None, company_name),
        invitation_id=cast(int | None, invitation_id),
        invitation_digest=cast(str | None, inv_digest),
        language=language,
        terms_version=terms_version,
        created_at=float(created_at),
        expires_at=float(expires_at),
    )


def deferred_profile_names(session_data: Mapping[str, Any]) -> tuple[str, str] | None:
    login_data = session_data.get(LOGIN_SESSION_KEY)
    if not isinstance(login_data, Mapping):
        return None
    state = login_data.get("state")
    if not isinstance(state, Mapping):
        return None
    raw = state.get(DEFERRED_STATE_KEY)
    if not isinstance(raw, Mapping) or raw.get("type") != DEFERRED_PROCESS_TYPE:
        return None
    first = raw.get("first_name")
    last = raw.get("last_name")
    if isinstance(first, str) and isinstance(last, str):
        return first, last
    return None


def _has_deferred_login(request: HttpRequest) -> bool:
    login_data = request.session.get(LOGIN_SESSION_KEY)
    if not isinstance(login_data, dict):
        return False
    state = login_data.get("state")
    return isinstance(state, dict) and DEFERRED_STATE_KEY in state


def _has_deferred_code(request: HttpRequest) -> bool:
    code_state = request.session.get(EMAIL_VERIFICATION_CODE_SESSION_KEY)
    return isinstance(code_state, dict) and code_state.get("type") == DEFERRED_PROCESS_TYPE


def has_deferred_provider_signup_marker(request: HttpRequest) -> bool:
    return _has_deferred_login(request) or _has_deferred_code(request)


def _provider_app_available(request: HttpRequest, provider: str, client_id: str | None) -> bool:
    if provider not in settings.SOCIALACCOUNT_PROVIDERS:
        return False
    try:
        get_social_adapter(request).get_app(request, provider, client_id=client_id)
    except UnavailableSocialAppError, ValueError:
        return False
    return True


def active_deferred_provider_signup(
    request: HttpRequest, *, now: float | None = None
) -> DeferredProviderSignup | None:
    login_data = request.session.get(LOGIN_SESSION_KEY)
    code_state = request.session.get(EMAIL_VERIFICATION_CODE_SESSION_KEY)
    if not isinstance(login_data, dict) or not isinstance(code_state, dict):
        return None
    if login_data.get("user_pk") is not None or code_state.get("user_id") is not None:
        return None
    state = login_data.get("state")
    if not isinstance(state, dict):
        return None
    deferred = parse_deferred_payload(state.get(DEFERRED_STATE_KEY))
    if deferred is None:
        return None
    code_version = code_state.get("version")
    if (
        code_state.get("type") != DEFERRED_PROCESS_TYPE
        or not _is_strict_int(code_version)
        or code_version != DEFERRED_SCHEMA_VERSION
    ):
        return None
    code_reg_id = code_state.get("registration_id")
    if not _is_registration_id(code_reg_id) or not hmac.compare_digest(
        code_reg_id, deferred.registration_id
    ):
        return None
    if code_state.get("email") != deferred.email or not _is_nonempty_str(code_state.get("code")):
        return None
    failed_attempts = code_state.get("failed_attempts")
    resend_count = code_state.get("resend_count")
    if not (
        _is_strict_int(failed_attempts)
        and 0 <= failed_attempts < settings.ACCOUNT_EMAIL_VERIFICATION_BY_CODE_MAX_ATTEMPTS
        and _is_strict_int(resend_count)
        and resend_count >= 0
    ):
        return None
    code_at = code_state.get("at")
    code_expires = code_state.get("expires_at")
    initiated_at = login_data.get("initiated_at")
    if not (
        _is_finite_number(code_at)
        and _is_finite_number(code_expires)
        and _is_finite_number(initiated_at)
    ):
        return None
    current = time.time() if now is None else now
    if (
        current >= deferred.expires_at
        or current >= float(code_expires)
        or current - float(code_at) > settings.ACCOUNT_EMAIL_VERIFICATION_BY_CODE_TIMEOUT
        or current - float(initiated_at) > settings.ACCOUNT_LOGIN_TIMEOUT
    ):
        return None
    if deferred.terms_version != TERMS_VERSION.isoformat():
        return None
    if not _provider_app_available(request, deferred.provider, deferred.app_client_id):
        return None
    return deferred


def abort_deferred_provider_signup(request: HttpRequest) -> None:
    # Remove only the keys belonging to the deferred registration so a newer login stage
    # (for example, an MFA challenge for an existing account) stays intact.
    if _has_deferred_code(request):
        request.session.pop(EMAIL_VERIFICATION_CODE_SESSION_KEY, None)
    if _has_deferred_login(request):
        clear_login(request)


def clear_deferred_provider_signup(request: HttpRequest) -> None:
    if has_deferred_provider_signup_marker(request):
        abort_deferred_provider_signup(request)


def discard_stale_deferred_provider_signup(request: HttpRequest) -> None:
    if (
        has_deferred_provider_signup_marker(request)
        and active_deferred_provider_signup(request) is None
    ):
        abort_deferred_provider_signup(request)


def connect_deferred_signup_cleanup() -> None:
    register_stale_discarder(discard_stale_deferred_provider_signup)


def issue_registration_id() -> str:
    return secrets.token_urlsafe(24)


def bind_pending_provider_signup(request: HttpRequest) -> str | None:
    pending = request.session.get(PROVIDER_SIGNUP_SESSION_KEY)
    if not isinstance(pending, dict):
        return None
    state = pending.get("state")
    if not isinstance(state, dict):
        state = {}
        pending["state"] = state
    registration_id = issue_registration_id()
    state[REGISTRATION_ID_KEY] = registration_id
    request.session[PROVIDER_SIGNUP_SESSION_KEY] = pending
    request.session.modified = True
    return registration_id


def ensure_pending_registration_id(request: HttpRequest) -> str | None:
    pending = request.session.get(PROVIDER_SIGNUP_SESSION_KEY)
    if not isinstance(pending, dict):
        return None
    state = pending.get("state")
    if isinstance(state, dict) and _is_registration_id(state.get(REGISTRATION_ID_KEY)):
        return cast(str, state[REGISTRATION_ID_KEY])
    return bind_pending_provider_signup(request)


def matches_pending_provider_signup(request: HttpRequest, provided: object) -> bool:
    if not _is_registration_id(provided):
        return False
    expected = ensure_pending_registration_id(request)
    return expected is not None and hmac.compare_digest(provided, expected)


def matches_deferred_provider_signup(request: HttpRequest, provided: object) -> bool:
    if not _is_registration_id(provided):
        return False
    deferred = active_deferred_provider_signup(request)
    return deferred is not None and hmac.compare_digest(provided, deferred.registration_id)


def active_registration_id(request: HttpRequest) -> str | None:
    if (deferred := active_deferred_provider_signup(request)) is not None:
        return deferred.registration_id
    if PROVIDER_SIGNUP_SESSION_KEY in request.session:
        return ensure_pending_registration_id(request)
    return None


def with_registration_id(response: HttpResponse, registration_id: str | None) -> HttpResponse:
    if not registration_id or not response.content:
        return response
    try:
        payload = json.loads(response.content)
    except UnicodeDecodeError, json.JSONDecodeError:
        return response
    if not isinstance(payload, dict):
        return response
    payload.setdefault("meta", {})[REGISTRATION_ID_FIELD] = registration_id
    response.content = json.dumps(payload)
    return response


def _request_language() -> str:
    language = translation.get_language()
    return str(Language(language) if language in Language.values else Language.EN)


def _provider_label(request: HttpRequest, provider_id: str) -> str:
    try:
        return str(get_social_adapter(request).get_provider(request, provider_id).name)
    except UnavailableSocialAppError, ValueError:
        return provider_id.title()


def _enqueue_provider_verification_mail(
    request: HttpRequest,
    *,
    email: str,
    provider: str,
    language: str,
    code: str,
    now: datetime,
    expires_at: datetime,
) -> None:
    enqueue_mail(
        OutboundMailKind.EMAIL_CONFIRMATION_SIGNUP,
        email,
        language=language,
        owner_language=False,
        context={"provider": _provider_label(request, provider)},
        code=code,
        expires_at=expires_at,
        now=now,
    )


def start_deferred_provider_signup(
    request: HttpRequest,
    sociallogin: SocialLogin,
    *,
    email: str,
    company_name: str | None,
    invitation: WorkspaceInvitation | None,
    invitation_token: str | None,
) -> HttpResponse:
    provider = sociallogin.account.provider
    uid = sociallogin.account.uid
    try:
        app = get_social_adapter(request).get_app(request, provider)
    except UnavailableSocialAppError, ValueError:
        clear_pending_signup(request)
        return ConflictResponse(request)
    if SocialAccount.objects.filter(provider=provider, uid=uid).exists():
        clear_pending_signup(request)
        return ConflictResponse(request)
    normalized = email.strip().lower()
    handle_verification_email_rate_limit(request, normalized)
    registration_id = ensure_pending_registration_id(request) or issue_registration_id()
    now_dt = timezone.now()
    now_ts = time.time()
    timeout = settings.ACCOUNT_EMAIL_VERIFICATION_BY_CODE_TIMEOUT
    expires_ts = now_ts + timeout
    expires_dt = now_dt + timedelta(seconds=timeout)
    code = get_account_adapter(request).generate_email_verification_code()
    language = _request_language()
    provider_email = str(sociallogin.account.extra_data.get("email") or "")
    first_name = str(getattr(sociallogin.user, "first_name", "") or "")
    last_name = str(getattr(sociallogin.user, "last_name", "") or "")
    if invitation is not None and invitation_token:
        stored_company: str | None = None
        invitation_id: int | None = invitation.pk
        inv_digest: str | None = invitation_digest(invitation_token)
    else:
        stored_company = company_name
        invitation_id = None
        inv_digest = None
    deferred_payload: dict[str, Any] = {
        "type": DEFERRED_PROCESS_TYPE,
        "version": DEFERRED_SCHEMA_VERSION,
        "registration_id": registration_id,
        "provider": provider,
        "uid": uid,
        "app_client_id": app.client_id or None,
        "extra_data": {"email": provider_email},
        "first_name": first_name,
        "last_name": last_name,
        "email": normalized,
        "company_name": stored_company,
        "invitation_id": invitation_id,
        "invitation_digest": inv_digest,
        "language": language,
        "terms_version": TERMS_VERSION.isoformat(),
        "created_at": now_ts,
        "expires_at": expires_ts,
    }
    code_state: dict[str, Any] = {
        "at": now_ts,
        "failed_attempts": 0,
        "resend_count": 0,
        "change_count": 0,
        "email": normalized,
        "code": code,
        "type": DEFERRED_PROCESS_TYPE,
        "version": DEFERRED_SCHEMA_VERSION,
        "registration_id": registration_id,
        "expires_at": expires_ts,
    }
    clear_pending_signup(request)
    clear_deferred_provider_signup(request)
    clear_authentication_records(request)
    login = Login(
        user=None,
        email_verification=EmailVerificationMethod.MANDATORY,
        email=normalized,
        signup=True,
        state={DEFERRED_STATE_KEY: deferred_payload},
        initiated_at=now_ts,
    )
    LoginStageController(request, login).set_current(EmailVerificationStage.key)
    stash_login(request, login)
    request.session[EMAIL_VERIFICATION_CODE_SESSION_KEY] = code_state
    request.session.modified = True
    _enqueue_provider_verification_mail(
        request,
        email=normalized,
        provider=provider,
        language=language,
        code=code,
        now=now_dt,
        expires_at=expires_dt,
    )
    return AuthenticationResponse(request)


def resend_deferred_provider_signup(request: HttpRequest) -> HttpResponse:
    now_dt = timezone.now()
    now_ts = time.time()
    deferred = active_deferred_provider_signup(request, now=now_ts)
    code_state = request.session.get(EMAIL_VERIFICATION_CODE_SESSION_KEY)
    if deferred is None or not isinstance(code_state, dict):
        abort_deferred_provider_signup(request)
        persist(request)
        return ConflictResponse(request)
    if code_state["resend_count"] >= settings.ACCOUNT_EMAIL_VERIFICATION_SUPPORTS_RESEND:
        return ConflictResponse(request)
    remaining = deferred.expires_at - now_ts
    if not consume_email_verification_rate_limit(request, deferred.email):
        return RateLimitResponse(request)
    new_code = get_account_adapter(request).generate_email_verification_code()
    updated = {
        **code_state,
        "code": new_code,
        "resend_count": int(code_state["resend_count"]) + 1,
    }
    request.session[EMAIL_VERIFICATION_CODE_SESSION_KEY] = updated
    request.session.modified = True
    _enqueue_provider_verification_mail(
        request,
        email=deferred.email,
        provider=deferred.provider,
        language=deferred.language,
        code=new_code,
        now=now_dt,
        expires_at=now_dt + timedelta(seconds=remaining),
    )
    persist(request)
    return APIResponse(request)


def complete_deferred_provider_signup(
    request: HttpRequest, process: EmailVerificationProcess
) -> HttpResponse:
    deferred = active_deferred_provider_signup(request)
    if deferred is None:
        raise DeferredSignupUnavailableError
    if (
        process.state.get("type") != DEFERRED_PROCESS_TYPE
        or process.state.get("email") != deferred.email
        or not _is_registration_id(process.state.get("registration_id"))
        or not hmac.compare_digest(process.state["registration_id"], deferred.registration_id)
    ):
        raise DeferredSignupUnavailableError
    lock_registration_email(deferred.email, exclusive=True)
    _, exists = email_already_exists(deferred.email)
    if exists:
        raise DeferredSignupUnavailableError
    if SocialAccount.objects.filter(provider=deferred.provider, uid=deferred.uid).exists():
        raise DeferredSignupUnavailableError
    if deferred.invitation_id is not None:
        lock_pending_invitation(
            deferred.invitation_id,
            cast(str, deferred.invitation_digest),
            deferred.email,
        )
    account_adapter = get_account_adapter(request)
    user = User(
        first_name=deferred.first_name,
        last_name=deferred.last_name,
        email=deferred.email,
    )
    user.set_unusable_password()
    account_adapter.populate_username(request, user)
    user.save()
    email_address = EmailAddress.objects.create(
        user=user,
        email=deferred.email,
        primary=True,
        verified=True,
    )
    EmailAddress.objects.fill_cache_for_user(user, [email_address])
    social_account = SocialAccount.objects.create(
        user=user,
        provider=deferred.provider,
        uid=deferred.uid,
        extra_data={"email": deferred.provider_email},
    )
    register_account(user, language=deferred.language, workspace_name=deferred.company_name)
    lock_account(user.pk)
    account_signals.email_confirmed.send(
        sender=EmailAddress,
        request=request,
        email_address=email_address,
    )
    abort_deferred_provider_signup(request)
    sociallogin = SocialLogin(
        user=user,
        account=social_account,
        email_addresses=[email_address],
    )
    sociallogin.state = {"process": AuthProcess.LOGIN}
    return cast(HttpResponse, complete_social_signup(request, sociallogin))
