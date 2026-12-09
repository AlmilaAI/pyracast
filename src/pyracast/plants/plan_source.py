from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from typing import Protocol

from pyracast.epias import TIMEZONE as MARKET_ZONE
from pyracast.plants.models import MeasurementBasis, Plant

# The latest moment a day-ahead forecast counts for the plant's plan: half an hour before the gate.
DAY_AHEAD_DECISION_TIME = time(12)
DAY_AHEAD_DECISION_RULE = f"{DAY_AHEAD_DECISION_TIME:%H:%M} {MARKET_ZONE.key} on the day before"


def day_ahead_decision_cutoff(target_date: date) -> datetime:
    return datetime.combine(
        target_date - timedelta(days=1), DAY_AHEAD_DECISION_TIME, MARKET_ZONE
    ).astimezone(UTC)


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

    def matches_plant(self, basis: str | None, zone: str) -> bool:
        return (
            basis is not None
            and zone == MARKET_ZONE.key
            and self.measurement_basis == basis
            and self.same_plant_code
        )


class OfficialPlanHours(Protocol):
    def __call__(
        self, plant: Plant, start: datetime, end: datetime, *, known_by: datetime
    ) -> Sequence[OfficialPlanHour]: ...


@dataclass(frozen=True, slots=True)
class OfficialPlanRead:
    configured: Callable[[Plant], bool]
    hours: OfficialPlanHours
