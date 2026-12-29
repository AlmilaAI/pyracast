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
    Platform,
    is_platform_admin,
    lock_platform_operator,
)
from pyracast.accounts.models import Tenant
from pyracast.accounts.operations import log_workspace
from pyracast.accounts.support import has_live_support_visit
from pyracast.errors import ConflictError, DomainError, ErrorCode, ForbiddenError
from pyracast.outreach.models import WorkspaceCallRecord

logger = logging.getLogger("pyracast.outreach.call_records")

CALL_NOTE_MAX_LENGTH: Final[int] = 1000
_EMAIL_PATTERN = re.compile(r"\S+@\S+\.\S+")
_DATE_PATTERN = re.compile(r"\b(?:\d{4}[.-]\d{2}[.-]\d{2}|\d{2}[.-]\d{2}[.-]\d{4})\b")
_PHONE_SPAN = re.compile(r"(?<!\d)\+?\d[\d\s().-]{6,}\d(?!\d)")


def _invalid_call_note_message() -> str:
    return _("Save email addresses and phone numbers in Contacts. Remove them from the call note.")


class _Unset:
    pass


UNSET: Final[_Unset] = _Unset()
type Maybe[T] = T | _Unset


@dataclass(frozen=True, slots=True)
class CallRecord:
    revision: int
    call_note: str
    do_not_call: bool
    updated_at: datetime | None


@dataclass(frozen=True, slots=True)
class CallRecordChange:
    call_note: Maybe[str] = UNSET
    do_not_call: Maybe[bool] = UNSET


def _contains_phone(text: str) -> bool:
    without_dates = _DATE_PATTERN.sub(" ", text)
    return any(
        sum(ch.isdigit() for ch in match.group(0)) >= 7
        for match in _PHONE_SPAN.finditer(without_dates)
    )


def _clean_call_note(value: object) -> str:
    if not isinstance(value, str):
        raise DomainError(
            ErrorCode.INVALID_REQUEST,
            _invalid_call_note_message(),
            field="call_note",
        )
    normalized = value.replace("\r\n", "\n").replace("\r", "\n")
    if any(unicodedata.category(ch)[0] == "C" and ch != "\n" for ch in normalized):
        raise DomainError(
            ErrorCode.INVALID_REQUEST,
            _invalid_call_note_message(),
            field="call_note",
        )
    cleaned = normalized.strip()
    if not cleaned:
        return ""
    if (
        len(cleaned) > CALL_NOTE_MAX_LENGTH
        or _EMAIL_PATTERN.search(cleaned)
        or _contains_phone(cleaned)
    ):
        raise DomainError(
            ErrorCode.INVALID_REQUEST,
            _invalid_call_note_message(),
            field="call_note",
        )
    return cleaned


def _clean_do_not_call(value: object) -> bool:
    if not isinstance(value, bool):
        raise DomainError(
            ErrorCode.INVALID_REQUEST,
            _("Choose true or false for do_not_call."),
            field="do_not_call",
        )
    return value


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


def _from_row(row: WorkspaceCallRecord | None) -> CallRecord:
    if row is None:
        return CallRecord(revision=0, call_note="", do_not_call=False, updated_at=None)
    return CallRecord(
        revision=row.revision,
        call_note=row.call_note,
        do_not_call=row.do_not_call,
        updated_at=row.updated_at,
    )


def _require_platform_read(access: Platform) -> None:
    if not isinstance(access, Platform) or not is_platform_admin(access.user):
        raise ForbiddenError(ErrorCode.PLATFORM_ADMIN_REQUIRED)
    if has_live_support_visit(access.user.pk):
        raise ForbiddenError(ErrorCode.SUPPORT_READ_ONLY)


def _require_platform_write(access: Platform) -> User:
    if (
        not isinstance(access, Platform)
        or (actor := lock_platform_operator(access.user.pk)) is None
    ):
        raise ForbiddenError(ErrorCode.PLATFORM_ADMIN_REQUIRED)
    if has_live_support_visit(actor.pk):
        raise DomainError(
            ErrorCode.SUPPORT_READ_ONLY,
            _("End the support visit before editing the call record."),
            status=403,
        )
    return actor


def _require_ordinary_tenant(tenant_id: int, *, locked: bool) -> Tenant:
    queryset = Tenant.objects.select_for_update() if locked else Tenant.objects.all()
    tenant = queryset.filter(pk=tenant_id, is_internal=False).first()
    if tenant is None:
        raise DomainError(ErrorCode.NOT_FOUND, status=404)
    return tenant


def workspace_call_record(access: Platform, tenant_id: int) -> CallRecord:
    _require_platform_read(access)
    _require_ordinary_tenant(tenant_id, locked=False)
    row = WorkspaceCallRecord.objects.filter(tenant_id=tenant_id).first()
    return _from_row(row)


@transaction.atomic
def change_workspace_call_record(
    access: Platform,
    tenant_id: int,
    *,
    change: CallRecordChange,
    expected_revision: int,
) -> CallRecord:
    revision = _validate_revision(expected_revision)
    next_note = (
        UNSET if isinstance(change.call_note, _Unset) else _clean_call_note(change.call_note)
    )
    next_flag = (
        UNSET if isinstance(change.do_not_call, _Unset) else _clean_do_not_call(change.do_not_call)
    )

    actor = _require_platform_write(access)
    tenant = _require_ordinary_tenant(tenant_id, locked=True)
    row = WorkspaceCallRecord.objects.select_for_update().filter(tenant=tenant).first()
    current = _from_row(row)
    if current.revision != revision:
        raise ConflictError(
            ErrorCode.CONFLICT,
            _("The call record has changed. Refresh the page and try again."),
        )

    note = current.call_note if isinstance(next_note, _Unset) else next_note
    do_not_call = current.do_not_call if isinstance(next_flag, _Unset) else next_flag
    if (note, do_not_call) == (current.call_note, current.do_not_call):
        return current

    now = timezone.now()
    if row is None:
        row = WorkspaceCallRecord.objects.create(
            tenant=tenant,
            call_note=note,
            do_not_call=do_not_call,
            revision=1,
            updated_at=now,
        )
    else:
        row.call_note = note
        row.do_not_call = do_not_call
        row.revision += 1
        row.updated_at = now
        row.save(update_fields=("call_note", "do_not_call", "revision", "updated_at"))
    log_workspace(actor, tenant, CHANGE, "Updated call record.")
    tenant_pk, actor_pk, next_rev, flag = tenant.pk, actor.pk, row.revision, row.do_not_call
    transaction.on_commit(
        lambda: logger.info(
            "workspace_call_record_saved tenant_id=%s actor_id=%s revision=%s do_not_call=%s",
            tenant_pk,
            actor_pk,
            next_rev,
            flag,
        )
    )
    return _from_row(row)
