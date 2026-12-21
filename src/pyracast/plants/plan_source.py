from abc import abstractmethod
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from enum import StrEnum
from typing import Protocol

from pyracast.epias import TIMEZONE
from pyracast.plants.models import MeasurementBasis, Plant

MARKET_ZONE = TIMEZONE


class MarketGate(StrEnum):
    SALE = "sale"
    PLAN = "plan"


GATE_LEAD = timedelta(minutes=5)
SALE_GATE_DEADLINE = time(12, 30)
PLAN_GATE_DEADLINE = time(15, 30)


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

    start = instant(time.min if gate == MarketGate.SALE else SALE_GATE_DEADLINE)
    deadline = instant(SALE_GATE_DEADLINE if gate == MarketGate.SALE else PLAN_GATE_DEADLINE)
    return GateWindow(gate, target_date, start, deadline, deadline - GATE_LEAD)


def gate_cutoff(gate: MarketGate, target_date: date) -> datetime:
    return gate_window(gate, target_date).cutoff_at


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


@dataclass(frozen=True, slots=True)
class OfficialPlanRead:
    configured: OfficialPlanConfigured
    hours: OfficialPlanHours
