from collections import Counter, defaultdict
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from itertools import pairwise
from zoneinfo import ZoneInfo

from pyracast.plants.intervals import SUPPORTED_INTERVAL_MINUTES, aligned
from pyracast.plants.production_import_reader import (
    FileRefused,
    RowRefusedError,
    Table,
    timestamp,
)

MINUTE = timedelta(minutes=1)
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
    if last is None:
        return _inferred_slots(table, zone, first, edge)
    return _written_slots(table, zone, first, last)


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
        if (step := _usual_step(found)) and found[step] >= SURE_STEPS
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
        steps[day] = step = min(_usual_step(found) or nearby, nearby)
        if any(delta % step and count > 1 for delta, count in found.items()):
            mixed.append(day)
    if mixed:
        raise FileRefused("unsupported_interval", mixed)
    return steps


def _deltas(stamps: Sequence[datetime]) -> Counter[int]:
    on_grid = [s for s in stamps if not (s.second or s.microsecond) and s.minute % 15 == 0]
    return Counter((b - a) // MINUTE for a, b in pairwise(on_grid))


def _usual_step(deltas: Counter[int]) -> int | None:
    return next((d for d, _ in deltas.most_common() if d in SUPPORTED_INTERVAL_MINUTES), None)
