from pyracast.accounts.authorization import Member
from pyracast.plants.models import Plant
from pyracast.plants.production_changes import (
    ObservationImportResult,
    ObservationInput,
)
from tests.support.domain import System
from tests.support.production_files import enter_observations


def upload(system: System, plant: Plant, rows: list[ObservationInput]) -> ObservationImportResult:
    assert plant.current_configuration_id is not None
    return enter_observations(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        configuration_id=plant.current_configuration_id,
        unit="MWh",
        observations=rows,
    )
