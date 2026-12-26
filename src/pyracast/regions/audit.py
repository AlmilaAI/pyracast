import re
from collections.abc import Mapping
from datetime import date

from django.contrib.auth.models import User

from pyracast.eic import EIC_PATTERN
from pyracast.epias import MAX_MARKET_ID
from pyracast.event_details import (
    BOOLEAN,
    INTEGER,
    OPTIONAL_INTEGER,
    TEXT,
    DetailShape,
    Kind,
    shaped,
)
from pyracast.regions.models import AuditAction, AuditEvent, Region


def _identifier(value: object) -> bool:
    return type(value) is int and 1 <= value <= MAX_MARKET_ID


def _market_evidence(value: object) -> bool:
    if value is None:
        return True
    if not isinstance(value, dict):
        return False
    code = value.get("code")
    name = value.get("registered_name")
    common = {"kind", "code", "registered_name", "realtime_id", "settlement_id"}
    if not (
        isinstance(code, str)
        and re.fullmatch(EIC_PATTERN, code)
        and isinstance(name, str)
        and name.strip()
        and len(name) <= 300
        and _identifier(value.get("realtime_id"))
        and (value.get("settlement_id") is None or _identifier(value["settlement_id"]))
    ):
        return False
    if value.get("kind") == "connection":
        return value.keys() == common | {"connection_revision"} and _identifier(
            value["connection_revision"]
        )
    return (
        value.get("kind") == "proposal"
        and value.keys() == common | {"proposal_id", "proposal_state", "accepted_origin"}
        and _identifier(value["proposal_id"])
        and (value["proposal_state"], value["accepted_origin"])
        in (
            ("found", ""),
            ("accepted", "workspace"),
            ("accepted", "support_visit"),
        )
    )


OPTIONAL_MARKET_CODE_EVIDENCE = Kind("a reviewed market identity or null", _market_evidence)

_PUBLIC_RECORD_FACT_KEYS = frozenset(
    {
        "code",
        "name",
        "dc_capacity_mw",
        "permitted_power_mw",
        "place",
        "licence",
        "mounting",
        "production_start",
        "site_equipment",
    }
)
_PUBLIC_RECORD_STATUSES = frozenset({"agrees", "differs", "missing_in_record"})


def _public_record_audit(value: object) -> bool:
    if not isinstance(value, dict):
        return False
    if value.keys() != {"as_of", "eic", "verdict", "compared", "other_workspaces"}:
        return False
    as_of = value["as_of"]
    if not isinstance(as_of, str):
        return False
    try:
        date.fromisoformat(as_of)
    except ValueError:
        return False
    eic = value["eic"]
    if not (isinstance(eic, str) and re.fullmatch(EIC_PATTERN, eic)):
        return False
    if value["verdict"] not in ("agrees", "differs"):
        return False
    other_workspaces = value["other_workspaces"]
    if type(other_workspaces) is not int or other_workspaces < 0:
        return False
    compared = value["compared"]
    if not isinstance(compared, dict) or compared.keys() != _PUBLIC_RECORD_FACT_KEYS:
        return False
    for key, item in compared.items():
        if not isinstance(item, dict):
            return False
        if item.get("status") not in _PUBLIC_RECORD_STATUSES:
            return False
        required = {"status", "record", "entry"}
        allowed = required | ({"distance_km", "radius_km"} if key == "place" else set())
        if not (required <= item.keys() <= allowed):
            return False
    return True


PUBLIC_RECORD_AUDIT = Kind("a public record comparison summary", _public_record_audit)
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
    AuditAction.REGION_APPROVED: {"market_code": OPTIONAL_MARKET_CODE_EVIDENCE},
    AuditAction.REGION_REJECTED: REVIEW_REASON,
    AuditAction.REGION_SUSPENDED: REVIEW_REASON,
    AuditAction.REGION_RESUBMITTED: {},
    AuditAction.REGION_TRASHED: {
        "interrupted_proposal_id": OPTIONAL_INTEGER,
        "acceptance_source_id": OPTIONAL_INTEGER,
    },
    AuditAction.REGION_RESTORED: {},
    AuditAction.REMINDER_SCHEDULE_UPDATED: {
        "schedule_revision": INTEGER,
        "send_time": TEXT,
        "updates": TEXT,
        "visible_recipients": INTEGER,
        "visible_outside": INTEGER,
    },
    # Who asked for it is written for the operator; no workspace screen may show it.
    AuditAction.DELIVERY_ENDED: {"asked_by": TEXT},
    AuditAction.DELIVERY_RESUMED: {},
}


def record_audit(
    action: str,
    *,
    actor: User,
    revision: int,
    region: Region,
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
    elif action == AuditAction.REGION_APPROVED and details and "public_record" in details:
        shapes = {
            action: {
                "market_code": OPTIONAL_MARKET_CODE_EVIDENCE,
                "public_record": PUBLIC_RECORD_AUDIT,
            }
        }
    elif action == AuditAction.REGION_REJECTED and details and "public_record" in details:
        shapes = {action: {**REVIEW_REASON, "public_record": PUBLIC_RECORD_AUDIT}}
    return AuditEvent.objects.create(
        actor=actor,
        region=region,
        action=action,
        revision=revision,
        details=shaped("audit", action, details or {}, shapes),
    )
