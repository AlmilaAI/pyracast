from dataclasses import dataclass
from datetime import timedelta
from enum import StrEnum

from django.contrib.auth.models import User
from django.db import transaction
from django.utils import timezone
from django.utils.translation import gettext as _
from django.views.decorators.debug import sensitive_variables

from pyracast.accounts.audit import SecurityEvent, record_security_event
from pyracast.accounts.authorization import Platform, lock_platform_operator, platform_actor
from pyracast.accounts.models import Tenant
from pyracast.accounts.support import has_live_support_visit
from pyracast.errors import ConflictError, DomainError, ErrorCode, ForbiddenError
from pyracast.outreach.models import OPEN_PROOF_STATUSES, ProofDeclineReason, ProofRequest
from pyracast.outreach.models import AuthorityVerificationMethod as Method
from pyracast.outreach.models import ProofRequestStatus as Status
from pyracast.outreach.proof_access import issue_proof_token, proof_token_digest
from pyracast.outreach.proof_lifecycle import erase_proof
from pyracast.outreach.proof_preview import (
    Preview,
    Selection,
    eligible_mappings,
    memberships,
    preview_customer_proof,
)
from pyracast.plants.models import Plant

PUBLIC_MAILBOXES = frozenset(
    {
        "gmail.com",
        "googlemail.com",
        "hotmail.com",
        "hotmail.com.tr",
        "outlook.com",
        "outlook.com.tr",
        "live.com",
        "msn.com",
        "icloud.com",
        "me.com",
        "yahoo.com",
        "yahoo.com.tr",
        "yandex.com",
        "yandex.com.tr",
        "yandex.ru",
        "protonmail.com",
        "proton.me",
        "mail.com",
        "aol.com",
    }
)
LINK_DAYS = (7, 14, 30)


class Action(StrEnum):
    VERIFY = "verify"
    RELEASE = "release"
    WAIT = "mark_insufficient_history"
    DECLINE = "decline"
    REVOKE = "revoke"
    ERASE = "erase"


@dataclass(frozen=True)
class Authority:
    method: str
    note: str
    confirmed_eic: str


def _operator(access: Platform) -> User:
    actor = lock_platform_operator(platform_actor(access).pk)
    if actor is None:
        raise ForbiddenError(ErrorCode.PLATFORM_ADMIN_REQUIRED)
    if has_live_support_visit(actor.pk):
        raise ForbiddenError(ErrorCode.SUPPORT_READ_ONLY)
    return actor


def _locked(request_id: int, revision: int) -> ProofRequest:
    row = ProofRequest.objects.select_for_update().get(pk=request_id)
    if row.erased_at or row.revision != revision:
        raise ConflictError(ErrorCode.PROOF_REQUEST_CHANGED)
    return row


def _verify(row: ProofRequest, preview: Preview, authority: Authority, actor: User) -> None:
    method = authority.method
    if method not in Method.values or not authority.note.strip() or len(authority.note) > 300:
        raise DomainError(ErrorCode.INVALID_REQUEST)
    if (
        method == Method.DOMAIN_MATCH
        and row.requester_email.rsplit("@", 1)[-1].rstrip(".").lower() in PUBLIC_MAILBOXES
    ):
        raise DomainError(
            ErrorCode.INVALID_REQUEST, _("Use a different check for a public mailbox.")
        )
    mapping = preview.mapping
    if method == Method.EXISTING_WORKSPACE and (
        not mapping or not memberships(row, mapping.scope.tenant_id).exists()
    ):
        raise DomainError(
            ErrorCode.INVALID_REQUEST, _("This address is not a member of the selected workspace.")
        )
    if mapping and not row.requested_eic and authority.confirmed_eic != mapping.eic:
        raise DomainError(ErrorCode.INVALID_REQUEST, _("Confirm the selected plant code."))
    row.verification_method = method
    row.verification_note = authority.note.strip()
    row.verified_by = actor
    row.verified_at = timezone.now()


def _lock_mapping(preview: Preview) -> None:
    if mapping := preview.mapping:
        scope = mapping.scope
        Tenant.objects.select_for_update().get(pk=scope.tenant_id)
        if not Plant.objects.select_for_update().filter(pk=scope.plant_id).exists():
            raise ConflictError(ErrorCode.PROOF_REQUEST_CHANGED)


