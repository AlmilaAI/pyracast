from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta

from pyracast.forecast_method.availability import PUBLICATION_LAG
from pyracast.forecast_method.contract import Member
from pyracast.update_clock import is_morning, is_shadow_slot, morning_of

DAY = timedelta(days=1)
HOUR = timedelta(hours=1)
CYCLES = {
    Member.ICON_GLOBAL: (0,),
    Member.GFS: (0,),
    Member.AIFS025: (0, 18),
    Member.IFS025: (18,),
}
SHADOW_CYCLES = {
    Member.ICON_GLOBAL: (0,),
    Member.GFS: (0,),
    Member.AIFS025: (0, 18),
    Member.IFS025: (0, 18),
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


def cycle_at(day: date, cycle: int) -> datetime:
    return datetime.combine(day, time(cycle), UTC)


def gate_run(member: Member, slot: datetime) -> datetime:
    available = slot.astimezone(UTC) - PUBLICATION_LAG[member]
    cycles = SHADOW_CYCLES[member] if is_shadow_slot(slot) else CYCLES[member]
    return max(
        cycle_at(day, cycle)
        for day in (available.date() - DAY, available.date())
        for cycle in cycles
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


def target_candidates(member: Member, slot: datetime, target: date) -> TargetRuns:
    if is_shadow_slot(slot):
        morning = morning_of(slot)
        morning_gate = gate_run(member, morning)
        shadow_gate = gate_run(member, slot)
        newer = (
            run
            for offset in range((shadow_gate.date() - morning_gate.date()).days, -1, -1)
            for cycle in sorted(SHADOW_CYCLES[member], reverse=True)
            if morning_gate
            < (run := cycle_at(morning_gate.date() + offset * DAY, cycle))
            <= shadow_gate
        )
        ordered = tuple(
            dict.fromkeys((*newer, *target_candidates(member, morning, target).ordered))
        )
        return TargetRuns(ordered[0], ordered[1:])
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
    cycle, lead = run_relation(gate_run(member, slot), tomorrow)
    return tuple(dict.fromkeys((cycle_at(day - lead * DAY, cycle), cycle_at(day - 2 * DAY, 0))))
