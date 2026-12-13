from django.db import transaction

from pyracast.accounts.authorization import WorkspaceAccess
from pyracast.plants.capacity import Values
from pyracast.plants.operations import create_plant
from pyracast.plants.parameters import PlantParameters
from pyracast.plants.regime import InitialRegime
from pyracast.plants.sites import site_queryset
from pyracast.regions.models import Region
from pyracast.regions.operations import submit_region


def submit_site(
    access: WorkspaceAccess,
    tenant_id: int,
    parameters: PlantParameters,
    capacity: Values,
    *,
    latitude: float,
    longitude: float,
    regime: InitialRegime | None = None,
) -> Region:
    with transaction.atomic():
        region = submit_region(
            access,
            tenant_id,
            name=parameters.name,
            latitude=latitude,
            longitude=longitude,
        )
        create_plant(access, tenant_id, region.pk, parameters, capacity, regime=regime)
        return site_queryset(tenant_id).get(pk=region.pk)
