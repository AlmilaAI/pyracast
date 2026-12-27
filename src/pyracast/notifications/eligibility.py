from collections.abc import Iterable
from datetime import datetime

from pyracast.regions.delivery import delivery_is_on, delivery_on_at
from pyracast.regions.models import (
    AuditAction,
    AuditEvent,
    Region,
    RegionStatus,
    approved_at_current_revision,
)


def awaits_first_approval(region: Region) -> bool:
    return (
        region.status != RegionStatus.APPROVED
        and not AuditEvent.objects.filter(
            region=region, action=AuditAction.REGION_APPROVED
        ).exists()
    )


def region_can_notify(region: Region, revision: int, now: datetime) -> bool:
    return (
        region.deleted_at is None
        and region.status == RegionStatus.APPROVED
        and region.approved_revision == region.revision
        and region.approved_revision == revision
        and delivery_is_on(region, now)
    )


def revision_can_notify(region_id: int, revision: int, now: datetime) -> bool:
    return (
        Region.objects.active()
        .filter(
            approved_at_current_revision(),
            delivery_on_at(now),
            pk=region_id,
            approved_revision=revision,
        )
        .exists()
    )


def notifiable_regions(region_ids: Iterable[int], now: datetime) -> set[int]:
    return set(
        Region.objects.active()
        .filter(approved_at_current_revision(), delivery_on_at(now), pk__in=list(region_ids))
        .values_list("pk", flat=True)
    )
