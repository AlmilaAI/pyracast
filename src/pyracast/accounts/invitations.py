import hashlib
import math
import secrets
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, NoReturn

from allauth.account.models import EmailAddress
from django.conf import settings
from django.contrib.auth.models import AnonymousUser, User
from django.core.mail import EmailMultiAlternatives
from django.db import connection, transaction
from django.db.models import BigIntegerField, BooleanField, Exists, OuterRef, Q, QuerySet, Value
from django.db.models.functions import Cast
from django.template.loader import render_to_string
from django.utils import timezone, translation
from django.utils.translation import gettext as _
from django.utils.translation import gettext_lazy
from django.views.decorators.debug import sensitive_variables

from pyracast.accounts.account_mail import account_moment
from pyracast.accounts.addresses import plain_address
from pyracast.accounts.attribution import shown_actor
from pyracast.accounts.audit import SecurityEvent, record_security_event, refusal_throttle
from pyracast.accounts.authorization import (
    Platform,
    WorkspaceAccess,
    active_membership,
    authorize_change,
    platform_accounts,
    requires_admin_mfa,
)
from pyracast.accounts.language import user_language
from pyracast.accounts.mail_intents import enqueue_mail
from pyracast.accounts.models import (
    InvitationDeliveryStatus,
    InvitationRevocation,
    InvitationState,
    Membership,
    OutboundMail,
    OutboundMailError,
    OutboundMailKind,
    OutboundMailStatus,
    Tenant,
    WorkspaceAdminChange,
    WorkspaceInvitation,
    WorkspaceRole,
    active_workspace,
)
from pyracast.accounts.processes import lock_account
from pyracast.errors import ConflictError, DomainError, ErrorCode, ForbiddenError
from pyracast.json_transforms import KT

INVITATION_LIFETIME = timedelta(days=7)
# Two-key advisory lock space ("PYIV") that serializes budget checks per sender and per address.
INVITATION_LOCK_SPACE = 0x50594956


@dataclass(frozen=True)
class InvitationBudget:
    reason: str
    window: timedelta
    limit: int


WORKSPACE_HOURLY = InvitationBudget("workspace", timedelta(hours=1), 20)
RESEND = InvitationBudget("resend", timedelta(minutes=1), 1)
SENDER_DAILY = InvitationBudget("sender", timedelta(days=1), 50)
RECIPIENT_WORKSPACE_DAILY = InvitationBudget("recipient_workspace", timedelta(days=1), 3)
RECIPIENT_DAILY = InvitationBudget("recipient", timedelta(days=1), 6)
UNAPPROVED_HOURLY = InvitationBudget("unapproved_hourly", timedelta(hours=1), 20)
UNAPPROVED_DAILY = InvitationBudget("unapproved_daily", timedelta(days=1), 100)

type ApprovedWorkspaces = Callable[[], QuerySet[Any, int]]
_approved_workspaces: list[ApprovedWorkspaces] = []


def register_approved_workspaces(lookup: ApprovedWorkspaces) -> None:
    _approved_workspaces[:] = [lookup]


def _approved_workspace_ids() -> QuerySet[Any, int]:
    return _approved_workspaces[0]()


@dataclass(frozen=True)
class InvitationPreview:
    workspace: str
    role: str
    inviter: str | None
    email: str
    expires_at: datetime


