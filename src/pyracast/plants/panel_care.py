from django.db import transaction

from pyracast.accounts.authorization import (
    WorkspaceAccess,
    authorize_under_lock,
    record_support_change,
)
from pyracast.accounts.models import WorkspaceRole
from pyracast.errors import DomainError, ErrorCode
from pyracast.plants.events import record_plant_event
from pyracast.plants.models import PanelWashing, Plant, PlantEventAction, SnowClearing
from pyracast.plants.operations import EDIT_BLOCK_MESSAGES, StaleParametersError, plant_edit_block
from pyracast.regions.models import Region


@transaction.atomic
def save(
    access: WorkspaceAccess,
    tenant_id: int,
    region_id: int,
    plant_id: int,
    *,
    parameters_revision: int,
    panel_washing: PanelWashing | None,
    snow_clearing: SnowClearing | None,
) -> Plant:
    actor = authorize_under_lock(access, tenant_id, role=WorkspaceRole.ADMIN).user
    region = Region.objects.active().select_for_update().get(pk=region_id, tenant_id=tenant_id)
    if block := plant_edit_block(region):
        raise DomainError(ErrorCode.PLANT_EDIT_BLOCKED, EDIT_BLOCK_MESSAGES[block])
    plant = Plant.objects.select_for_update().get(pk=plant_id, region=region)
    if (plant.panel_washing, plant.snow_clearing) == (panel_washing, snow_clearing):
        return plant
    if plant.parameters_revision != parameters_revision:
        raise StaleParametersError(plant)
    record_support_change(access)
    plant.panel_washing = panel_washing
    plant.snow_clearing = snow_clearing
    plant.parameters_revision += 1
    plant.save(update_fields=("panel_washing", "snow_clearing", "parameters_revision"))
    record_plant_event(
        PlantEventAction.PANEL_CARE_CHANGED,
        plant_id=plant.pk,
        actor=actor,
        details={
            "panel_washing": panel_washing,
            "snow_clearing": snow_clearing,
            "revision": plant.parameters_revision,
        },
    )
    return plant
