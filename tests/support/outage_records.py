from datetime import date, datetime

from pyracast.accounts.authorization import Member
from pyracast.incidents.models import PlantIncident
from pyracast.incidents.operations import create_incident
from pyracast.irradiance import local_day_bounds
from pyracast.plants.models import Plant
from tests.support.domain import System


def record_outage(
    system: System,
    plant: Plant,
    starts_at: datetime,
    ends_at: datetime | None,
    effect: str,
    *,
    panels_mw: float | None = None,
) -> PlantIncident:
    return create_incident(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        kind="inverter",
        title="Recorded outage",
        notes="",
        starts_at=starts_at,
        ends_at=ends_at,
        effect=effect,
        stations_out=[],
        available_dc_mw=panels_mw,
    )


def local_midnight(plant: Plant, day: date) -> datetime:
    configuration = plant.current_configuration
    assert configuration is not None
    return local_day_bounds(day, configuration.timezone)[0]
