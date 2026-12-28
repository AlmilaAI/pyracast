from dataclasses import dataclass

from django.db import transaction

from pyracast.accounts.authorization import (
    WorkspaceAccess,
    authorize_under_lock,
    record_support_change,
)
from pyracast.accounts.models import WorkspaceRole
from pyracast.errors import ConflictError, DomainError, ErrorCode
from pyracast.plants.events import record_plant_event
from pyracast.plants.known_plants import SnowClearingEvidence, known_plant
from pyracast.plants.models import Plant, PlantEventAction, SnowClearing
from pyracast.plants.operations import EDIT_BLOCK_MESSAGES, plant_edit_block
from pyracast.regions.models import Region


@dataclass(frozen=True, slots=True)
class ClearingDetails:
    version: str
    declaration: SnowClearing | None
    evidence: SnowClearingEvidence | None
    run: int


def _version(plant: Plant, run: int, revision: int) -> str:
    return f"{plant.pk}.{run}.{revision}"


def clearing_details(plant: Plant) -> ClearingDetails:
    connection = getattr(plant, "epiasconnection", None)
    evidence = None
    if connection and connection.enabled:
        run = connection.revision
        facts = known_plant(connection.eic)
        if facts:
            evidence = facts.snow_clearing
    else:
        # Never connected and each gap between code runs have separate identities.
        run = -connection.revision if connection else 0
    declaration = (
        SnowClearing(plant.snow_clearing)
        if plant.snow_clearing_run == run and plant.snow_clearing is not None
        else None
    )
    return ClearingDetails(
        _version(plant, run, plant.snow_clearing_revision), declaration, evidence, run
    )


@transaction.atomic
def set_snow_clearing(
    access: WorkspaceAccess,
    tenant_id: int,
    region_id: int,
    plant_id: int,
    *,
    version: str,
    declaration: SnowClearing | None,
) -> ClearingDetails:
    actor = authorize_under_lock(access, tenant_id, role=WorkspaceRole.ADMIN).user
    region = Region.objects.active().select_for_update().get(pk=region_id, tenant_id=tenant_id)
    if block := plant_edit_block(region):
        raise DomainError(ErrorCode.PLANT_EDIT_BLOCKED, EDIT_BLOCK_MESSAGES[block])
    plant = Plant.objects.select_for_update().get(pk=plant_id, region=region)
    current = clearing_details(plant)
    if version != current.version:
        if (
            plant.snow_clearing_revision > 0
            and current.declaration == declaration
            and version == _version(plant, current.run, plant.snow_clearing_revision - 1)
        ):
            return current
        raise ConflictError(ErrorCode.PLANT_PARAMETERS_CHANGED)
    if current.declaration == declaration:
        return current
    record_support_change(access)
    plant.snow_clearing = declaration
    plant.snow_clearing_run = current.run if declaration else None
    plant.snow_clearing_revision += 1
    plant.save(update_fields=("snow_clearing", "snow_clearing_run", "snow_clearing_revision"))
    record_plant_event(
        PlantEventAction.SNOW_CLEARING_CHANGED,
        plant_id=plant.pk,
        actor=actor,
        details={
            "previous": current.declaration,
            "declaration": declaration,
            "run": current.run,
            "revision": plant.snow_clearing_revision,
        },
    )
    return ClearingDetails(
        _version(plant, current.run, plant.snow_clearing_revision),
        declaration,
        current.evidence,
        current.run,
    )
