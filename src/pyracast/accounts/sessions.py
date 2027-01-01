import math
import time
from collections.abc import Callable, Collection, Mapping
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from typing import Any, cast

from allauth.account import signals as account_signals
from allauth.mfa import signals as mfa_signals
from allauth.socialaccount import signals as social_signals
from allauth.socialaccount.models import SocialAccount
from allauth.usersessions.models import UserSession
from django.conf import settings
from django.contrib.auth import signals as auth_signals
from django.contrib.auth.base_user import AbstractBaseUser
from django.contrib.auth.models import User
from django.contrib.sessions.backends.base import SessionBase
from django.contrib.sessions.exceptions import SessionInterrupted
from django.contrib.sessions.models import Session
from django.db import connection, transaction
from django.dispatch import Signal
from django.http import HttpRequest

from pyracast.accounts.audit import SecurityEvent, record_security_event
from pyracast.accounts.models import SupportClosing
from pyracast.accounts.processes import record_authority
from pyracast.accounts.session_tag import issue_tag
from pyracast.accounts.support import close, session_visit

# Seconds between two writes of a session's activity marker and its device record.
ACTIVITY_REFRESH_SECONDS = 60
# Seconds between two writes of an account's durable last-use timestamp.
LAST_USED_REFRESH_SECONDS = 60 * 60
DEVICE_MARKER = "device_session_key"
LAST_USED_MARKER = "last_used_recorded_at"


class ExpiryReason(StrEnum):
    ABSOLUTE = "absolute"
    IDLE = "idle"
    INVALID_MARKER = "invalid_marker"


def idle_seconds() -> int:
    return settings.PYRACAST_SESSION_IDLE_SECONDS


def absolute_end(session: SessionBase) -> datetime:
    started = float(session["authenticated_at"])
    return datetime.fromtimestamp(started + settings.PYRACAST_SESSION_ABSOLUTE_SECONDS, UTC)


def start_session(*, request: HttpRequest, user: AbstractBaseUser, **_kwargs: Any) -> None:
    now = time.time()
    request.session["authenticated_at"] = now
    request.session["last_activity_at"] = now
    # A rotated key keeps this expiry, so every cookie carries only what is left of the session.
    request.session.set_expiry(absolute_end(request.session))
    issue_tag(request)
    with transaction.atomic():
        record_authority(request, user)


def _marker_age(session: SessionBase | Mapping[str, Any], marker: str, now: float) -> float | None:
    value = session.get(marker)
    if not isinstance(value, int | float) or not math.isfinite(value) or value > now:
        return None
    return now - value


def expiry_reason(session: SessionBase | Mapping[str, Any], now: float) -> ExpiryReason | None:
    limits = (
        ("authenticated_at", settings.PYRACAST_SESSION_ABSOLUTE_SECONDS, ExpiryReason.ABSOLUTE),
        ("last_activity_at", idle_seconds(), ExpiryReason.IDLE),
    )
    for marker, limit, reason in limits:
        age = _marker_age(session, marker, now)
        if age is None:
            return ExpiryReason.INVALID_MARKER
        if age >= limit:
            return reason
    return None


def activity_refresh_due(session: SessionBase, now: float) -> bool:
    # A session without its device record, such as one signed in outside allauth, records it at
    # once: revocation finds sessions only through those records.
    return (
        session.get(DEVICE_MARKER) != session.session_key
        or now - float(session["last_activity_at"]) >= ACTIVITY_REFRESH_SECONDS
    )


def _last_used_refresh_due(session: SessionBase, now: float) -> bool:
    age = _marker_age(session, LAST_USED_MARKER, now)
    if age is None:
        # Until then the sign-in itself, kept in auth_user.last_login, is the last use.
        return now - float(session["authenticated_at"]) >= ACTIVITY_REFRESH_SECONDS
    return age >= LAST_USED_REFRESH_SECONDS


def record_user_activity(user_id: int, at: datetime) -> None:
    cutoff = at - timedelta(seconds=LAST_USED_REFRESH_SECONDS)
    with connection.cursor() as cursor:
        cursor.execute(
            "INSERT INTO accounts_useractivity (user_id, last_used_at) "
            "SELECT id, %s FROM auth_user "
            "WHERE id = %s AND is_active "
            "AND NOT EXISTS ("
            "SELECT 1 FROM accounts_useractivity "
            "WHERE user_id = auth_user.id AND last_used_at > %s"
            ") "
            "ON CONFLICT (user_id) DO UPDATE "
            "SET last_used_at = GREATEST("
            "accounts_useractivity.last_used_at, EXCLUDED.last_used_at) "
            "WHERE accounts_useractivity.last_used_at <= %s",
            [at, user_id, cutoff, cutoff],
        )


