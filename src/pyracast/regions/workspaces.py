from django.contrib.auth.models import User
from django.core.exceptions import ValidationError as DjangoValidationError
from django.core.validators import MaxLengthValidator
from django.db import transaction
from django.db.models import Exists, OuterRef, QuerySet
from django.utils.translation import gettext as _

from pyracast.accounts.authorization import platform_accounts
from pyracast.accounts.forms import (
    WORKSPACE_NAME_MAX_LENGTH,
    WORKSPACE_NAME_REQUIRED,
    workspace_name,
)
from pyracast.accounts.models import Membership, WorkspaceAdminChange, WorkspaceRole
from pyracast.accounts.operations import create_workspace
from pyracast.accounts.processes import lock_account
from pyracast.errors import CONTACT_EMAIL, ConflictError, DomainError, ErrorCode, ForbiddenError
from pyracast.regions.models import Region, approved_at_current_revision

MAX_UNAPPROVED_ADMINISTERED_WORKSPACES = 3


def require_workspace_name(value: str) -> str:
    try:
        cleaned = workspace_name(value)
        MaxLengthValidator(WORKSPACE_NAME_MAX_LENGTH)(cleaned)
    except DjangoValidationError as exc:
        raise DomainError(ErrorCode.INVALID_REQUEST, exc.messages[0], field="name") from exc
    if not cleaned:
        raise DomainError(ErrorCode.INVALID_REQUEST, WORKSPACE_NAME_REQUIRED, field="name")
    return cleaned


def approved_workspace_ids() -> QuerySet[Region, int]:
    """Workspaces with an active plant approved at its current revision."""
    return (
        Region.objects.active()
        .filter(approved_at_current_revision())
        .values_list("tenant_id", flat=True)
    )


def unapproved_administered_workspace_count(user_id: int) -> int:
    approved_locations = Region.objects.active().filter(
        approved_at_current_revision(),
        tenant_id=OuterRef("tenant_id"),
    )
    assigned_administration = WorkspaceAdminChange.objects.filter(
        tenant_id=OuterRef("tenant_id"),
        administrator_id=user_id,
    )
    return (
        Membership.objects.filter(user_id=user_id, role=WorkspaceRole.ADMIN)
        .exclude(Exists(approved_locations))
        .exclude(Exists(assigned_administration))
        .count()
    )


@transaction.atomic
def open_workspace(actor: User, name: str) -> Membership:
    cleaned_name = require_workspace_name(name)
    lock_account(actor.pk)
    if platform_accounts().filter(pk=actor.pk).exists():
        raise DomainError(ErrorCode.PLATFORM_ACCOUNT_CANNOT_JOIN)
    if not User.objects.filter(pk=actor.pk, is_active=True).exists():
        raise ForbiddenError(ErrorCode.PERMISSION_DENIED)
    if unapproved_administered_workspace_count(actor.pk) >= MAX_UNAPPROVED_ADMINISTERED_WORKSPACES:
        raise ConflictError(
            ErrorCode.UNAPPROVED_WORKSPACE_LIMIT,
            _(
                "You can open at most %(limit)s workspaces without an approved plant. "
                "Finish setting up one of them and wait for approval, "
                "or write to Pyracast: %(contact)s"
            )
            % {"limit": MAX_UNAPPROVED_ADMINISTERED_WORKSPACES, "contact": CONTACT_EMAIL},
        )
    return create_workspace(actor, cleaned_name)
