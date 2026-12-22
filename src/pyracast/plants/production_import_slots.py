from collections import Counter, defaultdict
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from itertools import groupby, pairwise
from zoneinfo import ZoneInfo

from pyracast.plants.intervals import SUPPORTED_INTERVAL_MINUTES, aligned
from pyracast.plants.production_import_reader import (
    FileRefused,
    RowRefusedError,
    Table,
    timestamp,
)

MINUTE = timedelta(minutes=1)
QUARTER = 15 * MINUTE
# Fewer steps in a day can be what is left of a finer day with gaps.
SURE_STEPS = 3


@dataclass(frozen=True, slots=True)
class Slot:
    """The interval one row covers, and the time the row names it by."""

    stamp: datetime
    starts_at: datetime
    minutes: int

    @property
    def ends_at(self) -> datetime:
        return self.starts_at + self.minutes * MINUTE

    def on_grid(self, zone: ZoneInfo) -> bool:
        return aligned(self.starts_at, self.ends_at, zone, SUPPORTED_INTERVAL_MINUTES)


def read_slots(
    table: Table, zone: ZoneInfo, first: int, last: int | None, edge: str
) -> list[Slot | str]:
    """The interval of each row, or the reason its time cannot be read."""
    if table.holds_formulas(first) or (last is not None and table.holds_formulas(last)):
        raise FileRefused("formula_column")
    if not any(reads_as_time(record.text(first), zone) for record in table.rows):
        raise FileRefused("no_times")
    if last is None:
        return _inferred_slots(table, zone, first, edge)
    return _written_slots(table, zone, first, last)


def refuse_unsupported_steps(slots: Sequence[Slot], zone: ZoneInfo) -> None:
    """Refuse days of 5, 10 or 20 minutes, which their quarter-hours alone would hide."""
    days: dict[date, set[datetime]] = defaultdict(set)
    for slot in slots:
        days[slot.starts_at.astimezone(zone).date()].add(slot.stamp)
    if refused := [day for day, stamps in days.items() if _keeps_unsupported_step(stamps)]:
        raise FileRefused("unsupported_interval", refused)


def _keeps_unsupported_step(stamps: set[datetime]) -> bool:
    found = Counter(b - a for a, b in pairwise(sorted(stamps)))
    if not found:
        return False
    usual = max(found, key=lambda step: (found[step], not step % QUARTER))
    return bool(usual % QUARTER) and found[usual] >= SURE_STEPS


def reads_as_time(text: str, zone: ZoneInfo) -> bool:
    """Whether a cell names a time, even one that no single moment of the plant has."""
    try:
        timestamp(text, zone)
    except RowRefusedError as exc:
        return str(exc) in {"timezone_mismatch", "ambiguous_local_time"}
    return True


def _written_slots(table: Table, zone: ZoneInfo, first: int, last: int) -> list[Slot | str]:
    slots: list[Slot | str] = []
    for record in table.rows:
        try:
            start = timestamp(record.text(first), zone)
            minutes, rest = divmod(timestamp(record.text(last), zone) - start, MINUTE)
        except RowRefusedError as exc:
            slots.append(str(exc))
            continue
        if rest or minutes not in SUPPORTED_INTERVAL_MINUTES:
            raise FileRefused("unsupported_interval")
        slots.append(Slot(start, start, minutes))
    read = [slot for slot in slots if isinstance(slot, Slot)]
    if not read:
        raise FileRefused("unsupported_interval")
    _refuse_overlaps(sorted({(s.starts_at, s.minutes) for s in read if s.on_grid(zone)}), zone)
    return slots


def _refuse_overlaps(read: list[tuple[datetime, int]], zone: ZoneInfo) -> None:
    mixed = [
        later.astimezone(zone).date()
        for (start, minutes), (later, other) in pairwise(read)
        if minutes != other and later < start + minutes * MINUTE
    ]
    if mixed:
        raise FileRefused("unsupported_interval", mixed)


def _inferred_slots(table: Table, zone: ZoneInfo, first: int, edge: str) -> list[Slot | str]:
    stamps: list[datetime | str] = []
    for record in table.rows:
        try:
            stamps.append(timestamp(record.text(first), zone))
        except RowRefusedError as exc:
            stamps.append(str(exc))

    def day(stamp: datetime) -> date:
        # An interval that ends at midnight belongs to the day before.
        return (stamp - MINUTE if edge == "end" else stamp).astimezone(zone).date()

    days: dict[date, list[datetime]] = defaultdict(list)
    for stamp in sorted({s for s in stamps if isinstance(s, datetime)}):
        days[day(stamp)].append(stamp)
    steps = _steps_by_day(days)

    def slot(stamp: datetime) -> Slot:
        minutes = steps[day(stamp)]
        return Slot(stamp, stamp - minutes * MINUTE if edge == "end" else stamp, minutes)

    return [s if isinstance(s, str) else slot(s) for s in stamps]


def _steps_by_day(days: dict[date, list[datetime]]) -> dict[date, int]:
    """Read each day at its own step; a day of few rows follows the days before it."""
    deltas = {day: _deltas(stamps) for day, stamps in days.items()}
    sure = {
        day: step
        for day, found in deltas.items()
        if (step := _usual_step(found)) and found.count(step) >= SURE_STEPS
    }
    nearby = next(iter(sure.values()), None) or _usual_step(
        _deltas([stamp for stamps in days.values() for stamp in stamps])
    )
    if nearby is None:
        raise FileRefused("unsupported_interval")
    steps = {}
    mixed = []
    for day, found in deltas.items():
        nearby = sure.get(day, nearby)
        steps[day] = step = _step_beside(found, nearby)
        if _mixes_steps(found, step, coarser={s for s in sure.values() if s > step}):
            mixed.append(day)
    if mixed:
        raise FileRefused("unsupported_interval", mixed)
    return steps


def _step_beside(deltas: list[int], nearby: int) -> int:
    """The step of the days around, unless this day repeats a finer one and never uses theirs."""
    usual = _usual_step(deltas)
    if usual and usual < nearby and deltas.count(usual) > 1 and nearby not in deltas:
        return usual
    return nearby


def _mixes_steps(deltas: list[int], step: int, coarser: set[int]) -> bool:
    """Whether a day repeats a delta off its step, or runs for a while at another day's step."""
    if any(delta % step and count > 1 for delta, count in Counter(deltas).items()):
        return True
    return any(delta in coarser and len(list(run)) >= SURE_STEPS for delta, run in groupby(deltas))


def _deltas(stamps: Sequence[datetime]) -> list[int]:
    on_grid = [s for s in stamps if not (s.second or s.microsecond) and s.minute % 15 == 0]
    return [(b - a) // MINUTE for a, b in pairwise(on_grid)]


def _usual_step(deltas: list[int]) -> int | None:
    """The most frequent step; the longer of two equals, which exposes the finer rows as mixed."""
    found = Counter(d for d in deltas if d in SUPPORTED_INTERVAL_MINUTES)
    return max(found, key=lambda step: (found[step], step), default=None)
