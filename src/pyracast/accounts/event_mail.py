from datetime import datetime, timedelta

from allauth.account.models import EmailAddress
from django.conf import settings
from django.contrib.auth.models import User
from django.db.models import Exists, OuterRef, Q, QuerySet

from pyracast.accounts.language import user_language
from pyracast.accounts.mail_intents import PlantNotice, enqueue_mail
from pyracast.accounts.models import (
    Membership,
    OutboundMailKind,
    WorkspaceAdminChange,
    WorkspaceRole,
)

EVENT_MAIL_LIFETIME = timedelta(days=3)
REVIEW_MAIL = {
    "approved": OutboundMailKind.PLANT_APPROVED,
    "rejected": OutboundMailKind.PLANT_REJECTED,
    "suspended": OutboundMailKind.PLANT_SUSPENDED,
}


def reachable_members(tenant_id: int | OuterRef) -> QuerySet[Membership]:
    """Active members whose account address is verified: the only addresses event mail uses."""
    verified = EmailAddress.objects.filter(
        user=OuterRef("user"), email__iexact=OuterRef("user__email"), verified=True
    )
    return (
        Membership.objects.filter(tenant_id=tenant_id, user__is_active=True)
        .filter(Exists(verified))
        .select_related("user")
        .order_by("pk")
    )


def recipient_language(user: User) -> str:
    return user_language(user) or settings.LANGUAGE_CODE


def enqueue_review_mail(
    tenant_id: int, event_id: int, status: str, now: datetime, *, plant_id: int | None
) -> None:
    for membership in reachable_members(tenant_id).filter(role=WorkspaceRole.ADMIN):
        enqueue_mail(
            REVIEW_MAIL[status],
            membership.user.email,
            language=recipient_language(membership.user),
            expires_at=now + EVENT_MAIL_LIFETIME,
            now=now,
            notice=PlantNotice(tenant_id, event_id, plant_id, membership.user_id),
        )


def enqueue_role_mail(change: WorkspaceAdminChange, now: datetime) -> None:
    """Writes the intents for the new and the former administrator in the caller's
    transaction."""
    members = {
        membership.user_id: membership.user
        for membership in reachable_members(change.tenant_id).filter(
            Q(user_id=change.administrator_id) | Q(user_id=change.previous_administrator_id)
        )
    }
    for user_id, kind in (
        (change.administrator_id, OutboundMailKind.WORKSPACE_ADMIN_ASSIGNED),
        (change.previous_administrator_id, OutboundMailKind.WORKSPACE_ADMIN_RELEASED),
    ):
        if user_id in members:
            user = members[user_id]
            enqueue_mail(
                kind,
                user.email,
                language=recipient_language(user),
                context={"subject_id": str(change.pk)},
                now=now,
                expires_at=now + EVENT_MAIL_LIFETIME,
            )
