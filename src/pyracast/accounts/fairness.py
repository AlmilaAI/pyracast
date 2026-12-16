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
    # Lock the lane before the workspace, in the transaction that takes the job lease.
    cursors = [ServiceCursor(scope=scope, last_workspace_id=workspace_id, updated_at=now)]
    if workspace_id and item_id:
        cursors.append(
            ServiceCursor(
                scope=scope, workspace_id=workspace_id, last_item_id=item_id, updated_at=now
            )
        )
    ServiceCursor.objects.bulk_create(
        cursors,
        update_conflicts=True,
        unique_fields=("scope", "workspace_id"),
        update_fields=("last_workspace_id", "last_item_id", "updated_at"),
    )
    counter = "internal_claims" if is_internal else "ordinary_claims"
    ServiceCursor.objects.filter(scope=scope, workspace_id=0).update(
        **{counter: models.F(counter) + 1}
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
