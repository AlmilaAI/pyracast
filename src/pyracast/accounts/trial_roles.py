from __future__ import annotations

import logging
import re
import unicodedata
from dataclasses import dataclass
from datetime import datetime
from typing import Final

from django.contrib.admin.models import CHANGE
from django.contrib.auth.models import User
from django.db import transaction
from django.utils import timezone
from django.utils.translation import gettext as _

from pyracast.accounts.authorization import (
    Member,
    Platform,
    authorize,
    authorize_under_lock,
    is_platform_admin,
    lock_platform_operator,
)
from pyracast.accounts.models import (
    ErrorCostBearer,
    Tenant,
    WorkspaceRole,
    WorkspaceTrialRoles,
)
from pyracast.accounts.operations import log_workspace
from pyracast.accounts.support import has_live_support_visit
from pyracast.errors import ConflictError, DomainError, ErrorCode, ForbiddenError

logger = logging.getLogger("pyracast.accounts.trial_roles")

ROLE_LABEL_MAX_LENGTH: Final[int] = 100
_EMAIL_PATTERN = re.compile(r"\S+@\S+\.\S+")
_URL_PATTERN = re.compile(r"(?:https?://|www\.)", re.IGNORECASE)
_DATE_PATTERN = re.compile(r"\b(?:\d{4}[.-]\d{2}[.-]\d{2}|\d{2}[.-]\d{2}[.-]\d{4})\b")
_PHONE_SPAN = re.compile(r"(?<!\d)\+?\d[\d\s().-]{6,}\d(?!\d)")


class _Unset:
    pass


UNSET: Final[_Unset] = _Unset()
type Maybe[T] = T | _Unset


@dataclass(frozen=True, slots=True)
class TrialRoles:
    revision: int
    error_cost_bearer: str
    kgup_filer_label: str
    outage_reporter_label: str
    updated_at: datetime | None


@dataclass(frozen=True, slots=True)
class TrialRolesChange:
    error_cost_bearer: Maybe[str] = UNSET
    kgup_filer_label: Maybe[str] = UNSET
    outage_reporter_label: Maybe[str] = UNSET


def _contains_phone(text: str) -> bool:
    without_dates = _DATE_PATTERN.sub(" ", text)
    return any(
        sum(ch.isdigit() for ch in match.group(0)) >= 7
        for match in _PHONE_SPAN.finditer(without_dates)
    )


def _has_disallowed_control(text: str) -> bool:
    return any((cat := unicodedata.category(ch))[0] == "C" or cat in {"Zl", "Zp"} for ch in text)


def _clean_bearer(value: object) -> str:
    if not isinstance(value, str):
        raise DomainError(
            ErrorCode.INVALID_REQUEST,
            _("Choose who bears error cost."),
            field="error_cost_bearer",
        )
    if value == "" or value in ErrorCostBearer.values:
        return value
    raise DomainError(
        ErrorCode.INVALID_REQUEST,
        _("Choose who bears error cost."),
        field="error_cost_bearer",
    )


def _clean_role_label(value: object, *, field: str) -> str:
    if not isinstance(value, str):
        raise DomainError(
            ErrorCode.INVALID_REQUEST,
            _("Enter a role or team name on one line without contact details or links."),
            field=field,
        )
    if _has_disallowed_control(value):
        raise DomainError(
            ErrorCode.INVALID_REQUEST,
            _("Enter a role or team name on one line without contact details or links."),
            field=field,
        )
    cleaned = value.strip()
    if not cleaned:
        return ""
    if (
        len(cleaned) > ROLE_LABEL_MAX_LENGTH
        or _EMAIL_PATTERN.search(cleaned)
        or _URL_PATTERN.search(cleaned)
        or _contains_phone(cleaned)
    ):
        raise DomainError(
            ErrorCode.INVALID_REQUEST,
            _("Enter a role or team name on one line without contact details or links."),
            field=field,
        )
    return cleaned


def _validate_revision(expected_revision: object) -> int:
    if isinstance(expected_revision, bool) or not isinstance(expected_revision, int):
        raise DomainError(
            ErrorCode.INVALID_REQUEST,
            _("Enter a valid revision."),
            field="expected_revision",
        )
    if expected_revision < 0:
        raise DomainError(
            ErrorCode.INVALID_REQUEST,
            _("Enter a valid revision."),
            field="expected_revision",
        )
    return expected_revision


def _from_row(row: WorkspaceTrialRoles | None) -> TrialRoles:
    if row is None:
        return TrialRoles(
            revision=0,
            error_cost_bearer="",
            kgup_filer_label="",
            outage_reporter_label="",
            updated_at=None,
        )
    return TrialRoles(
        revision=row.revision,
        error_cost_bearer=row.error_cost_bearer,
        kgup_filer_label=row.kgup_filer_label,
        outage_reporter_label=row.outage_reporter_label,
        updated_at=row.updated_at,
    )


