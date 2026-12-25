from collections.abc import Sequence
from dataclasses import dataclass

from django.db import models
from django.db.models import QuerySet
from django.utils import timezone

from pyracast.plants.models import Plant
from pyracast.plants.operations import PlantEditBlock, plant_edit_block
from pyracast.regions.delivery import delivery_is_on
from pyracast.regions.models import Region, RegionStatus
from pyracast.regions.review import with_review_outcome


class SiteAttention(models.TextChoices):
    SETUP_INCOMPLETE = "setup_incomplete"
    REVIEW_REJECTED = "review_rejected"
    SUSPENDED = "suspended"
    FORECASTS_OFF = "forecasts_off"


@dataclass(frozen=True)
class Site:
    region: Region
    plant: Plant | None

    @property
    def edit_blocked_reason(self) -> PlantEditBlock | None:
        return plant_edit_block(self.region)

    @property
    def attention(self) -> SiteAttention | None:
        if self.region.status == RegionStatus.SUSPENDED:
            return SiteAttention.SUSPENDED
        if self.plant is None:
            return SiteAttention.SETUP_INCOMPLETE
        if self.region.status == RegionStatus.REJECTED:
            return SiteAttention.REVIEW_REJECTED
        if not delivery_is_on(self.region, timezone.now()):
            return SiteAttention.FORECASTS_OFF
        return None


def site_queryset(tenant_id: int) -> QuerySet[Region]:
    return with_review_outcome(Region.objects.active().filter(tenant_id=tenant_id)).order_by("id")


def sites(regions: Sequence[Region], plants: QuerySet[Plant]) -> list[Site]:
    by_region: dict[int, Plant] = {}
    for plant in plants.filter(region__in=regions).order_by("id"):
        by_region.setdefault(plant.region_id, plant)
    return [Site(region, by_region.get(region.pk)) for region in regions]
