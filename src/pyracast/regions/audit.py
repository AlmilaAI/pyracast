from collections.abc import Mapping
from typing import TYPE_CHECKING

from django.contrib.auth.models import User

from pyracast.event_details import BOOLEAN, INTEGER, OPTIONAL_INTEGER, TEXT, DetailShape, shaped
from pyracast.regions.models import AuditAction, AuditEvent, Region

if TYPE_CHECKING:
    from pyracast.connections.models import ProviderAccount

BINDING: DetailShape = {"binding_id": INTEGER}
LOCATION_REQUEST: DetailShape = {"request_id": INTEGER}
# The reason is written for the customer and read by every member of the plant's workspace.
REVIEW_REASON: DetailShape = {"reason": TEXT}
AUDIT_DETAILS: Mapping[str, DetailShape] = {
    AuditAction.REGION_CREATED: {},
    AuditAction.REGION_RENAMED: {},
    AuditAction.LOCATION_CHANGE_REQUESTED: LOCATION_REQUEST,
    AuditAction.LOCATION_CHANGE_APPROVED: LOCATION_REQUEST,
    AuditAction.LOCATION_CHANGE_REJECTED: LOCATION_REQUEST,
    AuditAction.LOCATION_CHANGE_WITHDRAWN: LOCATION_REQUEST,
    AuditAction.LOCATION_CHANGE_REBASED: {},
    AuditAction.BINDING_CONFIGURED: BINDING,
    AuditAction.CONNECTION_VALIDATED: BINDING,
    AuditAction.CONNECTION_VALIDATION_FAILED: {
        **BINDING,
        "error_code": TEXT,
        "status_code": OPTIONAL_INTEGER,
    },
    AuditAction.REGION_APPROVED: {"binding_id": OPTIONAL_INTEGER},
    AuditAction.REGION_REJECTED: REVIEW_REASON,
    AuditAction.REGION_SUSPENDED: REVIEW_REASON,
    AuditAction.REGION_RESUBMITTED: {},
    AuditAction.REGION_TRASHED: {},
    AuditAction.REGION_RESTORED: {},
    AuditAction.COLLECTION_SCHEDULE_UPDATED: {},
    AuditAction.REMINDER_SCHEDULE_UPDATED: {
        "schedule_revision": INTEGER,
        "visible_recipients": INTEGER,
        "visible_outside": INTEGER,
    },
    AuditAction.HISTORICAL_REFERENCE_IMPORTED: {},
    AuditAction.REFERENCE_CAPACITY_NORMALIZED: {},
    AuditAction.PROVIDER_ACCOUNT_CREATED: {},
    AuditAction.PROVIDER_SECRET_ROTATED: {},
    AuditAction.PROVIDER_COOLDOWN_CLEARED: {},
}


def record_audit(
    action: str,
    *,
    actor: User,
    revision: int,
    region: Region | None = None,
    provider_account: ProviderAccount | None = None,
    details: Mapping[str, object] | None = None,
) -> AuditEvent:
    shapes = AUDIT_DETAILS
    if (
        action == AuditAction.REGION_SUSPENDED
        and details
        and details.get("cause") == "location_error"
    ):
        shapes = {action: {**REVIEW_REASON, "cause": TEXT, "request_id": OPTIONAL_INTEGER}}
    elif (
        action == AuditAction.LOCATION_CHANGE_REJECTED
        and details
        and details.get("superseded_by_correction") is True
    ):
        shapes = {action: {**LOCATION_REQUEST, "superseded_by_correction": BOOLEAN}}
    return AuditEvent.objects.create(
        actor=actor,
        region=region,
        provider_account=provider_account,
        action=action,
        revision=revision,
        details=shaped("audit", action, details or {}, shapes),
    )