def record_activity(request: HttpRequest, now: float) -> None:
    request.session["last_activity_at"] = now
    UserSession.objects.create_from_request(request)
    request.session[DEVICE_MARKER] = request.session.session_key
    if _last_used_refresh_due(request.session, now):
        record_user_activity(cast(User, request.user).pk, datetime.fromtimestamp(now, UTC))
        request.session[LAST_USED_MARKER] = now


def _note_device(*, request: HttpRequest, **_kwargs: Any) -> None:
    request.session[DEVICE_MARKER] = request.session.session_key


def _hold_account(user_id: Any) -> None:
    # Revocation and key rotation of one account take this lock, so a session rotating while
    # another revokes is either found under its new key or finds itself ended.
    User.objects.select_for_update(no_key=True).filter(pk=user_id).values_list("pk").first()


@transaction.atomic
def end_sessions(
    user_id: Any,
    trigger: str,
    *,
    keep: str | None = None,
    only: Collection[str] | None = None,
    request: HttpRequest | None = None,
) -> int:
    _hold_account(user_id)
    sessions = UserSession.objects.filter(user_id=user_id).exclude(session_key=keep)
    if only is not None:
        sessions = sessions.filter(session_key__in=only)
    keys = list(sessions.values_list("session_key", flat=True))
    if not keys:
        return 0
    Session.objects.filter(session_key__in=keys).delete()
    UserSession.objects.filter(session_key__in=keys).delete()
    record_security_event(
        SecurityEvent.SESSIONS_REVOKED,
        request=request,
        user_id=user_id,
        reason=trigger,
        count=len(keys),
    )
    return len(keys)


def revoke_other_sessions(request: HttpRequest, user: AbstractBaseUser, trigger: str) -> None:
    end_sessions(user.pk, trigger, keep=request.session.session_key, request=request)


def _revoking(trigger: str) -> Callable[..., None]:
    def revoke(*, request: HttpRequest, user: AbstractBaseUser, **_kwargs: Any) -> None:
        revoke_other_sessions(request, user, trigger)

    return revoke


def _revoke_for_disconnect(
    *, request: HttpRequest, socialaccount: SocialAccount, **_kwargs: Any
) -> None:
    revoke_other_sessions(request, socialaccount.user, "social_account_removed")


def _forget_device(*, request: HttpRequest, **_kwargs: Any) -> None:
    UserSession.objects.filter(session_key=request.session.session_key).delete()


def _rotate_after_reauthentication(
    *, request: HttpRequest, user: AbstractBaseUser, reauthenticated: bool = False, **_kwargs: Any
) -> None:
    if not reauthenticated:
        return
    key = request.session.session_key
    with transaction.atomic():
        record_authority(request, user)
        _hold_account(user.pk)
        if not Session.objects.filter(session_key=key).exists():
            raise SessionInterrupted("Another session of the account ended this one.")
        UserSession.objects.filter(session_key=key).delete()
        request.session.cycle_key()
        record_activity(request, time.time())


# allauth signals an authenticator activation and a recovery-code replacement only after their
# commit; those writes end the other sessions in their own transaction (mfa_views).
REVOKING_SIGNALS: dict[Signal, str] = {
    mfa_signals.authenticator_removed: "mfa_removed",
    account_signals.email_changed: "email_changed",
    account_signals.password_changed: "password_changed",
    account_signals.password_set: "password_set",
    account_signals.password_reset: "password_reset",
}


def _close_support_visit(*, request: HttpRequest, **_kwargs: Any) -> None:
    if visit := session_visit(request):
        close(visit, SupportClosing.SIGNED_OUT, request=request)


def connect_session_lifecycle() -> None:
    auth_signals.user_logged_in.connect(start_session, dispatch_uid="pyracast.start_session")
    # allauth.usersessions stores the device record from this same signal.
    account_signals.user_logged_in.connect(_note_device, dispatch_uid="pyracast.note_device")
    auth_signals.user_logged_out.connect(_forget_device, dispatch_uid="pyracast.forget_device")
    auth_signals.user_logged_out.connect(
        _close_support_visit, dispatch_uid="pyracast.close_support_visit"
    )
    account_signals.authentication_step_completed.connect(
        _rotate_after_reauthentication, dispatch_uid="pyracast.rotate_after_reauthentication"
    )
    social_signals.social_account_removed.connect(
        _revoke_for_disconnect, dispatch_uid="pyracast.revoke_for_disconnect"
    )
    for signal, trigger in REVOKING_SIGNALS.items():
        signal.connect(_revoking(trigger), weak=False, dispatch_uid=f"pyracast.revoke.{trigger}")