def _require_ordinary_tenant(tenant_id: int, *, locked: bool) -> Tenant:
    queryset = Tenant.objects.select_for_update() if locked else Tenant.objects.all()
    tenant = queryset.filter(pk=tenant_id, is_internal=False).first()
    if tenant is None:
        raise DomainError(ErrorCode.NOT_FOUND, status=404)
    return tenant


def _authorize_read(access: Member | Platform, tenant_id: int) -> None:
    if isinstance(access, Platform):
        if not is_platform_admin(access.user):
            raise ForbiddenError(ErrorCode.PLATFORM_ADMIN_REQUIRED)
        if has_live_support_visit(access.user.pk):
            raise ForbiddenError(ErrorCode.SUPPORT_READ_ONLY)
        return
    if isinstance(access, Member):
        authorize(access, tenant_id)
        return
    raise ForbiddenError(ErrorCode.PERMISSION_DENIED)


def _authorize_write_under_lock(access: Member | Platform, tenant_id: int) -> tuple[User, Tenant]:
    if isinstance(access, Platform):
        actor = lock_platform_operator(access.user.pk)
        if actor is None:
            raise ForbiddenError(ErrorCode.PLATFORM_ADMIN_REQUIRED)
        if has_live_support_visit(actor.pk):
            raise ForbiddenError(ErrorCode.SUPPORT_READ_ONLY)
        return actor, _require_ordinary_tenant(tenant_id, locked=True)
    if isinstance(access, Member):
        authority = authorize_under_lock(access, tenant_id, role=WorkspaceRole.ADMIN)
        return authority.user, _require_ordinary_tenant(tenant_id, locked=False)
    raise ForbiddenError(ErrorCode.PERMISSION_DENIED)


def workspace_trial_roles(access: Member | Platform, tenant_id: int) -> TrialRoles:
    _authorize_read(access, tenant_id)
    _require_ordinary_tenant(tenant_id, locked=False)
    row = WorkspaceTrialRoles.objects.filter(tenant_id=tenant_id).first()
    return _from_row(row)


@transaction.atomic
def change_workspace_trial_roles(
    access: Member | Platform,
    tenant_id: int,
    *,
    change: TrialRolesChange,
    expected_revision: int,
) -> TrialRoles:
    revision = _validate_revision(expected_revision)
    next_bearer = (
        UNSET
        if isinstance(change.error_cost_bearer, _Unset)
        else _clean_bearer(change.error_cost_bearer)
    )
    next_filer = (
        UNSET
        if isinstance(change.kgup_filer_label, _Unset)
        else _clean_role_label(change.kgup_filer_label, field="kgup_filer_label")
    )
    next_reporter = (
        UNSET
        if isinstance(change.outage_reporter_label, _Unset)
        else _clean_role_label(change.outage_reporter_label, field="outage_reporter_label")
    )

    actor, tenant = _authorize_write_under_lock(access, tenant_id)
    row = WorkspaceTrialRoles.objects.select_for_update().filter(tenant=tenant).first()
    current = _from_row(row)
    if current.revision != revision:
        raise ConflictError(
            ErrorCode.CONFLICT,
            _("Trial roles have changed. Refresh the page and try again."),
        )

    bearer = current.error_cost_bearer if isinstance(next_bearer, _Unset) else next_bearer
    filer = current.kgup_filer_label if isinstance(next_filer, _Unset) else next_filer
    reporter = current.outage_reporter_label if isinstance(next_reporter, _Unset) else next_reporter
    if (bearer, filer, reporter) == (
        current.error_cost_bearer,
        current.kgup_filer_label,
        current.outage_reporter_label,
    ):
        return current

    now = timezone.now()
    if row is None:
        row = WorkspaceTrialRoles.objects.create(
            tenant=tenant,
            error_cost_bearer=bearer,
            kgup_filer_label=filer,
            outage_reporter_label=reporter,
            revision=1,
            updated_at=now,
        )
    else:
        row.error_cost_bearer = bearer
        row.kgup_filer_label = filer
        row.outage_reporter_label = reporter
        row.revision += 1
        row.updated_at = now
        row.save(
            update_fields=(
                "error_cost_bearer",
                "kgup_filer_label",
                "outage_reporter_label",
                "revision",
                "updated_at",
            )
        )
    if isinstance(access, Platform):
        log_workspace(actor, tenant, CHANGE, "Updated trial roles.")
    tenant_pk, actor_pk, next_rev = tenant.pk, actor.pk, row.revision
    transaction.on_commit(
        lambda: logger.info(
            "workspace_trial_roles_saved tenant_id=%s actor_id=%s revision=%s",
            tenant_pk,
            actor_pk,
            next_rev,
        )
    )
    return _from_row(row)
