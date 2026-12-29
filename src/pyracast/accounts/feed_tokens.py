from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import secrets
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import NoReturn

from django.core.cache import caches
from django.db import DatabaseError, transaction
from django.http import HttpRequest
from django.utils import timezone
from django.utils.translation import gettext as _
from django.views.decorators.debug import sensitive_variables

from pyracast.accounts.audit import (
    SecurityEvent,
    record_security_event,
    refusal_throttle,
    request_client_ip,
)
from pyracast.accounts.authorization import (
    Member,
    authorize,
    authorize_change,
    own_membership,
)
from pyracast.accounts.cache import AuthenticationCache
from pyracast.accounts.models import Membership, PortfolioFeedToken, WorkspaceRole
from pyracast.accounts.processes import lock_account
from pyracast.errors import ConflictError, DomainError, ErrorCode

FEED_TOKEN_PREFIX = "pyr_feed_"  # noqa: S105
FEED_TOKEN_LIFETIME = timedelta(days=90)
MAX_ACTIVE_FEED_TOKENS = 10
LAST_USED_UPDATE_INTERVAL = timedelta(minutes=10)
BASIC_USERNAME = "pyracast"
FEED_AUTH_REALM = 'Basic realm="Pyracast Portfolio Feed", charset="UTF-8"'

# PostgreSQL-backed fail-closed limits (stored on the autocommitted auth_cache connection).
FEED_AUTH_FAILURE_LIMIT = 20
FEED_AUTH_FAILURE_WINDOW_SECONDS = 300
FEED_TOKEN_READ_LIMIT = 30
FEED_TOKEN_READ_WINDOW_SECONDS = 60
FEED_IP_READ_LIMIT = 120
FEED_IP_READ_WINDOW_SECONDS = 60

FORBIDDEN_QUERY_PARAMS = frozenset({"token", "key", "access_token", "api_key", "feed_token"})
_DUMMY_DIGEST = "0" * 64


@dataclass(frozen=True, slots=True)
class FeedGrant:
    token_id: int
    tenant_id: int
    generation: int


class FeedAuthError(DomainError):
    status = 401
    authenticate = FEED_AUTH_REALM


def issue_feed_secret() -> str:
    return f"{FEED_TOKEN_PREFIX}{secrets.token_urlsafe(32)}"


@sensitive_variables("secret")
def feed_token_digest(secret: str) -> str:
    return hashlib.sha256(secret.encode("utf-8")).hexdigest()


def clean_token_label(label: str) -> str:
    cleaned = " ".join(label.split())
    if not cleaned:
        raise DomainError(ErrorCode.INVALID_REQUEST, field="name")
    return cleaned


def _auth_cache() -> AuthenticationCache:
    cache = caches["default"]
    if not isinstance(cache, AuthenticationCache):
        raise DomainError(ErrorCode.BUSY, status=503)
    return cache


def _increment_counter(key: str, *, window_seconds: int) -> tuple[int, int]:
    try:
        return _auth_cache().increment_window(key, window_seconds=window_seconds)
    except DatabaseError as error:
        raise DomainError(ErrorCode.BUSY, status=503) from error


def _record_auth_failure(request: HttpRequest, *, reason: str, method: str) -> None:
    ip = request_client_ip(request) or "unknown"
    if refusal_throttle.admit((0, f"feed_auth:{ip}", f"{method}:{reason}")):
        record_security_event(
            SecurityEvent.FEED_AUTH_FAILED,
            request=request,
            reason=reason,
            method=method,
        )


def _check_failure_budget(request: HttpRequest, ip: str) -> None:
    try:
        window = _auth_cache().get_window(f"feed:fail:{ip}")
    except DatabaseError as error:
        raise DomainError(ErrorCode.BUSY, status=503) from error
    if window is not None and window[0] >= FEED_AUTH_FAILURE_LIMIT:
        _record_auth_failure(request, reason="throttled", method="other")
        raise DomainError(
            ErrorCode.THROTTLED,
            status=429,
            retry_after=window[1],
        )


