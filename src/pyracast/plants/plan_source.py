from abc import abstractmethod
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from typing import Literal, Protocol

from pyracast.epias import TIMEZONE as MARKET_ZONE
from pyracast.plants.models import MeasurementBasis, Plant

# The latest moment a day-ahead forecast counts for the plant's plan: half an hour before the gate.
DAY_AHEAD_DECISION_TIME = time(12)
DAY_AHEAD_DECISION_RULE = f"{DAY_AHEAD_DECISION_TIME:%H:%M} {MARKET_ZONE.key} on the day before"


def day_ahead_decision_cutoff(target_date: date) -> datetime:
    return datetime.combine(
        target_date - timedelta(days=1), DAY_AHEAD_DECISION_TIME, MARKET_ZONE
    ).astimezone(UTC)


type MarketGate = Literal["sale", "plan"]
MARKET_GATES: tuple[MarketGate, ...] = ("sale", "plan")
MARKET_GATE_LEAD = timedelta(minutes=5)


@dataclass(frozen=True, slots=True)
class GateSchedule:
    gate: MarketGate
    deadline_local: time


SALE_GATE = GateSchedule("sale", time(12, 30))
PLAN_GATE = GateSchedule("plan", time(15, 30))
_GATE_SCHEDULES: Mapping[MarketGate, GateSchedule] = {
    "sale": SALE_GATE,
    "plan": PLAN_GATE,
}


def gate_deadline(target_date: date, gate: MarketGate) -> datetime:
    return datetime.combine(
        target_date - timedelta(days=1), _GATE_SCHEDULES[gate].deadline_local, MARKET_ZONE
    ).astimezone(UTC)


def gate_availability_limit(target_date: date, gate: MarketGate) -> datetime:
    return gate_deadline(target_date, gate) - MARKET_GATE_LEAD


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
