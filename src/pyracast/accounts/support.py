from collections.abc import Iterable
from datetime import datetime, timedelta
from enum import Enum
from hashlib import sha256
from typing import cast

from django.contrib.auth.models import User
from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.db.models import Max
from django.http import Http404, HttpRequest
from django.utils import timezone

from pyracast.accounts import authorization, session_tag
from pyracast.accounts.audit import SecurityEvent, record_security_event
from pyracast.accounts.console_proof import has_console_passkey_proof
from pyracast.accounts.models import (
    SupportChange,
    SupportClosing,
    SupportEditing,
    SupportRead,
    SupportVisit,
    Tenant,
    active_workspace,
)
from pyracast.accounts.security import has_mfa_evidence, holds_passkey

VISIT_LENGTH = timedelta(minutes=30)
VISIT_HEADER = "X-Support-Visit"


def _tag_digest(tag: str) -> str:
    return sha256(tag.encode()).hexdigest()


def session_digest(request: HttpRequest) -> str | None:
    tag = request.session.get(session_tag.TAG)
    return _tag_digest(tag) if isinstance(tag, str) else None


def session_visit(request: HttpRequest) -> SupportVisit | None:
    if not request.user.is_authenticated or (digest := session_digest(request)) is None:
        return None
    return SupportVisit.objects.filter(
        user_id=request.user.pk, session_digest=digest, closed_at__isnull=True
    ).first()


def has_live_support_visit(user_id: int, *, now: datetime | None = None) -> bool:
    return SupportVisit.objects.filter(
        user_id=user_id, closed_at__isnull=True, ends_at__gt=now or timezone.now()
    ).exists()


def in_live_workspace(visit: SupportVisit) -> bool:
    """A deleted workspace ends its visits by itself; their rows close with the next request or,
    at the latest, with the restore."""
    return Tenant.objects.filter(active_workspace(), pk=visit.tenant_id).exists()


def current_visit(request: HttpRequest) -> SupportVisit | None:
    if not authorization.has_platform_admin_session(request):
        return None
    visit = session_visit(request)
    if visit is None or visit.ends_at <= timezone.now() or not in_live_workspace(visit):
        return None
    return visit


def named_visit(request: HttpRequest, tenant_id: int | None = None) -> SupportVisit | None:
    value = request.headers.get(VISIT_HEADER, "")
    tag = request.headers.get(session_tag.HEADER)
    if (
        not value
        or len(value) > 19
        or not value.isascii()
        or not value.isdecimal()
        or tag is None
        or tag != request.session.get(session_tag.TAG)
    ):
        return None
    visit = session_visit(request)
    if visit is None or visit.pk != int(value):
        return None
    return visit if tenant_id is None or visit.tenant_id == tenant_id else None


def _close_at(
    visit: SupportVisit, closing: SupportClosing, now: datetime, request: HttpRequest | None
) -> None:
    if closing == SupportClosing.EXPIRED or now >= visit.ends_at:
        now, closing = visit.ends_at, SupportClosing.EXPIRED
    changed = SupportVisit.objects.filter(pk=visit.pk, closed_at__isnull=True).update(
        closed_at=max(now, visit.started_at), closing=closing
    )
    if changed:
        record_security_event(
            SecurityEvent.SUPPORT_CLOSED,
            request=request,
            user_id=visit.user_id,
            tenant_id=visit.tenant_id,
            target_id=visit.pk,
            reason=closing,
        )


def close(
    visit: SupportVisit, closing: SupportClosing, *, request: HttpRequest | None = None
) -> None:
    _close_at(visit, closing, timezone.now(), request)


def end_open_visits(now: datetime) -> int:
    """Ends every open visit as a sign-out at `now`, or as expired at its end once that passed:
    access an archive brought back must be proven again."""
    visits = list(
        SupportVisit.objects.select_for_update().filter(closed_at__isnull=True).order_by("pk")
    )
    for visit in visits:
        _close_at(visit, SupportClosing.SIGNED_OUT, now, None)
    return len(visits)


def close_if_expired(visit: SupportVisit, *, request: HttpRequest) -> None:
    # Called after the request's transactions, so a write refused at the deadline still closes it.
    if timezone.now() >= visit.ends_at:
        close(visit, SupportClosing.EXPIRED, request=request)


