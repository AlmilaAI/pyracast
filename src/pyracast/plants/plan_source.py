from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Protocol

from pyracast.plants.models import MeasurementBasis, Plant


@dataclass(frozen=True, slots=True)
class OfficialPlanHour:
    interval_start: datetime
    interval_end: datetime
    planned_mwh: Decimal
    retrieved_at: datetime
    measurement_basis: MeasurementBasis | None
    snapshot_id: int
    mapping_id: int
    same_plant_code: bool


class OfficialPlanHours(Protocol):
    def __call__(
        self, plant: Plant, start: datetime, end: datetime, *, known_by: datetime
    ) -> Sequence[OfficialPlanHour]: ...


@dataclass(frozen=True, slots=True)
class OfficialPlanRead:
    configured: Callable[[Plant], bool]
    hours: OfficialPlanHours
