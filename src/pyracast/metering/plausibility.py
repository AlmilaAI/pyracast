from collections.abc import Iterable
from datetime import datetime
from decimal import Decimal

from pyracast.epias import EpiasCall, EpiasError
from pyracast.plants.capacity import capacity_rows, current_capacity, in_force, local_day
from pyracast.plants.forecasting import physical_power_ceiling_mw, power_ceiling_mw
from pyracast.plants.models import PlantConfiguration

# A true reading is never ten times the plant's power ceiling, whatever its basis; a larger hour
# means the market changed its unit.
IMPLAUSIBLE_CEILING_FACTOR = 10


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
        # The float ceiling goes through its shortest text, so 0.41 MW bounds at exactly 4.1 MWh.
        if capacity is not None:
            ceiling = power_ceiling_mw(configuration, capacity)
            if ceiling == 0:
                ceiling = physical_power_ceiling_mw(capacity)
            if energy > IMPLAUSIBLE_CEILING_FACTOR * Decimal(str(ceiling)):
                raise EpiasError(
                    "epias_energy_implausible", retryable=False, call=call, received=True
                )