@transaction.atomic
def open_visit(request: HttpRequest, tenant_id: int, reason: str) -> SupportVisit:
    actor = User.objects.select_for_update().filter(pk=cast(User, request.user).pk).first()
    if actor is None or not authorization.is_platform_admin(actor):
        raise PermissionDenied
    if not has_mfa_evidence(request):
        raise PermissionDenied
    tag = cast(str, session_tag.session_tag(request))
    digest = _tag_digest(tag)
    previous = SupportVisit.objects.filter(user=actor, closed_at__isnull=True).first()
    now = timezone.now()
    if previous is not None:
        if (
            previous.tenant_id == tenant_id
            and previous.session_digest == digest
            and previous.ends_at > now
        ):
            return previous
        close(previous, SupportClosing.REPLACED, request=request)
    # After the visits, as every transaction that holds both: a deletion that is being pressed is
    # waited for here.
    tenant = (
        Tenant.objects.select_for_update(no_key=True)
        .filter(active_workspace(), pk=tenant_id)
        .first()
    )
    if tenant is None:
        raise Http404
    visit = SupportVisit.objects.create(
        user=actor,
        tenant_id=tenant_id,
        workspace=tenant.name,
        reason=reason,
        session_digest=digest,
        started_at=now,
        ends_at=now + VISIT_LENGTH,
    )
    record_security_event(
        SecurityEvent.SUPPORT_ENTERED,
        request=request,
        user_id=actor.pk,
        tenant_id=tenant_id,
        target_id=visit.pk,
    )
    return visit


def _locked_open_visit(request: HttpRequest, visit: SupportVisit) -> SupportVisit | None:
    # Account before visit, as every transaction that touches a visit; an expired or revoked
    # visit is closed here and its caller commits the closing.
    actor = User.objects.select_for_update().get(pk=visit.user_id)
    revoked = not authorization.is_platform_admin(actor) or not has_mfa_evidence(request)
    current = (
        SupportVisit.objects.select_for_update().filter(pk=visit.pk, closed_at__isnull=True).first()
    )
    if current is None:
        return None
    if current.ends_at <= timezone.now():
        close(current, SupportClosing.EXPIRED, request=request)
        return None
    if revoked or not in_live_workspace(current):
        close(current, SupportClosing.REVOKED, request=request)
        return None
    return current


@transaction.atomic
def record_read(request: HttpRequest) -> bool:
    access = cast(authorization.Support, authorization.access_of(request))
    visit, act = access.visit, access.act
    if _locked_open_visit(request, visit) is None:
        return False
    _, created = SupportRead.objects.get_or_create(
        visit=visit,
        resource=act.resource,
        site_id=act.site_id,
        defaults={"read_at": timezone.now()},
    )
    if created:
        record_security_event(
            SecurityEvent.SUPPORT_READ,
            request=request,
            user_id=visit.user_id,
            tenant_id=visit.tenant_id,
            target_id=visit.pk,
            view=act.resource,
            site_id=act.site_id,
        )
    return True


def visiting(request: HttpRequest) -> SupportVisit | None:
    """The session's open visit, when the request names it."""
    visit = named_visit(request)
    return visit if visit is not None and visit == current_visit(request) else None


def changed_at(tenant_ids: Iterable[int]) -> dict[int, datetime]:
    """Per workspace, when a support visit last changed something in it."""
    return dict(
        SupportChange.objects.filter(visit__tenant_id__in=tenant_ids)
        .values("visit__tenant_id")
        .annotate(newest=Max("at"))
        .values_list("visit__tenant_id", "newest")
    )


def is_editing(visit: SupportVisit) -> bool:
    # Written under the visit's lock, so the key orders the rows even when the clock steps back.
    newest = (
        SupportEditing.objects.filter(visit=visit)
        .order_by("-pk")
        .values_list("editing", flat=True)
        .first()
    )
    return bool(newest)


class Switch(Enum):
    DONE = "done"
    ENDED = "ended"
    NO_PASSKEY = "no_passkey"
    STALE_PROOF = "stale_proof"


@transaction.atomic
def switch_editing(request: HttpRequest, visit: SupportVisit, editing: bool) -> Switch:
    current = _locked_open_visit(request, visit)
    if current is None:
        return Switch.ENDED
    if editing and not holds_passkey(request.user):
        return Switch.NO_PASSKEY
    if editing and not has_console_passkey_proof(request):
        return Switch.STALE_PROOF
    if is_editing(current) != editing:
        SupportEditing.objects.create(visit=current, at=timezone.now(), editing=editing)
        record_security_event(
            SecurityEvent.SUPPORT_EDITING,
            request=request,
            user_id=current.user_id,
            tenant_id=current.tenant_id,
            target_id=current.pk,
            reason="on" if editing else "off",
        )
    return Switch.DONE


def record_change(visit: SupportVisit, act: authorization.VisitAct) -> None:
    _, created = SupportChange.objects.get_or_create(
        visit=visit,
        mark=act.mark,
        defaults={
            "at": timezone.now(),
            "method": act.method,
            "resource": act.resource,
            "site_id": act.site_id,
        },
    )
    if created:
        record_security_event(
            SecurityEvent.SUPPORT_CHANGED,
            user_id=visit.user_id,
            client_ip=act.client_ip,
            tenant_id=visit.tenant_id,
            target_id=visit.pk,
            view=act.resource,
            method=act.method,
            site_id=act.site_id,
        )
