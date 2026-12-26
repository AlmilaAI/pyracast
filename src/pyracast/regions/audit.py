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
_PUBLIC_RECORD_VERDICTS = frozenset({"agrees", "differs", "incomplete"})
_EPIAS_CARD_STATES = frozenset(
    {"", "automatic", "awaiting_customer", "checking", "needs_check", "not_connected"}
)


def _valid_iso_date(value: object) -> bool:
    if not isinstance(value, str):
        return False
    try:
        date.fromisoformat(value)
    except ValueError:
        return False
    return True


def _valid_compared_fact(key: str, item: object) -> bool:
    required = {"status", "record", "entry"}
    allowed = required | ({"distance_km", "radius_km"} if key == "place" else set())
    return (
        isinstance(item, dict)
        and item.get("status") in _PUBLIC_RECORD_STATUSES
        and required <= item.keys() <= allowed
    )


def _valid_optional_positive(value: object) -> bool:
    return value is None or (
        isinstance(value, int | float) and not isinstance(value, bool) and value > 0
    )


def _valid_pending_replacement(value: object) -> bool:
    return value is None or (
        isinstance(value, dict)
        and value.keys() == {"code", "registered_name", "state"}
        and all(isinstance(v, str) for v in value.values())
    )


def _public_record_audit(value: object) -> bool:
    return (
        isinstance(value, dict)
        and value.keys()
        == {
            "as_of",
            "eic",
            "verdict",
            "compared",
            "check_yourself",
            "inverter_capacity_mw",
            "province",
            "other_workspaces",
            "epias_card_state",
            "pending_replacement",
        }
        and _valid_iso_date(value["as_of"])
        and isinstance(value["eic"], str)
        and re.fullmatch(EIC_PATTERN, value["eic"]) is not None
        and value["verdict"] in _PUBLIC_RECORD_VERDICTS
        and isinstance(value["check_yourself"], list)
        and all(k in _PUBLIC_RECORD_FACT_KEYS for k in value["check_yourself"])
        and _valid_optional_positive(value["inverter_capacity_mw"])
        and (value["province"] is None or isinstance(value["province"], str))
        and type(value["other_workspaces"]) is int
        and value["other_workspaces"] >= 0
        and value["epias_card_state"] in _EPIAS_CARD_STATES
        and _valid_pending_replacement(value["pending_replacement"])
        and isinstance(value["compared"], dict)
        and value["compared"].keys() == _PUBLIC_RECORD_FACT_KEYS
        and all(_valid_compared_fact(k, item) for k, item in value["compared"].items())
    )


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
