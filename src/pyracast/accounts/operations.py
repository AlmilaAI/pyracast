from dataclasses import dataclass
from datetime import datetime

from allauth.account.models import EmailAddress
from django.contrib.admin.models import CHANGE, LogEntry
from django.contrib.auth.models import User
from django.contrib.contenttypes.models import ContentType
from django.db import transaction
from django.db.models import Q, QuerySet
from django.db.models.functions import Lower
from django.utils import timezone
from django.utils.translation import gettext as _

from pyracast.accounts.audit import SecurityEvent, record_security_event
from pyracast.accounts.authorization import (
    Platform,
    WorkspaceAccess,
    authorize,
    authorize_under_lock,
    lock_live_workspace,
    lock_platform_operator,
    record_support_change,
    require_platform_admin,
)
from pyracast.accounts.event_mail import enqueue_role_mail
from pyracast.accounts.feed_tokens import revoke_membership_feed_tokens
from pyracast.accounts.models import (
    InvitationRevocation,
    Membership,
    Tenant,
    UserLanguagePreference,
    WorkspaceAdminChange,
    WorkspaceInvitation,
    WorkspaceInvitationQuerySet,
    WorkspaceMemberRemoval,
    WorkspaceRole,
)
from pyracast.accounts.processes import lock_account
from pyracast.accounts.support import has_live_support_visit
from pyracast.accounts.terms import record_signup_acceptance
from pyracast.errors import ConflictError, DomainError, ErrorCode, ForbiddenError


def create_workspace(user: User, name: str) -> Membership:
    tenant = Tenant.objects.create(name=name)
    return Membership.objects.create(user=user, tenant=tenant, role=WorkspaceRole.ADMIN)


def register_account(user: User, *, language: str, workspace_name: str | None) -> None:
    if workspace_name is not None:
        create_workspace(user, workspace_name)
    UserLanguagePreference.objects.create(user=user, language=language)
    record_signup_acceptance(user)


def _membership(tenant_id: int, user_id: int) -> QuerySet[Membership]:
    return Membership.objects.filter(tenant_id=tenant_id, user_id=user_id)


def _refuse_administrator(membership: Membership | None) -> None:
    if membership is not None and membership.role == WorkspaceRole.ADMIN:
        raise DomainError(ErrorCode.WORKSPACE_ADMIN_NOT_REMOVABLE)


def _absent_under_workspace_lock(access: WorkspaceAccess, tenant_id: int, user_id: int) -> bool:
    # Rolling back to the savepoint releases the tenant lock taken after it (PostgreSQL).
    savepoint = transaction.savepoint_create()
    authorize_under_lock(access, tenant_id, role=WorkspaceRole.ADMIN)
    if not _membership(tenant_id, user_id).exists():
        transaction.savepoint_commit(savepoint)
        return True
    transaction.savepoint_rollback(savepoint)
    return False


def _revoke_removal_invitations(tenant_id: int, addresses: list[str]) -> None:
    now = timezone.now()
    WorkspaceInvitation.objects.filter(tenant_id=tenant_id).pending(now).alias(
        normalized_email=Lower("email")
    ).filter(normalized_email__in=addresses).revoke(now, InvitationRevocation.MEMBER_REMOVED)


@transaction.atomic
def remove_workspace_member(access: WorkspaceAccess, tenant_id: int, user_id: int) -> bool:
    # Account before tenant; a refused caller or a non-member locks no account.
    authorize(access, tenant_id, role=WorkspaceRole.ADMIN)
    target = _membership(tenant_id, user_id).first()
    _refuse_administrator(target)
    if target is None and _absent_under_workspace_lock(access, tenant_id, user_id):
        return False
    lock_account(user_id)
    actor = authorize_under_lock(access, tenant_id, role=WorkspaceRole.ADMIN).user
    membership = _membership(tenant_id, user_id).select_related("user").first()
    if membership is None:
        return False
    _refuse_administrator(membership)
    record_support_change(access)
    from pyracast.notifications.recipients import remove_member_recipients

    addresses = list(EmailAddress.objects.filter(user_id=user_id).values_list("email", "verified"))
    primary = membership.user.email
    forecast_addresses = {email for email, verified in addresses if verified}
    remove_member_recipients(tenant_id, membership.pk, user_id, forecast_addresses)
    _revoke_removal_invitations(
        tenant_id, [email.lower() for email, _ in addresses] + [primary.lower()]
    )
    WorkspaceMemberRemoval.objects.create(tenant_id=tenant_id, actor=actor, user_id=user_id)
    membership.delete()
    record_security_event(
        SecurityEvent.WORKSPACE_MEMBER_REMOVED,
        user_id=actor.pk,
        tenant_id=tenant_id,
        target_id=user_id,
    )
    return True


