from datetime import datetime, timedelta

from allauth.account.models import EmailAddress
from django.conf import settings
from django.contrib.auth.models import User
from django.db.models import (
    DateTimeField,
    Exists,
    ExpressionWrapper,
    F,
    OuterRef,
    Q,
    QuerySet,
    Value,
)
from django.db.models.functions import Least

from pyracast.accounts.language import user_language
from pyracast.accounts.mail_intents import PlantNotice, enqueue_mail
from pyracast.accounts.models import (
    ROLE_MAIL,
    Membership,
    OutboundMail,
    OutboundMailError,
    OutboundMailKind,
    OutboundMailStatus,
    WorkspaceAdminChange,
    WorkspaceMemberRemoval,
    WorkspaceRole,
    active_workspace,
)

EVENT_MAIL_LIFETIME = timedelta(days=3)
# Approvals one person gets in a row leave as one mail: once none has followed for this long,
APPROVAL_QUIET = timedelta(minutes=10)
# and at the latest this long after the first of them.
APPROVAL_LONGEST_WAIT = timedelta(hours=1)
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
        Membership.objects.filter(
            active_workspace("tenant__"), tenant_id=tenant_id, user__is_active=True
        )
        .filter(Exists(verified))
        .select_related("user")
        .order_by("pk")
    )


def reachable_administrators(tenant_id: int) -> QuerySet[Membership]:
    return reachable_members(tenant_id).filter(role=WorkspaceRole.ADMIN)


def recipient_language(user: User) -> str:
    return user_language(user) or settings.LANGUAGE_CODE


def enqueue_review_mail(
    tenant_id: int, event_id: int, status: str, now: datetime, *, plant_id: int | None
) -> None:
    for membership in reachable_administrators(tenant_id):
        enqueue_mail(
            REVIEW_MAIL[status],
            membership.user.email,
            language=recipient_language(membership.user),
            expires_at=now + EVENT_MAIL_LIFETIME,
            now=now,
            notice=PlantNotice(tenant_id, event_id, plant_id, membership.user_id),
        )
        if REVIEW_MAIL[status] == OutboundMailKind.PLANT_APPROVED:
            _hold_approvals(membership.user_id, now)


def _hold_approvals(user_id: int, now: datetime) -> None:
    """Holds back the person's approval mails that no worker has tried yet, the new one included.
    A row that another transaction holds is passed over, so no approval waits for one."""
    unsent = OutboundMail.objects.filter(
        kind=OutboundMailKind.PLANT_APPROVED,
        recipient_user_id=user_id,
        status=OutboundMailStatus.PENDING,
    )
    ids = list(unsent.select_for_update(skip_locked=True).values_list("pk", flat=True))
    latest = ExpressionWrapper(
        F("created_at") + Value(APPROVAL_LONGEST_WAIT), output_field=DateTimeField()
    )
    quiet = Value(now + APPROVAL_QUIET, output_field=DateTimeField())
    OutboundMail.objects.filter(pk__in=ids).update(available_at=Least(quiet, latest))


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


def _role_kind(change: WorkspaceAdminChange, user_id: int) -> OutboundMailKind:
    if change.administrator_id == user_id:
        return OutboundMailKind.WORKSPACE_ADMIN_ASSIGNED
    return OutboundMailKind.WORKSPACE_ADMIN_RELEASED


def _role_changes_since_joining(tenant_id: int, user_id: int) -> list[WorkspaceAdminChange]:
    """Newest first. Changes before a removal are left out: the removal ended that role."""
    changes = WorkspaceAdminChange.objects.filter(
        Q(administrator_id=user_id) | Q(previous_administrator_id=user_id), tenant_id=tenant_id
    )
    removals = WorkspaceMemberRemoval.objects.filter(tenant_id=tenant_id, user_id=user_id)
    if removal := removals.order_by("-pk").first():
        changes = changes.filter(created_at__gt=removal.created_at)
    return list(changes.order_by("-pk"))


def _may_have_left(mail: OutboundMail) -> bool:
    return (
        mail.status in (OutboundMailStatus.SENT, OutboundMailStatus.UNCERTAIN)
        or mail.last_error == OutboundMailError.RESTORED
        or (mail.status == OutboundMailStatus.SENDING and mail.transmit_started_at is not None)
    )


def _knows_role(kind: str, user_id: int, earlier: list[WorkspaceAdminChange]) -> bool:
    """Whether the person already knows the role a mail of this kind tells, from the last mail
    that reached them or, when none did, because it is the role they had before."""
    mails = {
        (mail.context["subject_id"], mail.kind): mail
        for mail in OutboundMail.objects.filter(
            kind__in=ROLE_MAIL, context__subject_id__in=[str(change.pk) for change in earlier]
        )
    }
    oldest_untold = kind
    for change in earlier:
        change_kind = _role_kind(change, user_id)
        mail = mails.get((str(change.pk), change_kind))
        if mail is None:
            # Its mail was sent and purged long ago, or the person accepted the role by invitation.
            break
        if _may_have_left(mail) and change_kind != kind:
            return False
        if mail.status == OutboundMailStatus.SENT:
            return True
        oldest_untold = change_kind
    return oldest_untold != kind


def role_change_to_tell(mail: OutboundMail) -> WorkspaceAdminChange | None:
    """The change a role mail names, or None when a later change or a removal overtook it or its
    recipient already knows the role it tells."""
    change = (
        WorkspaceAdminChange.objects.select_related("tenant")
        .filter(pk=int(mail.context["subject_id"]))
        .first()
    )
    if change is None:
        return None
    user_id = (
        change.administrator_id
        if mail.kind == OutboundMailKind.WORKSPACE_ADMIN_ASSIGNED
        else change.previous_administrator_id
    )
    if user_id is None or not (changes := _role_changes_since_joining(change.tenant_id, user_id)):
        return None
    if changes[0] != change or _knows_role(mail.kind, user_id, changes[1:]):
        return None
    return change
