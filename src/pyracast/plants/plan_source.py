from abc import abstractmethod
from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from enum import StrEnum
from typing import Protocol

from pyracast.epias import TIMEZONE
from pyracast.plants.capacity import in_force
from pyracast.plants.models import (
    GridLevel,
    LicenceKind,
    MeasurementBasis,
    Plant,
    PlantConfiguration,
    PlantRegimeRow,
    SellerKind,
)
from pyracast.plants.regime import RegimeRow

MARKET_ZONE = TIMEZONE


class MarketGate(StrEnum):
    SALE = "sale"
    PLAN = "plan"
    DAY = "day"


GATE_LEAD = timedelta(minutes=5)
SALE_GATE_DEADLINE = time(12, 30)
# Turkish day-ahead KGÜP submission deadline: forecasts must be before 15:30 Europe/Istanbul on D-1.
PLAN_GATE_DEADLINE = time(15, 30)
DAY_GATE_DEADLINE = time(20)
_GATE_CLOCKS = {
    MarketGate.SALE: (time.min, SALE_GATE_DEADLINE),
    MarketGate.PLAN: (SALE_GATE_DEADLINE, PLAN_GATE_DEADLINE),
    MarketGate.DAY: (PLAN_GATE_DEADLINE, DAY_GATE_DEADLINE),
}


@dataclass(frozen=True, slots=True)
class GateWindow:
    gate: MarketGate
    target_date: date
    window_start: datetime
    deadline: datetime
    cutoff_at: datetime


def gate_window(gate: MarketGate, target_date: date) -> GateWindow:
    def instant(clock: time) -> datetime:
        return datetime.combine(target_date - timedelta(days=1), clock, MARKET_ZONE).astimezone(UTC)

    opens, closes = _GATE_CLOCKS[gate]
    deadline = instant(closes)
    return GateWindow(gate, target_date, instant(opens), deadline, deadline - GATE_LEAD)


def gate_cutoff(gate: MarketGate, target_date: date) -> datetime:
    return gate_window(gate, target_date).cutoff_at


def plan_submission_deadline(target_date: date) -> datetime:
    return gate_window(MarketGate.PLAN, target_date).deadline


def has_official_plan_link(spans: Sequence[tuple[date, date | None]], target_date: date) -> bool:
    return any(
        starts_on <= target_date and (ends_before is None or target_date < ends_before)
        for starts_on, ends_before in spans
    )


def is_plan_day(
    timezone_name: str,
    regime_rows: Sequence[RegimeRow],
    spans: Sequence[tuple[date, date | None]],
    target_date: date,
) -> bool:
    if timezone_name != MARKET_ZONE.key:
        return False
    if has_official_plan_link(spans, target_date):
        return True
    active = in_force(regime_rows, target_date)
    return active is not None and active.licence_kind == LicenceKind.LICENSED


def files_plan(timezone_name: str, regime: PlantRegimeRow | RegimeRow | None) -> bool:
    """Whether somebody files a production plan with the plant's forecast, also where nothing is
    recorded yet; `is_plan_day` asks for a plan to compare with."""
    return timezone_name == MARKET_ZONE.key and (
        regime is None
        or regime.licence_kind == LicenceKind.LICENSED
        or regime.grid_level == GridLevel.TRANSMISSION
        or regime.seller == SellerKind.AGGREGATOR
    )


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


def compatible_plan_hours_by_day(
    plant: Plant,
    hours: Sequence[OfficialPlanHour],
    *,
    zone_name: str,
    configuration: PlantConfiguration | None = None,
) -> dict[date, dict[tuple[datetime, datetime], Decimal]]:
    config = configuration if configuration is not None else plant.current_configuration
    basis = config.measurement_basis if config is not None else None
    by_day: defaultdict[date, list[OfficialPlanHour]] = defaultdict(list)
    for hour in hours:
        by_day[hour.interval_start.astimezone(MARKET_ZONE).date()].append(hour)
    result: dict[date, dict[tuple[datetime, datetime], Decimal]] = {}
    for day, day_hours in by_day.items():
        if all(hour.matches_plant(basis, zone_name) for hour in day_hours):
            result[day] = {
                (hour.interval_start.astimezone(UTC), hour.interval_end.astimezone(UTC)): (
                    hour.planned_mwh
                )
                for hour in day_hours
            }
    return result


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
