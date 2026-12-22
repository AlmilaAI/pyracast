from collections.abc import Iterable

from pyracast.regions.models import Region, RegionStatus, approved_at_current_revision


def region_can_notify(region: Region, revision: int) -> bool:
    return (
        region.deleted_at is None
        and region.status == RegionStatus.APPROVED
        and region.approved_revision == region.revision
        and region.approved_revision == revision
    )


def revision_can_notify(region_id: int, revision: int) -> bool:
    return (
        Region.objects.active()
        .filter(approved_at_current_revision(), pk=region_id, approved_revision=revision)
        .exists()
    )


def notifiable_regions(region_ids: Iterable[int]) -> set[int]:
    return set(
        Region.objects.active()
        .filter(approved_at_current_revision(), pk__in=list(region_ids))
        .values_list("pk", flat=True)
    )