def _fail_auth(
    request: HttpRequest,
    *,
    ip: str,
    reason: str,
    method: str,
    code: ErrorCode = ErrorCode.FEED_AUTH_INVALID,
) -> NoReturn:
    count, retry_after = _increment_counter(
        f"feed:fail:{ip}", window_seconds=FEED_AUTH_FAILURE_WINDOW_SECONDS
    )
    if count > FEED_AUTH_FAILURE_LIMIT:
        _record_auth_failure(request, reason="throttled", method=method)
        raise DomainError(ErrorCode.THROTTLED, status=429, retry_after=retry_after)
    _record_auth_failure(request, reason=reason, method=method)
    raise FeedAuthError(code)


@sensitive_variables("header", "raw_token", "decoded", "password")
def _extract_secret(header: str) -> tuple[str, str | None, str | None]:
    """Return (method, secret, failure_reason) from an Authorization header."""
    stripped = header.strip()
    if not stripped:
        return "other", None, "missing"
    scheme, sep, rest = stripped.partition(" ")
    if not sep or not rest.strip():
        return "other", None, "malformed"
    lowered = scheme.lower()
    value = rest.strip()
    if lowered == "bearer":
        if not value.startswith(FEED_TOKEN_PREFIX):
            return "bearer", None, "malformed"
        return "bearer", value, None
    if lowered == "basic":
        try:
            decoded = base64.b64decode(value.encode("ascii"), validate=True).decode("utf-8")
        except ValueError, UnicodeDecodeError, binascii.Error:
            return "basic", None, "malformed"
        username, colon, password = decoded.partition(":")
        if not colon or username != BASIC_USERNAME or not password.startswith(FEED_TOKEN_PREFIX):
            return "basic", None, "malformed"
        return "basic", password, None
    return "other", None, "malformed"


def enforce_feed_read_limits(request: HttpRequest, grant: FeedGrant) -> None:
    ip = request_client_ip(request) or "unknown"
    token_count, token_retry = _increment_counter(
        f"feed:tok:{grant.token_id}", window_seconds=FEED_TOKEN_READ_WINDOW_SECONDS
    )
    if token_count > FEED_TOKEN_READ_LIMIT:
        record_security_event(
            SecurityEvent.API_REQUEST_THROTTLED,
            request=request,
            scope="feed_read",
        )
        raise DomainError(ErrorCode.THROTTLED, status=429, retry_after=token_retry)
    ip_count, ip_retry = _increment_counter(
        f"feed:ip:{ip}", window_seconds=FEED_IP_READ_WINDOW_SECONDS
    )
    if ip_count > FEED_IP_READ_LIMIT:
        record_security_event(
            SecurityEvent.API_REQUEST_THROTTLED,
            request=request,
            scope="feed_read",
        )
        raise DomainError(ErrorCode.THROTTLED, status=429, retry_after=ip_retry)


@sensitive_variables("header", "secret", "digest")
def authenticate_feed_request(request: HttpRequest, *, tenant_id: int) -> FeedGrant:
    """Authenticate an Excel Power Query / API feed request via Basic or Bearer header."""
    ip = request_client_ip(request) or "unknown"
    _check_failure_budget(request, ip)
    if any(param.lower() in FORBIDDEN_QUERY_PARAMS for param in request.GET):
        _fail_auth(
            request,
            ip=ip,
            reason="query_token",
            method="other",
            code=ErrorCode.FEED_TOKEN_IN_URL,
        )
    header = request.META.get("HTTP_AUTHORIZATION", "")
    method, secret, parse_error = _extract_secret(header)
    if parse_error is not None or secret is None:
        _fail_auth(request, ip=ip, reason=parse_error or "malformed", method=method)

    digest = feed_token_digest(secret)
    now = timezone.now()
    row = (
        PortfolioFeedToken.objects.select_related("membership__user")
        .filter(token_hash=digest)
        .first()
    )
    stored_hash = (
        row.token_hash if row is not None and row.token_hash is not None else _DUMMY_DIGEST
    )
    matches = hmac.compare_digest(stored_hash, digest)
    if (
        row is None
        or not matches
        or row.revoked_at is not None
        or row.expires_at <= now
        or row.membership.tenant_id != tenant_id
        or row.membership.role != WorkspaceRole.ADMIN
        or not row.membership.user.is_active
    ):
        _fail_auth(request, ip=ip, reason="invalid", method=method)

    grant = FeedGrant(
        token_id=row.pk, tenant_id=row.membership.tenant_id, generation=row.generation
    )
    enforce_feed_read_limits(request, grant)
    return grant


