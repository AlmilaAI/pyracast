from datetime import datetime, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

from pyracast.accounts.authorization import Member
from pyracast.metering.models import EpiasConnection
from pyracast.plants.models import Plant
from pyracast.plants.production import production_history
from pyracast.plants.production_changes import (
    ObservationImportResult,
    ProductionAction,
    ProductionChange,
    change_production,
)
from tests.support.domain import System
from tests.support.meter_periods import meter_source


def write(
    system: System,
    plant: Plant,
    changes: list[ProductionChange],
    *,
    unit: str = "MWh",
    confirm_implausible: bool = False,
) -> ObservationImportResult:
    assert plant.current_configuration_id is not None
    return change_production(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        configuration_id=plant.current_configuration_id,
        unit=unit,
        changes=changes,
        confirm_implausible=confirm_implausible,
    )


def edit(
    start: datetime,
    energy: float | Decimal = 1,
    *,
    revision_id: int | None = None,
    action: ProductionAction = "set",
    minutes: int = 60,
    quality: str = "valid",
    expected_revert_token: str | None = None,
) -> ProductionChange:
    decimal_energy = energy if isinstance(energy, Decimal) else Decimal(str(energy))
    return ProductionChange(
        start,
        start + timedelta(minutes=minutes),
        revision_id,
        action,
        decimal_energy,
        quality,
        "meter",
        expected_revert_token=expected_revert_token,
    )


def revert_token(plant: Plant, start: datetime, *, minutes: int = 60) -> str:
    zone = (
        plant.current_configuration.timezone
        if plant.current_configuration is not None
        else plant.region.timezone
    )
    day = start.astimezone(ZoneInfo(zone)).date()
    end = start + timedelta(minutes=minutes)
    history = production_history(plant, start_date=day, end_date=day, native_intervals=True)
    for row in history["intervals"]:
        if row["starts_at"] == start and row["ends_at"] == end:
            outcome = row["revert_effective"]
            assert outcome is not None
            return str(outcome["token"])
    raise AssertionError(f"No revertable interval for {start.isoformat()}..{end.isoformat()}")


def provider(system: System, plant: Plant) -> EpiasConnection:
    return meter_source(plant, system.member)
