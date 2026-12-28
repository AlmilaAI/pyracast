from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from pyracast.forecast_method.availability import PUBLICATION_LAG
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


def _refresh_cycles(member: Member, slot: datetime, target: date) -> tuple[datetime, ...]:
    """Newer hosted cycles allowed on a renewal slot: 18 UTC before dawn, 00 UTC by day."""
    day = morning_reference(slot).date()
    runs: list[datetime] = []
    if target == day + DAY and member in (Member.IFS025, Member.AIFS025, Member.GFS):
        evening = cycle_at(day, 18)
        if evening <= slot:
            runs.append(evening)
    if target in (day, day + DAY) and member in (Member.IFS025, Member.AIFS025):
        runs.append(cycle_at(day, 0))
    return tuple(runs)


def target_candidates(
    member: Member, slot: datetime, target: date, *, refresh_hosted: bool = True
) -> TargetRuns:
    if is_refresh_slot(slot):
        base = target_candidates(member, morning_reference(slot), target)
        if not refresh_hosted:
            return base
        extra = tuple(run for run in _refresh_cycles(member, slot, target) if run > base.gate)
        if not extra:
            return base
        return TargetRuns(extra[0], (*extra[1:], *base.ordered))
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
