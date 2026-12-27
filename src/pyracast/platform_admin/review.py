from __future__ import annotations

import math
from typing import Any

from pyracast.json_transforms import KT
from pyracast.platform_admin.activity import recent_activity_context
from pyracast.platform_admin.forms import ReviewDecisionForm
from pyracast.platform_admin.member_labels import member_label
from pyracast.platform_admin.operations_page import recent_work_context
from pyracast.platform_admin.plant_list import summarize_plant, workspace_regions
from pyracast.platform_admin.records import region_records
from pyracast.regions.models import (
    AuditAction,
    AuditEvent,
    LocationChangeStatus,
    RegionLocationChangeRequest,
)
from pyracast.regions.review import REVIEW_DECISIONS

MEAN_EARTH_RADIUS_KM = 6371.0088


def distance_km(start: tuple[float, float], end: tuple[float, float]) -> float:
    """Great-circle distance between two (latitude, longitude) points in degrees, on a sphere of
    the mean Earth radius: a review aid, not a survey measure."""
    lat1, lon1 = map(math.radians, start)
    lat2, lon2 = map(math.radians, end)
    half = (
        math.sin((lat2 - lat1) / 2) ** 2
        + math.cos(lat1) * math.cos(lat2) * math.sin((lon2 - lon1) / 2) ** 2
    )
    # Rounding can lift `half` a unit in the last place above 1 for antipodal points.
    return 2 * MEAN_EARTH_RADIUS_KM * math.asin(math.sqrt(min(1.0, half)))


def review_history(region_id: int) -> dict[str, Any]:
    """The latest review decision with its reason, and whether the customer resubmitted the
    plant after it."""
    events = list(
        AuditEvent.objects.filter(
            region_id=region_id, action__in=(*REVIEW_DECISIONS, AuditAction.REGION_RESUBMITTED)
        )
        .annotate(reason=KT("details__reason"))
        .order_by("-created_at", "-pk")
        .values("action", "reason", "created_at")[:2]
    )
    resubmitted = bool(events) and events[0]["action"] == AuditAction.REGION_RESUBMITTED
    decision = events[1 if resubmitted else 0] if len(events) > resubmitted else None
    return {
        "decision": decision and {**decision, "label": AuditAction(decision["action"]).label},
        "resubmitted_at": events[0]["created_at"] if resubmitted else None,
    }


def review_context(region_id: int) -> dict[str, Any]:
    region = workspace_regions().get(pk=region_id)
    summary = summarize_plant(region)
    work = recent_work_context(region.pk, limit=5, scopes=["deliveries"])
    return {
        "plant_summary": summary,
        "recent_deliveries": work["deliveries"],
        "recent_activity": recent_activity_context(region.pk),
        "region_records": region_records(region.pk),
        "review_history": review_history(region.pk),
        "review_form": ReviewDecisionForm(
            initial={"expected_revision": region.revision, "expected_status": region.status}
        ),
        "location_changes": [
            {
                "id": change.pk,
                "latitude": change.latitude,
                "longitude": change.longitude,
                "timezone": change.timezone,
                "reason": change.reason,
                "created_at": change.created_at,
                "requested_by": member_label(change.requested_by),
                "distance_km": distance_km(
                    (region.latitude, region.longitude), (change.latitude, change.longitude)
                ),
            }
            for change in RegionLocationChangeRequest.objects.filter(
                region=region, status=LocationChangeStatus.PENDING
            )
            .select_related("requested_by")
            .order_by("created_at", "pk")
        ],
    }