def feed_grant_is_active(grant: FeedGrant, now: datetime) -> bool:
    return PortfolioFeedToken.objects.filter(
        pk=grant.token_id,
        generation=grant.generation,
        revoked_at__isnull=True,
        expires_at__gt=now,
        membership__tenant_id=grant.tenant_id,
        membership__role=WorkspaceRole.ADMIN,
        membership__user__is_active=True,
    ).exists()


def touch_feed_token_last_used(grant: FeedGrant, now: datetime) -> None:
    """Best-effort throttled update of last_used_at without blocking concurrent revocation."""
    cutoff = now - LAST_USED_UPDATE_INTERVAL
    with transaction.atomic():
        token = (
            PortfolioFeedToken.objects.select_for_update(skip_locked=True)
            .filter(
                pk=grant.token_id,
                generation=grant.generation,
                revoked_at__isnull=True,
                expires_at__gt=now,
            )
            .first()
        )
        if token is None:
            return
        if token.last_used_at is not None and token.last_used_at > cutoff:
            return
        updated_at = max(now, token.created_at)
        PortfolioFeedToken.objects.filter(pk=token.pk, generation=grant.generation).update(
            last_used_at=updated_at
        )


def list_feed_tokens(member: Member, tenant_id: int) -> list[PortfolioFeedToken]:
    authority = authorize(member, tenant_id, role=WorkspaceRole.ADMIN)
    membership = own_membership(authority)
    return list(
        PortfolioFeedToken.objects.filter(membership=membership).order_by("-created_at", "-pk")
    )


def _require_active_token_slot(membership: Membership, now: datetime) -> None:
    active_count = PortfolioFeedToken.objects.filter(
        membership=membership, revoked_at__isnull=True, expires_at__gt=now
    ).count()
    if active_count >= MAX_ACTIVE_FEED_TOKENS:
        raise DomainError(
            ErrorCode.FEED_TOKEN_LIMIT_REACHED,
            _(
                "You can have up to %(limit)d active feed tokens. "
                "Revoke one before creating another."
            )
            % {"limit": MAX_ACTIVE_FEED_TOKENS},
        )


@sensitive_variables("secret")
@transaction.atomic
def mint_feed_token(
    member: Member,
    tenant_id: int,
    *,
    label: str,
    request: HttpRequest | None = None,
) -> tuple[PortfolioFeedToken, str]:
    cleaned_label = clean_token_label(label)
    lock_account(member.user.pk)
    authority = authorize_change(member, tenant_id, role=WorkspaceRole.ADMIN)
    membership = own_membership(authority)
    now = timezone.now()
    _require_active_token_slot(membership, now)
    secret = issue_feed_secret()
    token = PortfolioFeedToken.objects.create(
        membership=membership,
        label=cleaned_label,
        token_hash=feed_token_digest(secret),
        generation=1,
        created_at=now,
        expires_at=now + FEED_TOKEN_LIFETIME,
    )
    record_security_event(
        SecurityEvent.FEED_TOKEN_MINTED,
        request=request,
        user_id=authority.user.pk,
        tenant_id=tenant_id,
        target_id=token.pk,
    )
    return token, secret


