from collections.abc import Iterable
from dataclasses import replace
from datetime import datetime
from decimal import Decimal

from pyracast.epias import EpiasCall, EpiasError, EpiasReading
from pyracast.plants.capacity import Row, capacity_rows, current_capacity, in_force, local_day
from pyracast.plants.forecasting import physical_power_ceiling_mw, power_ceiling_mw
from pyracast.plants.models import PlantConfiguration

# A true reading is never ten times the plant's power ceiling, whatever its basis; a larger hour
# means the market changed its unit.
IMPLAUSIBLE_CEILING_FACTOR = 10
# The own use of an idle plant stays within this share of the ceiling.
IDLE_DRAW_SHARE = Decimal("0.005")


def _ceiling_mw(configuration: PlantConfiguration, capacity: Row) -> Decimal:
    ceiling = power_ceiling_mw(configuration, capacity) or physical_power_ceiling_mw(capacity)
    # The float goes through its shortest text, so 0.41 MW bounds at exactly 4.1 MWh.
    return Decimal(str(ceiling))


def without_negative_hours(
    configuration: PlantConfiguration, readings: tuple[EpiasReading, ...]
) -> tuple[EpiasReading, ...]:
    """Read a small negative hour as zero and a larger one as missing."""
    if not any(reading.total is not None and reading.total < 0 for reading in readings):
        return readings
    installed = capacity_rows(current_capacity(configuration.plant_id))

    def read(reading: EpiasReading) -> EpiasReading:
        if reading.total is None or reading.total >= 0:
            return reading
        capacity = in_force(installed, local_day(reading.period_start, configuration.timezone))
        idle = capacity is not None and -reading.total <= IDLE_DRAW_SHARE * _ceiling_mw(
            configuration, capacity
        )
        return replace(reading, total=Decimal(0) if idle else None)

    return tuple(read(reading) for reading in readings)


def implausible_energy(
    configuration: PlantConfiguration | None, capacity: Row | None, energy: Decimal
) -> bool:
    return (
        configuration is not None
        and capacity is not None
        and energy > IMPLAUSIBLE_CEILING_FACTOR * _ceiling_mw(configuration, capacity)
    )


def refuse_implausible_energy(
    configuration: PlantConfiguration,
    hours: Iterable[tuple[datetime, Decimal | None]],
    call: EpiasCall,
) -> None:
    """Each hour carries its energy in MWh; one implausible hour refuses the whole answer."""
    installed = capacity_rows(current_capacity(configuration.plant_id))
    for start, energy in hours:
        if energy is None:
            continue
        capacity = in_force(installed, local_day(start, configuration.timezone))
        if implausible_energy(configuration, capacity, energy):
            raise EpiasError("epias_energy_implausible", retryable=False, call=call, received=True)
