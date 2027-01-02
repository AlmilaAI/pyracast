from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from pyracast.forecast_method.availability import (
    PRESENT_LAGS,
    PUBLICATION_LAG,
    PUBLICATION_LAGS,
    published_at,
)
from pyracast.forecast_method.contract import Member
from pyracast.update_clock import QUIET_BEFORE, is_morning, is_refresh_slot, morning_reference

DAY = timedelta(days=1)
HOUR = timedelta(hours=1)
CYCLES = {
    Member.ICON_GLOBAL: (0,),
    Member.GFS: (0,),
    Member.AIFS025: (0, 18),
    Member.IFS025: (18,),
}
PREVIOUS_CYCLE = {Member.ICON_GLOBAL: 18}
# From this morning on the run of the evening before stands in for tomorrow too, and for GFS;
# an earlier morning is replayed by the rule that it was issued under.
EVENING_STANDS_IN_FROM = date(2026, 12, 28)
EVENING_CYCLE = {**PREVIOUS_CYCLE, Member.GFS: 18}


@dataclass(frozen=True)
class TargetRuns:
    gate: datetime
    fallbacks: tuple[datetime, ...] = ()

    @property
    def ordered(self) -> tuple[datetime, ...]:
        return self.gate, *self.fallbacks


@dataclass(frozen=True)
class Closing:
    """The market decision that a past day is calculated for: of its weather, only what the
    sources had published before `until`."""

    until: datetime
    # When a hosted run was published, where that was recorded; the others follow their lag.
    published: Mapping[tuple[Member, datetime], datetime] = field(default_factory=dict)
    lags: int = PRESENT_LAGS

    def admits(self, member: Member, run: datetime) -> bool:
        at = self.published.get((member, run)) or published_at(member, run, self.lags)
        return at < self.until

    @property
    def earliest_late_run(self) -> datetime:
        """Every run that began before it was out in time."""
        late = (run for (_, run), at in self.published.items() if at >= self.until)
        usual = self.until - max(PUBLICATION_LAGS[self.lags].values())
        return min((usual, *late)).astimezone(UTC)

    def admits_fixed_lead(self, member: Member, day: date, days: int = 1) -> bool:
        """That series takes each hour of the UTC day from a run so many days before it."""
        runs = (cycle_at(day - days * DAY, cycle) for cycle in (0, 6, 12, 18))
        return all(self.admits(member, run) for run in runs)

    def record(self) -> dict[str, object]:
        runs: dict[str, dict[str, str]] = {}
        for (member, run), at in sorted(self.published.items()):
            runs.setdefault(member.value, {})[run.isoformat()] = at.isoformat()
        return {
            "weather_until": self.until.isoformat(),
            "weather_published": {"lags": self.lags, "runs": runs},
        }

    @classmethod
    def recorded(cls, inputs: Mapping[str, Any]) -> Closing | None:
        """As a forecast recorded it, so that later knowledge of a run changes nothing."""
        if "weather_until" not in inputs:
            return None
        known = inputs["weather_published"]
        return cls(
            datetime.fromisoformat(inputs["weather_until"]),
            {
                (Member(member), datetime.fromisoformat(run)): datetime.fromisoformat(at)
                for member, runs in known["runs"].items()
                for run, at in runs.items()
            },
            known["lags"],
        )


def slot_day(slot: datetime, zone: str) -> date:
    return slot.astimezone(ZoneInfo(zone)).date()


def morning_day_over(slot_at: datetime, zone: str, now: datetime) -> bool:
    if is_refresh_slot(slot_at):
        return now >= morning_reference(slot_at) + DAY - QUIET_BEFORE
    return slot_day(slot_at, zone) < slot_day(now, zone)


def horizons(slot: datetime, zone: str) -> tuple[date, date]:
    today = slot_day(morning_reference(slot), zone)
    return today + DAY, today + 2 * DAY


def cycle_at(day: date, cycle: int) -> datetime:
    return datetime.combine(day, time(cycle), UTC)


def gate_run(member: Member, slot: datetime) -> datetime:
    available = slot.astimezone(UTC) - PUBLICATION_LAG[member]
    return max(
        cycle_at(day, cycle)
        for day in (available.date() - DAY, available.date())
        for cycle in CYCLES[member]
        if cycle_at(day, cycle) <= available
    )


def run_relation(run: datetime, target: date) -> tuple[int, int]:
    utc_run = run.astimezone(UTC)
    return utc_run.hour, (target - utc_run.date()).days


def _evening_stands_in(slot: datetime) -> bool:
    return is_morning(slot) and slot.astimezone(UTC).date() >= EVENING_STANDS_IN_FROM


def previous_run(member: Member, slot: datetime) -> datetime | None:
    cycle = (EVENING_CYCLE if _evening_stands_in(slot) else PREVIOUS_CYCLE).get(member)
    return None if cycle is None else cycle_at(gate_run(member, slot).date() - DAY, cycle)


def _refresh_cycles(
    member: Member, day: date, until: datetime, target: date
) -> tuple[datetime, ...]:
    """Newer hosted cycles than those of the day's morning: 18 UTC before dawn, 00 UTC by day."""
    runs: list[datetime] = []
    if target == day + DAY and member in (Member.IFS025, Member.AIFS025, Member.GFS):
        evening = cycle_at(day, 18)
        if evening <= until:
            runs.append(evening)
    if target in (day, day + DAY) and member in (Member.IFS025, Member.AIFS025):
        runs.append(cycle_at(day, 0))
    return tuple(runs)


def _with_newer_cycles(
    member: Member, morning: datetime, until: datetime, target: date
) -> TargetRuns:
    base = target_candidates(member, morning, target)
    cycles = _refresh_cycles(member, morning.astimezone(UTC).date(), until, target)
    extra = tuple(run for run in cycles if run > base.gate)
    if not extra:
        return base
    return TargetRuns(extra[0], (*extra[1:], *base.ordered))


def runs_for_target(
    member: Member, slot: datetime, target: date, closing: Closing | None = None
) -> tuple[datetime, ...]:
    """The runs that may forecast the day, the preferred one first. With a closing, they are those
    of a live round until then, without one that was published at it or later."""
    if closing is None:
        return target_candidates(member, slot, target).ordered
    ordered = _with_newer_cycles(member, morning_reference(slot), closing.until, target).ordered
    return tuple(run for run in ordered if closing.admits(member, run))


def target_candidates(member: Member, slot: datetime, target: date) -> TargetRuns:
    if is_refresh_slot(slot):
        return _with_newer_cycles(member, morning_reference(slot), slot, target)
    gate = gate_run(member, slot)
    floor = cycle_at(target - 2 * DAY, 0)
    if gate <= floor:
        if (
            gate == floor
            and is_morning(slot)
            and (previous := previous_run(member, slot)) is not None
        ):
            return TargetRuns(gate, (previous,))
        return TargetRuns(gate)
    earlier = (
        run
        for offset in range((gate.date() - floor.date()).days, -1, -1)
        for cycle in reversed(CYCLES[member])
        if floor < (run := cycle_at(floor.date() + offset * DAY, cycle)) < gate
    )
    evening = previous_run(member, slot) if _evening_stands_in(slot) else None
    return TargetRuns(gate, (*((evening,) if evening else ()), *earlier, floor))


def history_candidates(
    member: Member, slot: datetime, day: date, tomorrow: date
) -> tuple[datetime, ...]:
    cycle, lead = run_relation(gate_run(member, morning_reference(slot)), tomorrow)
    return tuple(dict.fromkeys((cycle_at(day - lead * DAY, cycle), cycle_at(day - 2 * DAY, 0))))
