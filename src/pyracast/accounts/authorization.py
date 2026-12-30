from __future__ import annotations

from dataclasses import dataclass, field
from typing import assert_never, cast
from uuid import UUID, uuid4

from django.contrib.auth.models import AnonymousUser, User
from django.core.exceptions import PermissionDenied
from django.db.models import Q, QuerySet
from django.http import HttpRequest
from django.utils import timezone
from django.utils.translation import gettext_lazy

from pyracast.accounts import support
from pyracast.accounts.acting import ActingRole
from pyracast.accounts.models import (
    Membership,
    SupportClosing,
    SupportVisit,
    Tenant,
    WorkspaceRole,
    active_workspace,
)
from pyracast.accounts.security import has_mfa_evidence
from pyracast.errors import ConflictError, ErrorCode, ForbiddenError

WORKSPACE_DELETED = gettext_lazy("This workspace is deleted. Restore it first.")


def active_membership(user_id: int, tenant_id: int) -> Membership | None:
    return Membership.objects.filter(
        active_workspace("tenant__"), tenant_id=tenant_id, user_id=user_id, user__is_active=True
    ).first()


@dataclass(frozen=True)
class Member:
    user: User


@dataclass(frozen=True)
class VisitAct:
    method: str
    resource: str
    site_id: int | None
    client_ip: str | None = None
    mark: UUID = field(default_factory=uuid4)


@dataclass(frozen=True)
class Support:
    visit: SupportVisit
    act: VisitAct


@dataclass(frozen=True)
class Platform:
    user: User


type WorkspaceAccess = Member | Support | Platform


@dataclass(frozen=True)
class ActedBy:
    user: User | None
    role: ActingRole

    @classmethod
    def of(cls, access: WorkspaceAccess) -> ActedBy:
        match access:
            case Member(user=user):
                return cls(user, ActingRole.WORKSPACE)
            case Support(visit=visit):
                return cls(visit.user, ActingRole.SUPPORT_VISIT)
            case Platform(user=user):
                return cls(user, ActingRole.PLATFORM)
            case _:
                assert_never(access)

    @classmethod
    def system(cls) -> ActedBy:
        return cls(None, ActingRole.SYSTEM)

    @property
    def person(self) -> User:
        if self.user is None:
            raise ValueError("An automatic action names no person.")
        return self.user


@dataclass(frozen=True)
class Authority:
    tenant_id: int
    user: User
    administrator: bool
    membership: Membership | None


class WorkspaceRequest(HttpRequest):
    workspace_access: WorkspaceAccess
    workspace_administrator: bool


def access_of(request: HttpRequest) -> WorkspaceAccess:
    return cast(WorkspaceRequest, request).workspace_access


def is_workspace_administrator(request: HttpRequest) -> bool:
    return cast(WorkspaceRequest, request).workspace_administrator


def member_of(request: HttpRequest) -> Member:
    access = access_of(request)
    if not isinstance(access, Member):
        raise ForbiddenError(ErrorCode.PERMISSION_DENIED)
    return access


def lock_live_workspace(tenant_id: int) -> Tenant:
    """Every change of a workspace itself starts here: one in the recycle bin changes only by its
    restore or its final deletion, also when the deletion committed while this waited."""
    tenant = Tenant.objects.select_for_update().get(pk=tenant_id)
    if tenant.deleted_at is not None:
        raise ConflictError(ErrorCode.CONFLICT, WORKSPACE_DELETED)
    return tenant


def visit_in_progress(request: HttpRequest, tenant_id: int) -> SupportVisit:
    visit = support.named_visit(request, tenant_id)
    if visit is None:
        raise ForbiddenError(ErrorCode.SUPPORT_ENDED)
    if visit.ends_at <= timezone.now():
        support.close(visit, SupportClosing.EXPIRED, request=request)
        raise ForbiddenError(ErrorCode.SUPPORT_ENDED)
    if not has_platform_admin_session(request) or not support.in_live_workspace(visit):
        support.close(visit, SupportClosing.REVOKED, request=request)
        raise ForbiddenError(ErrorCode.SUPPORT_ENDED)
    return visit


def own_membership(authority: Authority) -> Membership:
    # Personal state and personal acts belong to the person's membership; nobody acts for them.
    if authority.membership is None:
        raise ForbiddenError(ErrorCode.MEMBERSHIP_REQUIRED)
    return authority.membership


def _member_authority(user: User, tenant_id: int, membership: Membership | None) -> Authority:
    if membership is None:
        raise ForbiddenError(ErrorCode.MEMBERSHIP_REQUIRED)
    return Authority(tenant_id, user, membership.role == WorkspaceRole.ADMIN, membership)


