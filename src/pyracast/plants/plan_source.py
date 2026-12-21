from abc import abstractmethod
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from typing import Protocol

from pyracast.epias import TIMEZONE as MARKET_ZONE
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
    matches_meter: bool

    def matches_plant(self, basis: str | None, zone: str) -> bool:
        return (
            basis is not None
            and zone == MARKET_ZONE.key
            and self.measurement_basis == basis
            and self.matches_meter
        )


class OfficialPlanConfigured(Protocol):
    @abstractmethod
    def __call__(self, plant: Plant, *, known_by: datetime) -> bool:
        """Check for a link as it stood at the knowledge cutoff."""


class OfficialPlanHours(Protocol):
    @abstractmethod
    def __call__(
        self, plant: Plant, start: datetime, end: datetime, *, known_by: datetime
    ) -> Sequence[OfficialPlanHour]:
        """Return whole hours in [start, end) using only evidence available by known_by."""


class OfficialPlanSpans(Protocol):
    @abstractmethod
    def __call__(self, plant: Plant, *, known_by: datetime) -> Sequence[tuple[date, date | None]]:
        """Return active mapping date spans (starts_on, ends_before) as known by known_by."""


@dataclass(frozen=True, slots=True)
class OfficialPlanRead:
    configured: OfficialPlanConfigured
    hours: OfficialPlanHours
    spans: OfficialPlanSpans
