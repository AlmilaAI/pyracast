from collections.abc import Sequence
from dataclasses import dataclass

from django.db import models, transaction
from django.db.models import QuerySet

from pyracast.accounts.authorization import WorkspaceAccess
from pyracast.plants.capacity import Values, with_latest_capacity
from pyracast.plants.models import Plant
from pyracast.plants.operations import PlantEditBlock, create_plant, plant_edit_block
from pyracast.plants.parameters import PlantParameters
from pyracast.regions.models import Region, RegionStatus
from pyracast.regions.operations import submit_region
from pyracast.regions.review import with_review_outcome


class SiteAttention(models.TextChoices):
    SETUP_INCOMPLETE = "setup_incomplete"
    REVIEW_REJECTED = "review_rejected"
    SUSPENDED = "suspended"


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
        return None


def site_queryset(tenant_id: int) -> QuerySet[Region]:
    return with_review_outcome(Region.objects.active().filter(tenant_id=tenant_id)).order_by("id")


def sites(regions: Sequence[Region]) -> list[Site]:
    plants: dict[int, Plant] = {}
    for plant in (
        with_latest_capacity(Plant.objects.filter(region__in=regions))
        .select_related("current_configuration", "submission", "region")
        .order_by("id")
    ):
        plants.setdefault(plant.region_id, plant)
    return [Site(region, plants.get(region.pk)) for region in regions]


def submit_site(
    access: WorkspaceAccess,
    tenant_id: int,
    parameters: PlantParameters,
    capacity: Values,
    *,
    latitude: float,
    longitude: float,
    eic_confirmed_as_registered: bool = False,
) -> Region:
    with transaction.atomic():
        region = submit_region(
            access,
            tenant_id,
            name=parameters.name,
            latitude=latitude,
            longitude=longitude,
        )
        create_plant(
            access,
            tenant_id,
            region.pk,
            parameters,
            capacity,
            eic_confirmed_as_registered=eic_confirmed_as_registered,
        )
        return site_queryset(tenant_id).get(pk=region.pk)
