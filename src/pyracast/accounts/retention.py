import logging
from datetime import datetime
from typing import Any

from allauth.account.models import EmailAddress
from allauth.socialaccount.models import SocialAccount
from allauth.usersessions.models import UserSession
from django.contrib.auth.models import User
from django.contrib.sessions.models import Session
from django.db import transaction
from django.db.models import (
    Exists,
    Model,
    OuterRef,
    ProtectedError,
    Q,
    QuerySet,
    RestrictedError,
)
from django.db.models.functions import Coalesce

from pyracast.accounts.models import (
    Membership,
    OutboundMail,
    ServiceCursor,
    SupportChange,
    SupportEditing,
    SupportRead,
    SupportVisit,
    Tenant,
    WorkspaceInvitation,
    WorkspaceRole,
    active_workspace,
)
from pyracast.background.failures import ItemsFailedError, isolate

logger = logging.getLogger(__name__)


def end_expired_sessions(cutoff: datetime, limit: int) -> int:
    expired = list(
        Session.objects.filter(expire_date__lt=cutoff)
        .order_by("expire_date")
        .values_list("session_key", flat=True)[:limit]
    )
    removed = Session.objects.filter(session_key__in=expired).delete()[0]
    orphans = list(
        UserSession.objects.exclude(session_key__in=Session.objects.values("session_key"))
        .order_by("pk")
        .values_list("pk", flat=True)[:limit]
    )
    if orphans:
        removed += UserSession.objects.filter(pk__in=orphans).delete()[0]
    return removed


def _skip_locked[M: Model](rows: QuerySet[M]) -> list[Any]:
    return list(
        rows.select_for_update(skip_locked=True).order_by("pk").values_list("pk", flat=True)
    )


def purge_closed_invitations(cutoff: datetime, limit: int) -> int:
    # Acceptance and revocation exclude each other; an open invitation closes at its deadline.
    closed = (
        Q(accepted_at__lt=cutoff)
        | Q(revoked_at__lt=cutoff)
        | Q(accepted_at__isnull=True, revoked_at__isnull=True, expires_at__lt=cutoff)
    )
    with transaction.atomic():
        candidates = list(
            WorkspaceInvitation.objects.filter(closed)
            .order_by(Coalesce("accepted_at", "revoked_at", "expires_at").asc(), "pk")
            .values_list("pk", flat=True)[:limit]
        )
        # Mail before its invitation, each in id order: the order of the mail worker. An
        # invitation whose mail another transaction holds waits for a later run.
        mail = OutboundMail.objects.filter(invitation_id__in=candidates)
        held = _skip_locked(mail)
        busy = mail.exclude(pk__in=held).values("invitation_id")
        OutboundMail.objects.filter(pk__in=held).delete()
        ids = _skip_locked(
            WorkspaceInvitation.objects.filter(closed, pk__in=candidates).exclude(pk__in=busy)
        )
        deleted = WorkspaceInvitation.objects.filter(pk__in=ids).delete()[1]
    return deleted.get(WorkspaceInvitation._meta.label, 0)


def purge_ended_support_visits(cutoff: datetime, limit: int) -> int:
    # A visit ended when closed or, if never closed, at its deadline.
    ended = Q(closed_at__lt=cutoff) | Q(closed_at__isnull=True, ends_at__lt=cutoff)
    with transaction.atomic():
        candidates = list(
            SupportVisit.objects.filter(ended)
            .order_by(Coalesce("closed_at", "ends_at").asc(), "pk")
            .values_list("pk", flat=True)[:limit]
        )
        ids = _skip_locked(SupportVisit.objects.filter(ended, pk__in=candidates))
        SupportRead.objects.filter(visit_id__in=ids).delete()
        SupportEditing.objects.filter(visit_id__in=ids).delete()
        SupportChange.objects.filter(visit_id__in=ids).delete()
        deleted = SupportVisit.objects.filter(pk__in=ids).delete()[1]
    return deleted.get(SupportVisit._meta.label, 0)


def _abandoned(cutoff: datetime) -> QuerySet[User]:
    # Active (a sign-up is; erasure leaves an account inactive), never signed in, no proven
    # address, and every workspace it belongs to is its own, empty and not in the recycle bin.
    shared = Membership.objects.filter(tenant_id=OuterRef("tenant_id")).exclude(
        user_id=OuterRef("user_id")
    )
    invited = WorkspaceInvitation.objects.filter(tenant_id=OuterRef("tenant_id"))
    kept = Membership.objects.filter(user_id=OuterRef("pk")).filter(
        ~Q(role=WorkspaceRole.ADMIN)
        | Q(Exists(shared))
        | Q(Exists(invited))
        | ~active_workspace("tenant__")
    )
    return (
        User.objects.filter(
            is_active=True,
            last_login__isnull=True,
            useractivity__isnull=True,
            date_joined__lte=cutoff,
            is_staff=False,
            is_superuser=False,
        )
        .exclude(emailaddress__verified=True)
        .exclude(Exists(kept))
    )


def _lock[M: Model](rows: QuerySet[M]) -> list[Any]:
    return list(rows.select_for_update(of=("self",)).order_by("pk").values_list("pk", flat=True))


def reclaim_signup(user_id: int, cutoff: datetime) -> bool:
    abandoned = _abandoned(cutoff).filter(pk=user_id)
    with transaction.atomic():
        # One order with the requests that start or complete account processes (addresses,
        # provider identities, account) and workspace operations (the workspace before its
        # invitations and members); a new statement after these locks sees what committed while
        # it waited. An account that signed in meanwhile is kept before its workspaces are locked:
        # its own workspace operations hold the workspace while they reference the account row.
        _lock(EmailAddress.objects.filter(user_id=user_id))
        _lock(SocialAccount.objects.filter(user_id=user_id))
        _lock(User.objects.filter(pk=user_id))
        if not abandoned.exists():
            return False
        tenants = _lock(Tenant.objects.filter(membership__user_id=user_id))
        if not abandoned.exists():
            return False
        try:
            with transaction.atomic():
                ServiceCursor.objects.filter(workspace_id__in=tenants).delete()
                Tenant.objects.filter(pk__in=tenants).delete()
                User.objects.filter(pk=user_id).delete()
        except ProtectedError, RestrictedError:
            return False
    return True


def reclaim_abandoned_signups(cutoff: datetime, limit: int) -> int:
    candidates = _abandoned(cutoff).order_by("pk").values_list("pk", flat=True)
    reclaimed, failed, after = 0, 0, 0

    def reclaim(user_id: int) -> None:
        nonlocal reclaimed
        reclaimed += reclaim_signup(user_id, cutoff)

    # The scan moves past kept and failing candidates, which stay eligible for the next run, so
    # they never hold back later ones.
    while reclaimed < limit and (
        page := list(candidates.filter(pk__gt=after)[: limit - reclaimed])
    ):
        after = page[-1]
        try:
            isolate(
                page,
                reclaim,
                logger=logger,
                event="signup_reclaim_failed",
                name=lambda user_id: f"account:{user_id}",
                back_off=lambda _user_id: None,
            )
        except ItemsFailedError as error:
            failed += error.count
    if failed:
        raise ItemsFailedError(failed)
    return reclaimed