@sensitive_variables("raw_token")
def review_request(
    access: Platform,
    row: ProofRequest,
    revision: int,
    selection: Selection,
    action: Action,
    *,
    authority: Authority,
    preview_digest: str,
    ttl_days: int,
) -> tuple[ProofRequest, str] | None:
    if row.revision != revision or row.erased_at or row.status == Status.DECLINED:
        raise ConflictError(ErrorCode.PROOF_REQUEST_CHANGED)
    # The evidence reader opens its own repeatable-read snapshot.
    preview = preview_customer_proof(access, row, selection)
    with transaction.atomic():
        actor = _operator(access)
        _lock_mapping(preview)
        locked = _locked(row.pk, revision)
        if preview.mapping and eligible_mappings(locked, selection.plant_id) != [preview.mapping]:
            raise ConflictError(ErrorCode.PROOF_REQUEST_CHANGED)
        if action != Action.RELEASE and locked.status not in OPEN_PROOF_STATUSES:
            raise ConflictError(ErrorCode.PROOF_REQUEST_CHANGED)
        _verify(locked, preview, authority, actor)
        locked.display_plant_name = preview.payload["plant_name"] or ""
        locked.plant_id = selection.plant_id
        locked.period_first_day = selection.first_day
        locked.period_last_day = selection.last_day
        raw_token = None
        if action == Action.RELEASE:
            raw_token = _release(locked, actor, preview, preview_digest, ttl_days)
        elif action == Action.WAIT and preview.payload["status"] == "insufficient_history":
            locked.status = Status.INSUFFICIENT_HISTORY
        elif action == Action.VERIFY:
            locked.status = Status.VERIFIED
        else:
            raise ConflictError(ErrorCode.PROOF_NOT_READY)
        locked.revision += 1
        locked.save()
        return (locked, raw_token) if raw_token else None


@sensitive_variables("raw_token")
def _release(row: ProofRequest, actor: User, preview: Preview, digest: str, ttl_days: int) -> str:
    if preview.payload["status"] != "ready" or not preview.mapping or ttl_days not in LINK_DAYS:
        raise ConflictError(ErrorCode.PROOF_NOT_READY)
    if digest != preview.digest:
        raise ConflictError(ErrorCode.PROOF_PREVIEW_STALE)
    now = timezone.now()
    raw_token = issue_proof_token()
    row.token_hash = proof_token_digest(raw_token)
    row.released_payload = preview.payload
    row.first_released_at = row.first_released_at or now
    row.released_at = now
    row.released_by = actor
    row.expires_at = now + timedelta(days=ttl_days)
    row.revoked_at = row.revoked_by = None
    row.status = Status.RELEASED
    record_security_event(SecurityEvent.PROOF_LINK_RELEASED, user_id=actor.pk, target_id=row.pk)
    return raw_token


@transaction.atomic
def close_request(
    access: Platform, request_id: int, revision: int, action: Action, reason: str
) -> None:
    actor = _operator(access)
    row = _locked(request_id, revision)
    now = timezone.now()
    if action == Action.ERASE:
        erase_proof(row, now, reason="operator", actor_id=actor.pk)
        return
    if (
        action == Action.DECLINE
        and row.status in OPEN_PROOF_STATUSES
        and reason in ProofDeclineReason.values
    ):
        row.status = Status.DECLINED
        row.declined_at = now
        row.declined_by = actor
        row.decline_reason = reason
    elif (
        action == Action.REVOKE
        and row.status == Status.RELEASED
        and row.expires_at
        and row.expires_at > now
    ):
        row.token_hash = None
        row.revoked_by = actor
        row.revoked_at = now
        row.status = Status.EXPIRED
        record_security_event(
            SecurityEvent.PROOF_LINK_REVOKED, user_id=actor.pk, target_id=row.pk, reason="operator"
        )
    else:
        raise ConflictError(ErrorCode.PROOF_REQUEST_CHANGED)
    row.revision += 1
    row.save()
