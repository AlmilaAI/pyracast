from datetime import datetime

from django.db import models
from django.db.models import Case, OuterRef, QuerySet, Subquery, When, Window
from django.db.models.functions import RowNumber

from .models import ServiceCursor


def band(lane: str, internal: bool) -> str:
    return f"{lane}:{'internal' if internal else 'ordinary'}"


def preferred[M: models.Model](rows: QuerySet[M], field: str) -> QuerySet[M]:
    ordinary = rows.filter(**{field: False})
    return ordinary if ordinary.exists() else rows.filter(**{field: True})


def advance_turn(
    scope: str, *, workspace_id: int, item_id: int, is_internal: bool, now: datetime
) -> None:
    # Always take the lane before the workspace, after the job lease.
    lane, _ = ServiceCursor.objects.select_for_update().get_or_create(
        scope=scope, workspace_id=0, defaults={"updated_at": now}
    )
    lane.last_workspace_id = workspace_id
    lane.updated_at = now
    if is_internal:
        lane.internal_claims += 1
    else:
        lane.ordinary_claims += 1
    lane.save()
    if workspace_id and item_id:
        ServiceCursor.objects.update_or_create(
            scope=scope,
            workspace_id=workspace_id,
            defaults={"last_item_id": item_id, "updated_at": now},
        )


def read_discovery_cursor(scope: str) -> int:
    return (
        ServiceCursor.objects.filter(scope=scope, workspace_id=0)
        .values_list("last_item_id", flat=True)
        .first()
        or 0
    )


def advance_discovery_cursor(scope: str, last_id: int, now: datetime) -> None:
    ServiceCursor.objects.update_or_create(
        scope=scope, workspace_id=0, defaults={"last_item_id": last_id, "updated_at": now}
    )


def rotation(scope: str, workspace: str, plant: str) -> dict[str, models.Expression]:
    cursors = ServiceCursor.objects.filter(scope=scope)
    root = cursors.filter(workspace_id=0).values("last_workspace_id")
    local = cursors.filter(workspace_id=OuterRef(workspace)).values("last_item_id")
    return {
        "workspace_wrap": Case(When(**{workspace + "__lte": Subquery(root)}, then=1), default=0),
        "plant_wrap": Case(When(**{plant + "__lte": Subquery(local)}, then=1), default=0),
    }


def select_fair_ids[M: models.Model](
    scope: str,
    rows: QuerySet[M],
    *,
    tenant_field: str,
    plant_field: str,
    limit: int,
    buckets: tuple[str, ...] = (),
    order: tuple[str, ...] = ("available_at", "pk"),
) -> list[int]:
    ranked = rows.alias(**rotation(scope, tenant_field, plant_field)).alias(
        service_round=Window(
            RowNumber(),
            partition_by=(*buckets, tenant_field),
            order_by=("plant_wrap", plant_field, *order),
        )
    )
    return list(
        ranked.order_by(*buckets, "service_round", "workspace_wrap", tenant_field).values_list(
            "pk", flat=True
        )[:limit]
    )
