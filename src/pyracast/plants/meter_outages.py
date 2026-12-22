from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta

from pyracast.incidents.evidence import IncidentEvidence
from pyracast.plants.capacity import capacity_rows, latest_capacity
from pyracast.plants.forecasting import physical_power_ceiling_mw

IDLE_SHARE_OF_AC_CAPACITY = 0.02
_HOUR = timedelta(hours=1)


@dataclass(frozen=True, slots=True)
class MeterOutages:
    """The outages of a meter reading: a planned stop holds only while the plant stood still."""

    incidents: tuple[IncidentEvidence, ...]
    idle_mw: float

    def cover(self, start: datetime, end: datetime, energy_mwh: float) -> bool:
        idle = energy_mwh <= self.idle_mw * ((end - start) / _HOUR)
        return any(row.overlaps(start, end) and (idle or not row.planned) for row in self.incidents)


NO_OUTAGES = MeterOutages((), 0.0)


def meter_outages(
    plant_id: int, incidents: Sequence[IncidentEvidence], known_at: datetime
) -> MeterOutages:
    planned = any(row.planned for row in incidents)
    return MeterOutages(tuple(incidents), _idle_mw(plant_id, known_at) if planned else 0.0)


def _idle_mw(plant_id: int, known_at: datetime) -> float:
    capacity = latest_capacity(plant_id, as_of=known_at)
    rows = capacity_rows(capacity) if capacity is not None else ()
    return IDLE_SHARE_OF_AC_CAPACITY * physical_power_ceiling_mw(rows[-1]) if rows else 0.0
