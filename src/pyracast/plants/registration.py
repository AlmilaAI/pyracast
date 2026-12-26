from collections.abc import Callable
from typing import TypedDict

from django.db import transaction
from django.utils import timezone

from pyracast.accounts.authorization import WorkspaceAccess, authorize_change
from pyracast.accounts.models import WorkspaceRole
from pyracast.plants import operations
from pyracast.plants.capacity import Values, local_day
from pyracast.plants.models import Plant
from pyracast.plants.parameters import PlantParameters
from pyracast.plants.regime import InitialRegime
from pyracast.plants.registration_rules import (
    BuiltRegistration,
    RegistrationAnswers,
    build_registration,
)
from pyracast.regions.models import Region
from pyracast.regions.operations import submit_region


class Coordinates(TypedDict):
    latitude: float
    longitude: float


def register_plant(
    access: WorkspaceAccess,
    tenant_id: int,
    registration: RegistrationAnswers,
    *,
    location: Coordinates | None = None,
    region_id: int | None = None,
    on_plant_created: Callable[[Plant, BuiltRegistration], None] | None = None,
) -> Plant:
    """Creates a plant whole (plus its site when new) inside one atomic transaction."""
    if location is not None and region_id is not None:
        raise ValueError("Specify exactly one of location or region_id.")
    with transaction.atomic():
        if location is not None:
            region = submit_region(
                access,
                tenant_id,
                name=registration.name,
                latitude=location["latitude"],
                longitude=location["longitude"],
            )
        elif region_id is not None:
            authorize_change(access, tenant_id, role=WorkspaceRole.ADMIN)
            region = (
                Region.objects.active().select_for_update().get(pk=region_id, tenant_id=tenant_id)
            )
        else:
            raise ValueError("Specify exactly one of location or region_id.")
        today = local_day(timezone.now(), region.timezone)
        built = build_registration(registration, latitude=region.latitude, today=today)
        plant = operations.create_plant(
            access,
            tenant_id,
            region.pk,
            PlantParameters(
                name=registration.name,
                production_start=registration.production_start,
                measurement_basis=built.measurement_basis,
            ),
            Values(
                export_limit_mw=built.export_limit_mw,
                dc_capacity_mw=built.dc_capacity_mw,
                inverter_capacity_mw=built.inverter_capacity_mw,
                mounting_type=None,
                arrays=built.arrays,
                storage_present=built.storage_present,
                other_generation_present=built.other_generation_present,
                row_provenance=built.row_provenance,
            ),
            regime=InitialRegime(
                licence_kind=built.licence_kind,
                seller=built.seller,
                seller_other=built.seller_other,
                feeds_consumer_at_connection_point=built.consumer_at_point,
                connection_power_mw=built.connection_power_mw,
                seller_source=built.seller_source,
                scheme=built.scheme,
                scheme_ends_on=built.scheme_ends_on,
            ),
        )
        plant.region = region
        if on_plant_created is not None:
            on_plant_created(plant, built)
        return plant