def invitations_closed_by_reassignment(
    tenant_id: int, now: datetime
) -> WorkspaceInvitationQuerySet:
    # An expired administrator invitation closes too: no one may send it again.
    return WorkspaceInvitation.objects.filter(
        Q(expires_at__gt=now) | Q(role=WorkspaceRole.ADMIN), tenant_id=tenant_id
    ).open()


@transaction.atomic
def reassign_workspace_admin(
    actor: User, tenant_id: int, user_id: int, *, expected_admin_id: int | None
) -> bool:
    """False when the chosen member already administers the workspace; that is checked before
    the stale check, so a repeated submit is reported once and not refused."""
    require_platform_admin(actor)
    lock_live_workspace(tenant_id)
    membership = Membership.objects.filter(
        tenant_id=tenant_id, user_id=user_id, user__is_active=True
    ).first()
    if membership is None:
        raise DomainError(ErrorCode.MEMBER_UNAVAILABLE)
    if membership.role == WorkspaceRole.ADMIN:
        return False
    current_admin = Membership.objects.filter(tenant_id=tenant_id, role=WorkspaceRole.ADMIN).first()
    current_admin_id = current_admin.user_id if current_admin is not None else None
    if current_admin_id != expected_admin_id:
        raise ConflictError(ErrorCode.WORKSPACE_ADMIN_CHANGED)
    now = timezone.now()
    if current_admin is not None:
        revoke_membership_feed_tokens(
            current_admin,
            actor_id=actor.pk,
            now=now,
            reason="administrator_changed",
        )
        current_admin.role = WorkspaceRole.VIEWER
        current_admin.save(update_fields=["role"])
    membership.role = WorkspaceRole.ADMIN
    membership.save(update_fields=["role"])
    invitations_closed_by_reassignment(tenant_id, now).revoke(
        now, InvitationRevocation.ADMINISTRATOR_CHANGED
    )
    change = WorkspaceAdminChange.objects.create(
        tenant_id=tenant_id,
        actor=actor,
        administrator_id=user_id,
        previous_administrator_id=current_admin_id,
    )
    enqueue_role_mail(change, now)
    from pyracast.notifications.recipients import administrator_changed

    administrator_changed(tenant_id, now)
    record_security_event(
        SecurityEvent.WORKSPACE_ADMIN_REASSIGNED,
        user_id=actor.pk,
        tenant_id=tenant_id,
        target_id=user_id,
    )
    return True


def log_workspace(actor: User, tenant: Tenant, flag: int, message: str) -> None:
    LogEntry.objects.create(
        user=actor,
        content_type=ContentType.objects.get_for_model(Tenant),
        object_id=str(tenant.pk),
        object_repr=tenant.name,
        action_flag=flag,
        change_message=message,
    )


@dataclass(frozen=True)
class DesignationChange:
    changed: bool
    tenant: Tenant


@transaction.atomic
def set_workspace_designation(
    access: Platform, tenant_id: int, *, is_internal: bool, expected_revision: int
) -> DesignationChange:
    if (
        not isinstance(access, Platform)
        or (actor := lock_platform_operator(access.user.pk)) is None
    ):
        raise ForbiddenError(ErrorCode.PLATFORM_ADMIN_REQUIRED)
    if has_live_support_visit(actor.pk):
        raise DomainError(
            ErrorCode.SUPPORT_READ_ONLY,
            _("End the active support visit before changing workspace type."),
        )
    tenant = lock_live_workspace(tenant_id)
    if tenant.designation_revision != expected_revision:
        raise ConflictError(
            ErrorCode.CONFLICT,
            _("This workspace changed after you opened this page. Reload and try again."),
        )
    if tenant.is_internal == is_internal:
        return DesignationChange(False, tenant)
    tenant.is_internal = is_internal
    tenant.designation_revision += 1
    tenant.save(update_fields=("is_internal", "designation_revision"))
    log_workspace(
        actor,
        tenant,
        CHANGE,
        "Marked workspace internal." if is_internal else "Marked workspace ordinary.",
    )
    return DesignationChange(True, tenant)
