from collections.abc import Iterable

from pyracast.regions.models import Region, approved_at_current_revision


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