def _visit_authority(visit: SupportVisit, tenant_id: int) -> Authority:
    open_visit = (
        SupportVisit.objects.select_related("user")
        .filter(
            pk=visit.pk, tenant_id=tenant_id, closed_at__isnull=True, ends_at__gt=timezone.now()
        )
        .first()
    )
    if open_visit is None or not support.in_live_workspace(open_visit):
        raise ForbiddenError(ErrorCode.SUPPORT_ENDED)
    return Authority(tenant_id, open_visit.user, True, None)


def _changing_visit_authority(visit: SupportVisit, tenant_id: int) -> Authority:
    # Account, visit, then workspace, as every visit transaction; judged only once all are held.
    operator = User.objects.select_for_update().get(pk=visit.user_id)
    current = SupportVisit.objects.select_for_update().get(pk=visit.pk)
    if current.tenant_id != tenant_id:
        raise ForbiddenError(ErrorCode.SUPPORT_ENDED)
    tenant = Tenant.objects.select_for_update().get(pk=tenant_id)
    if (
        not is_platform_admin(operator)
        or tenant.deleted_at is not None
        or current.closed_at is not None
        or current.ends_at <= timezone.now()
    ):
        raise ForbiddenError(ErrorCode.SUPPORT_ENDED)
    if not support.is_editing(current):
        raise ForbiddenError(ErrorCode.SUPPORT_READ_ONLY)
    return Authority(tenant_id, operator, True, None)


def _platform_authority(user: User, tenant_id: int) -> Authority:
    require_platform_admin(user)
    return Authority(tenant_id, user, True, None)


def _with_role(authority: Authority, role: str | None) -> Authority:
    if role == WorkspaceRole.ADMIN and not authority.administrator:
        raise ForbiddenError(ErrorCode.WORKSPACE_ADMIN_REQUIRED)
    if role == WorkspaceRole.VIEWER and authority.administrator:
        raise ForbiddenError(ErrorCode.ADMIN_EDITS_DIRECTLY)
    return authority


def authorize(access: WorkspaceAccess, tenant_id: int, *, role: str | None = None) -> Authority:
    match access:
        case Member(user):
            authority = _member_authority(user, tenant_id, active_membership(user.pk, tenant_id))
        case Support(visit):
            authority = _visit_authority(visit, tenant_id)
        case Platform(user):
            authority = _platform_authority(user, tenant_id)
        case _ as unexpected:
            assert_never(unexpected)
    return _with_role(authority, role)


def authorize_under_lock(
    access: WorkspaceAccess, tenant_id: int, *, role: str | None = None
) -> Authority:
    """The judgment and locks of `authorize_change`, without recording a visit's change."""
    match access:
        case Member(user):
            membership = active_membership(user.pk, tenant_id)
            if membership is not None:
                # Tenant lock: no reassignment interleaves; outsiders never queue for it.
                Tenant.objects.select_for_update().get(pk=tenant_id)
                membership = active_membership(user.pk, tenant_id)
            authority = _member_authority(user, tenant_id, membership)
        case Support(visit):
            authority = _changing_visit_authority(visit, tenant_id)
        case Platform(user):
            authority = _platform_authority(user, tenant_id)
            lock_live_workspace(tenant_id)
        case _ as unexpected:
            assert_never(unexpected)
    return _with_role(authority, role)


def record_support_change(access: WorkspaceAccess) -> None:
    if isinstance(access, Support):
        support.record_change(access.visit, access.act)


def authorize_change(
    access: WorkspaceAccess, tenant_id: int, *, role: str | None = None
) -> Authority:
    authority = authorize_under_lock(access, tenant_id, role=role)
    record_support_change(access)
    return authority


def is_platform_admin(user: User | AnonymousUser) -> bool:
    return bool(user.is_active and user.is_staff and user.is_superuser)


def lock_platform_operator(operator_id: int) -> User | None:
    operator = User.objects.select_for_update(no_key=True).filter(pk=operator_id).first()
    return operator if operator is not None and is_platform_admin(operator) else None


def requires_admin_mfa(user: User | AnonymousUser) -> bool:
    return bool(user.is_staff or user.is_superuser)


def platform_accounts() -> QuerySet[User]:
    return User.objects.filter(Q(is_staff=True) | Q(is_superuser=True))


def has_platform_admin_session(request: HttpRequest) -> bool:
    return is_platform_admin(request.user) and has_mfa_evidence(request)


def require_platform_admin(actor: User) -> None:
    if not is_platform_admin(actor):
        raise ForbiddenError(ErrorCode.PLATFORM_ADMIN_REQUIRED)


def platform_actor(access: Platform) -> User:
    if not isinstance(access, Platform):
        raise PermissionDenied
    require_platform_admin(access.user)
    return access.user