@sensitive_variables("secret")
@transaction.atomic
def rotate_feed_token(
    member: Member,
    tenant_id: int,
    token_id: int,
    *,
    expected_generation: int,
    request: HttpRequest | None = None,
) -> tuple[PortfolioFeedToken, str]:
    lock_account(member.user.pk)
    authority = authorize_change(member, tenant_id, role=WorkspaceRole.ADMIN)
    membership = own_membership(authority)
    token = (
        PortfolioFeedToken.objects.select_for_update()
        .filter(pk=token_id, membership=membership)
        .first()
    )
    if token is None:
        raise DomainError(ErrorCode.NOT_FOUND, status=404)
    if token.revoked_at is not None:
        raise DomainError(ErrorCode.FEED_TOKEN_REVOKED)
    if token.generation != expected_generation:
        raise ConflictError(ErrorCode.FEED_TOKEN_CHANGED)
    now = max(timezone.now(), token.created_at)
    if token.expires_at <= now:
        _require_active_token_slot(membership, now)
    secret = issue_feed_secret()
    token.token_hash = feed_token_digest(secret)
    token.generation += 1
    token.rotated_at = now
    token.expires_at = now + FEED_TOKEN_LIFETIME
    token.save(update_fields=("token_hash", "generation", "rotated_at", "expires_at"))
    record_security_event(
        SecurityEvent.FEED_TOKEN_ROTATED,
        request=request,
        user_id=authority.user.pk,
        tenant_id=tenant_id,
        target_id=token.pk,
    )
    return token, secret


@transaction.atomic
def revoke_feed_token(
    member: Member,
    tenant_id: int,
    token_id: int,
    *,
    request: HttpRequest | None = None,
) -> bool:
    lock_account(member.user.pk)
    authority = authorize_change(member, tenant_id, role=WorkspaceRole.ADMIN)
    membership = own_membership(authority)
    token = (
        PortfolioFeedToken.objects.select_for_update()
        .filter(pk=token_id, membership=membership)
        .first()
    )
    if token is None:
        raise DomainError(ErrorCode.NOT_FOUND, status=404)
    if token.revoked_at is not None:
        return False
    now = max(timezone.now(), token.created_at)
    token.revoked_at = now
    token.token_hash = None
    token.save(update_fields=("revoked_at", "token_hash"))
    record_security_event(
        SecurityEvent.FEED_TOKEN_REVOKED,
        request=request,
        user_id=authority.user.pk,
        tenant_id=tenant_id,
        target_id=token.pk,
        reason="revoked",
    )
    return True


def revoke_membership_feed_tokens(
    membership: Membership,
    *,
    actor_id: int | None,
    now: datetime,
    reason: str,
) -> int:
    tokens = list(
        PortfolioFeedToken.objects.select_for_update()
        .filter(membership=membership, revoked_at__isnull=True)
        .order_by("pk")
    )
    for token in tokens:
        revoked_at = max(now, token.created_at)
        token.revoked_at = revoked_at
        token.token_hash = None
        token.save(update_fields=("revoked_at", "token_hash"))
        record_security_event(
            SecurityEvent.FEED_TOKEN_REVOKED,
            user_id=actor_id,
            tenant_id=membership.tenant_id,
            target_id=token.pk,
            reason=reason,
        )
    return len(tokens)


def revoke_all_feed_tokens(now: datetime) -> int:
    tokens = list(
        PortfolioFeedToken.objects.select_for_update()
        .select_related("membership")
        .filter(revoked_at__isnull=True)
        .order_by("pk")
    )
    for token in tokens:
        token.revoked_at = max(now, token.created_at)
        token.token_hash = None
        token.save(update_fields=("revoked_at", "token_hash"))
        record_security_event(
            SecurityEvent.FEED_TOKEN_REVOKED,
            tenant_id=token.membership.tenant_id,
            target_id=token.pk,
            reason="restore_hold",
        )
    return len(tokens)
