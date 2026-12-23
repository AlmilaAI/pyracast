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


def unread_negative_hours(
    configuration: PlantConfiguration, hours: Iterable[tuple[datetime, Decimal | None]]
) -> frozenset[datetime]:
    """The negative hours beyond an idle plant's own use, which count as missing."""
    negative = [(start, energy) for start, energy in hours if energy is not None and energy < 0]
    if not negative:
        return frozenset()
    installed = capacity_rows(current_capacity(configuration.plant_id))

    def idle(start: datetime, energy: Decimal) -> bool:
        capacity = in_force(installed, local_day(start, configuration.timezone))
        return capacity is not None and -energy <= IDLE_DRAW_SHARE * _ceiling_mw(
            configuration, capacity
        )

    return frozenset(start for start, energy in negative if not idle(start, energy))


def without_negative_hours(
    configuration: PlantConfiguration, readings: tuple[EpiasReading, ...]
) -> tuple[EpiasReading, ...]:
    """Read a small negative hour as zero and a larger one as missing."""
    unread = unread_negative_hours(
        configuration, ((reading.period_start, reading.total) for reading in readings)
    )
    return tuple(
        replace(reading, total=None if reading.period_start in unread else Decimal(0))
        if reading.total is not None and reading.total < 0
        else reading
        for reading in readings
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
        if capacity is not None and energy > IMPLAUSIBLE_CEILING_FACTOR * _ceiling_mw(
            configuration, capacity
        ):
            raise EpiasError("epias_energy_implausible", retryable=False, call=call, received=True)