def invitation_digest(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def pending_invitation(token: str, email: str) -> WorkspaceInvitation:
    invitation = (
        WorkspaceInvitation.objects.pending(timezone.now())
        .filter(token_hash=invitation_digest(token), email=email.strip().lower())
        .first()
    )
    if invitation is None:
        raise DomainError(ErrorCode.INVITATION_UNAVAILABLE)
    return invitation


def lock_pending_invitation(
    invitation_id: int, token_digest: str, email: str
) -> WorkspaceInvitation:
    tenant_id = (
        WorkspaceInvitation.objects.filter(pk=invitation_id)
        .values_list("tenant_id", flat=True)
        .first()
    )
    if tenant_id is None:
        raise DomainError(ErrorCode.INVITATION_UNAVAILABLE)
    Tenant.objects.select_for_update(no_key=True).filter(pk=tenant_id).first()
    invitation = (
        WorkspaceInvitation.objects.select_for_update(no_key=True).filter(pk=invitation_id).first()
    )
    if (
        invitation is None
        or invitation.token_hash != token_digest
        or invitation.email.strip().lower() != email.strip().lower()
        or invitation.state_at(timezone.now()) != InvitationState.PENDING
    ):
        raise DomainError(ErrorCode.INVITATION_UNAVAILABLE)
    return invitation


def workspace_invitations(tenant_id: int) -> QuerySet[WorkspaceInvitation]:
    return (
        WorkspaceInvitation.objects.filter(tenant_id=tenant_id)
        .open()
        .order_by("-created_at", "-pk")
    )


def _usable_by(
    invitation: WorkspaceInvitation, viewer: User | AnonymousUser, *, viewer_is_member: bool
) -> bool:
    state = invitation.state_at(timezone.now())
    if state == InvitationState.PENDING:
        return True
    return (
        state == InvitationState.ACCEPTED
        and viewer.is_authenticated
        and invitation.accepted_by_id == viewer.pk
        and viewer_is_member
    )


def _shown_inviter(invitation: WorkspaceInvitation) -> str | None:
    inviter = invitation.created_by
    named = requires_admin_mfa(inviter) or (
        Membership.objects.filter(
            tenant_id=invitation.tenant_id, user=inviter, user__is_active=True
        ).exists()
    )
    return shown_actor(inviter) if named else None


def preview_workspace_invitation(token: str, viewer: User | AnonymousUser) -> InvitationPreview:
    # One lookup decides every refusal, so neither the answer nor the work done tells an
    # unknown token from a closed invitation, from one accepted by another account or from one
    # whose acceptor has left.
    viewer_is_member = (
        Exists(
            Membership.objects.filter(
                active_workspace("tenant__"), tenant_id=OuterRef("tenant_id"), user=viewer
            )
        )
        if isinstance(viewer, User)
        else Value(False, output_field=BooleanField())
    )
    invitation = (
        WorkspaceInvitation.objects.select_related("tenant", "created_by")
        .annotate(viewer_is_member=viewer_is_member)
        .filter(token_hash=invitation_digest(token))
        .first()
    )
    if invitation is None or not _usable_by(
        invitation, viewer, viewer_is_member=invitation.viewer_is_member
    ):
        raise DomainError(ErrorCode.INVITATION_UNAVAILABLE)
    return InvitationPreview(
        workspace=invitation.tenant.name,
        role=invitation.role,
        inviter=_shown_inviter(invitation),
        email=invitation.email,
        expires_at=invitation.expires_at,
    )


def _seconds_until_free(
    budget: InvitationBudget,
    invitations: QuerySet[WorkspaceInvitation],
    mail: QuerySet[OutboundMail],
    now: datetime,
) -> int | None:
    # Revoked and accepted rows count too: the budget bounds mail sent, not invitations open.
    cutoff = now - budget.window
    sent = invitations.filter(created_at__gt=cutoff).values_list("created_at", flat=True)
    requested = mail.filter(created_at__gt=cutoff).values_list("created_at", flat=True)
    blocking = sent.union(requested, all=True).order_by("-created_at")[
        budget.limit - 1 : budget.limit
    ]
    created_at = next(iter(blocking), None)
    if created_at is None:
        return None
    return max(1, math.ceil((created_at + budget.window - now).total_seconds()))


def check_invitation_budgets(
    access: WorkspaceAccess, actor: User, tenant_id: int, email: str, now: datetime
) -> None:
    approved_ids = _approved_workspace_ids()
    exempt = isinstance(access, Platform) or approved_ids.filter(tenant_id=tenant_id).exists()
    lock_keys = (
        *(("unapproved",) if not exempt else ()),
        f"sender:{actor.pk}",
        f"recipient:{email}",
    )
    with connection.cursor() as cursor:
        for key in lock_keys:
            cursor.execute(
                "SELECT pg_advisory_xact_lock(%s, hashtext(%s))", [INVITATION_LOCK_SPACE, key]
            )
    invitations = WorkspaceInvitation.objects.all()
    to_address = invitations.filter(email=email)
    from_workspace = to_address.filter(tenant_id=tenant_id)
    installer = OutboundMail.objects.filter(
        kind=OutboundMailKind.ACCOUNT_CONNECTED, context__has_key="subject_id"
    ).exclude(context__told="ready")
    workspace = installer.filter(context__provider=str(tenant_id))
    recipient = workspace.filter(recipient=email)
    # An invitation whose mail failed or may not have arrived can be reissued at once; the longer
    # budgets still count it.
    budgets: list[
        tuple[InvitationBudget, QuerySet[WorkspaceInvitation], QuerySet[OutboundMail]]
    ] = [
        (WORKSPACE_HOURLY, invitations.filter(tenant_id=tenant_id), workspace),
        (
            RESEND,
            from_workspace.exclude(
                delivery_status__in=(
                    InvitationDeliveryStatus.UNCERTAIN,
                    InvitationDeliveryStatus.FAILED,
                )
            ),
            recipient.exclude(status__in=(OutboundMailStatus.FAILED, OutboundMailStatus.UNCERTAIN)),
        ),
        (
            SENDER_DAILY,
            invitations.filter(created_by=actor),
            installer.filter(context__told=str(actor.pk)),
        ),
        (RECIPIENT_WORKSPACE_DAILY, from_workspace, recipient),
    ]
    if not exempt:
        unapproved = invitations.exclude(tenant_id__in=approved_ids).exclude(
            created_by__in=platform_accounts()
        )
        other = installer.alias(
            workspace_key=Cast(KT("context__provider"), BigIntegerField())
        ).exclude(workspace_key__in=approved_ids)
        budgets.extend(
            (
                (RECIPIENT_DAILY, unapproved.filter(email=email), other.filter(recipient=email)),
                (UNAPPROVED_HOURLY, unapproved, other),
                (UNAPPROVED_DAILY, unapproved, other),
            )
        )
    waits = {
        budget.reason: wait
        for budget, rows, requests in budgets
        if (wait := _seconds_until_free(budget, rows, requests, now)) is not None
    }
    if not waits:
        return
    reason = max(waits, key=waits.__getitem__)
    if UNAPPROVED_DAILY.reason in waits or UNAPPROVED_HOURLY.reason in waits:
        record_security_event(
            SecurityEvent.MAIL_BUDGET_REACHED,
            user_id=actor.pk,
            tenant_id=tenant_id,
            scope="unapproved_invitations",
            reason="daily" if UNAPPROVED_DAILY.reason in waits else "hourly",
        )
    record_security_event(
        SecurityEvent.INVITATION_LIMITED,
        user_id=actor.pk,
        tenant_id=tenant_id,
        address=email,
        reason=reason,
    )
    raise DomainError(ErrorCode.INVITATION_RATE_LIMITED, status=429, retry_after=waits[reason])


def has_workspace_admin(tenant_id: int) -> bool:
    return Membership.objects.filter(tenant_id=tenant_id, role=WorkspaceRole.ADMIN).exists()


@transaction.atomic
def invite_workspace_member(
    access: WorkspaceAccess,
    tenant_id: int,
    email: str,
    *,
    role: str = WorkspaceRole.VIEWER,
    language: str | None = None,
) -> WorkspaceInvitation:
    admin_role = role == WorkspaceRole.ADMIN
    if admin_role and not isinstance(access, Platform):
        raise ForbiddenError(ErrorCode.PLATFORM_ADMIN_REQUIRED)
    actor = authorize_change(access, tenant_id, role=WorkspaceRole.ADMIN).user
    if admin_role and has_workspace_admin(tenant_id):
        raise ConflictError(ErrorCode.WORKSPACE_ADMIN_CHANGED)
    email = plain_address(email.strip().lower())
    if Membership.objects.filter(tenant_id=tenant_id, user__email__iexact=email).exists():
        raise DomainError(ErrorCode.INVITATION_MEMBER_EXISTS)
    now = timezone.now()
    check_invitation_budgets(access, actor, tenant_id, email, now)
    replaced = Q(email=email) | Q(role=WorkspaceRole.ADMIN) if admin_role else Q(email=email)
    # Expired invitations are superseded too: one invitation per address stays open.
    WorkspaceInvitation.objects.filter(replaced, tenant_id=tenant_id).revoke(
        now, InvitationRevocation.SUPERSEDED
    )
    invitation = WorkspaceInvitation.objects.create(
        tenant_id=tenant_id,
        email=email,
        created_by=actor,
        expires_at=now + INVITATION_LIFETIME,
        role=role,
    )
    record_security_event(
        SecurityEvent.INVITATION_SENT,
        user_id=actor.pk,
        tenant_id=tenant_id,
        target_id=invitation.pk,
        address=email,
    )
    enqueue_mail(
        OutboundMailKind.WORKSPACE_INVITATION,
        email,
        invitation=invitation,
        language=language or user_language(actor) or translation.get_language(),
        expires_at=invitation.expires_at,
        now=now,
    )
    return invitation


@sensitive_variables("token", "context")
def compose_invitation(
    invitation_id: int, language: str, now: datetime
) -> EmailMultiAlternatives | OutboundMailError:
    """Mints the token while the mailer holds the intent: only its digest is stored, and the
    link exists only in the message. A send that fails before transmission mints a new one."""
    invitation = (
        WorkspaceInvitation.objects.select_for_update(of=("self",))
        .select_related("tenant")
        .filter(pk=invitation_id)
        .pending(now)
        .first()
    )
    if invitation is None:
        return OutboundMailError.INVITATION_UNAVAILABLE
    if invitation.tenant.is_internal:
        return OutboundMailError.RECIPIENT_UNAVAILABLE
    token = secrets.token_urlsafe(32)
    invitation.token_hash = invitation_digest(token)
    invitation.save(update_fields=["token_hash"])
    with translation.override(language):
        subject = " ".join(
            (_("You are invited to %(workspace)s") % {"workspace": invitation.tenant.name}).split()
        )
        context = {
            "subject": subject,
            "workspace": invitation.tenant.name,
            "inviter": _shown_inviter(invitation),
            "email": invitation.email,
            "action_url": f"{settings.PYRACAST_PUBLIC_ORIGIN}/app/invitation/#token={token}",
            "role": _("Workspace administrator") if invitation.role == WorkspaceRole.ADMIN else "",
            "expires": account_moment(invitation.expires_at),
        }
        message = EmailMultiAlternatives(
            subject,
            render_to_string("mail/workspace_invitation.txt", context).strip(),
            settings.DEFAULT_FROM_EMAIL,
            [invitation.email],
        )
        message.attach_alternative(
            render_to_string("mail/workspace_invitation.html", context), "text/html"
        )
    return message


def _record_refused_acceptance(actor: User, invitation: WorkspaceInvitation, reason: str) -> None:
    # Like other signed-in refusals: one line a minute per actor, invitation and reason.
    if refusal_throttle.admit((actor.pk, f"invitation:{invitation.pk}", reason)):
        record_security_event(
            SecurityEvent.INVITATION_DENIED,
            user_id=actor.pk,
            tenant_id=invitation.tenant_id,
            target_id=invitation.pk,
            reason=reason,
        )


def _refuse_acceptance(actor: User, invitation: WorkspaceInvitation, reason: str) -> NoReturn:
    _record_refused_acceptance(actor, invitation, reason)
    raise DomainError(ErrorCode.INVITATION_UNAVAILABLE)


def _accepted_before(actor: User, invitation: WorkspaceInvitation) -> Membership:
    # A retry after a lost response gets the first answer: only the accepting account, and
    # only while it is still a member.
    membership = (
        active_membership(actor.pk, invitation.tenant_id)
        if invitation.accepted_by_id == actor.pk
        else None
    )
    if membership is None:
        _refuse_acceptance(actor, invitation, InvitationState.ACCEPTED)
    return membership


def _holds_invited_address(actor: User, email: str) -> bool:
    return (
        User.objects.filter(pk=actor.pk, is_active=True).exists()
        and EmailAddress.objects.filter(user=actor, email__iexact=email, verified=True).exists()
    )


@transaction.atomic
def accept_workspace_invitation(actor: User, token: str) -> Membership:
    # The account's rows before the workspace, the order of the account processes: the invited
    # address is checked against the addresses this acceptance commits with.
    lock_account(actor.pk)
    found = (
        WorkspaceInvitation.objects.filter(token_hash=invitation_digest(token))
        .values_list("pk", "tenant_id")
        .first()
    )
    if found is None:
        raise DomainError(ErrorCode.INVITATION_UNAVAILABLE)
    invitation_id, tenant_id = found
    Tenant.objects.select_for_update().get(pk=tenant_id)
    invitation = WorkspaceInvitation.objects.select_for_update().get(pk=invitation_id)
    if invitation.accepted_at is not None:
        return _accepted_before(actor, invitation)
    if (state := invitation.state_at(timezone.now())) != InvitationState.PENDING:
        _refuse_acceptance(actor, invitation, state)
    if platform_accounts().filter(pk=actor.pk).exists():
        _record_refused_acceptance(actor, invitation, "platform_account")
        raise DomainError(ErrorCode.PLATFORM_ACCOUNT_CANNOT_JOIN)
    admin_role = invitation.role == WorkspaceRole.ADMIN
    if admin_role and has_workspace_admin(tenant_id):
        _refuse_acceptance(actor, invitation, "administrator_exists")
    if not _holds_invited_address(actor, invitation.email):
        _record_refused_acceptance(actor, invitation, "email_unverified")
        raise ForbiddenError(ErrorCode.INVITATION_EMAIL_UNVERIFIED)
    membership, _created = Membership.objects.get_or_create(
        tenant_id=tenant_id, user=actor, defaults={"role": invitation.role}
    )
    if admin_role:
        membership.role = WorkspaceRole.ADMIN
        membership.save(update_fields=["role"])
        WorkspaceAdminChange.objects.create(
            tenant_id=tenant_id,
            actor_id=invitation.created_by_id,
            administrator=actor,
        )
        record_security_event(
            SecurityEvent.WORKSPACE_ADMIN_REASSIGNED,
            user_id=invitation.created_by_id,
            tenant_id=tenant_id,
            target_id=actor.pk,
        )
    invitation.accepted_at = timezone.now()
    invitation.accepted_by = actor
    invitation.save(update_fields=["accepted_at", "accepted_by"])
    from pyracast.notifications.recipients import membership_changed

    membership_changed(membership, invitation.accepted_at)
    record_security_event(
        SecurityEvent.INVITATION_ACCEPTED,
        user_id=actor.pk,
        tenant_id=tenant_id,
        target_id=invitation.pk,
    )
    return membership


INVITATION_ACCEPTED = gettext_lazy("This invitation was already accepted. Reload the list.")


def _closed_for_administrator(invitation: WorkspaceInvitation | None) -> DomainError:
    accepted = invitation is not None and invitation.accepted_at is not None
    return DomainError(ErrorCode.INVITATION_UNAVAILABLE, INVITATION_ACCEPTED if accepted else None)


@transaction.atomic
def revoke_workspace_invitation(
    access: WorkspaceAccess, tenant_id: int, invitation_id: int
) -> bool:
    """False when the invitation was already closed."""
    actor = authorize_change(access, tenant_id, role=WorkspaceRole.ADMIN).user
    invitation = (
        WorkspaceInvitation.objects.select_for_update()
        .filter(tenant_id=tenant_id, pk=invitation_id)
        .first()
    )
    if invitation is None or invitation.accepted_at is not None:
        raise _closed_for_administrator(invitation)
    if invitation.revoked_at is not None:
        return False
    invitation.revoked_at = timezone.now()
    invitation.revoked_reason = InvitationRevocation.CANCELLED
    invitation.save(update_fields=["revoked_at", "revoked_reason"])
    record_security_event(
        SecurityEvent.INVITATION_REVOKED,
        user_id=actor.pk,
        tenant_id=tenant_id,
        target_id=invitation.pk,
    )
    return True


@transaction.atomic
def reissue_workspace_invitation(
    access: WorkspaceAccess,
    tenant_id: int,
    invitation_id: int,
    *,
    language: str | None = None,
) -> WorkspaceInvitation:
    authorize_change(access, tenant_id, role=WorkspaceRole.ADMIN)
    invitation = WorkspaceInvitation.objects.filter(tenant_id=tenant_id, pk=invitation_id).first()
    if (
        invitation is None
        or invitation.accepted_at is not None
        or invitation.revoked_at is not None
    ):
        raise _closed_for_administrator(invitation)
    return invite_workspace_member(
        access,
        tenant_id,
        invitation.email,
        role=invitation.role,
        language=language,
    )
