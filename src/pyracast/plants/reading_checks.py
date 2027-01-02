from collections import Counter
from collections.abc import Iterator, Mapping, Sequence, Set
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from decimal import Decimal
from enum import StrEnum
from math import gcd
from statistics import median
from typing import Protocol

from pyracast.plants.capacity import Row
from pyracast.plants.forecasting import MeterPoint, power_ceiling_mw, power_limit
from pyracast.plants.intervals import Interval, runs
from pyracast.plants.models import MountKind
from pyracast.plants.production_changes import PLAUSIBLE_CAPACITY_FACTOR
from pyracast.plants.standing import within_standing_power
from pyracast.solar import TimeWindows, daylight_window

HOUR = timedelta(hours=1)
LONGEST_CHANCE_REPEAT = 2 * HOUR
MOST_SOLAR_CAPACITY_FACTOR = 1.10
# Broken clouds lift one quarter-hour far above its two neighbours on ordinary days, so a spike
# needs two calm readings on each side. Shares of the power ceiling.
SPIKE_RISE = 0.40
CALM_RANGE = 0.05
CALM_READINGS = 2
# Share by which a clear noon moves the output in two hours; a coarser step hides it.
NOON_CHANGE_OF_FIXED_PANELS = 0.04
NOON_CHANGE_OF_A_TRACKER = 0.01
STEPS_PER_MW = 10_000
FEWEST_VALUES_THAT_SHOW_A_STEP = 3
# Days on each side whose highest readings tell what the plant usually reaches at that season.
DAYS_OF_A_SEASON = 15


class Fault(StrEnum):
    ABOVE_CAPACITY = "above_capacity"
    SPIKE = "spike"
    FROZEN = "frozen"


class MeterReading(Protocol):
    @property
    def starts_at(self) -> datetime: ...
    @property
    def ends_at(self) -> datetime: ...
    @property
    def day(self) -> date: ...
    @property
    def energy_mwh(self) -> Decimal: ...
    @property
    def quality(self) -> str: ...


@dataclass(frozen=True, slots=True)
class DayConditions:
    capacity: Row
    ceiling_mw: float
    power_limit_mw: float | None
    daylight: TimeWindows

    @property
    def solar_only(self) -> bool:
        return not (self.capacity.storage.present or self.capacity.other_generation.present)

    @property
    def maximum_mw(self) -> float:
        # A battery or another source adds to what the panels deliver.
        factor = MOST_SOLAR_CAPACITY_FACTOR if self.solar_only else PLAUSIBLE_CAPACITY_FACTOR
        return factor * self.ceiling_mw

    def is_dark(self, row: Interval) -> bool:
        return not any(row.starts_at < end and row.ends_at > begin for begin, end in self.daylight)


def day_conditions(
    meter: MeterPoint,
    capacities: Mapping[date, Row],
    zone: str,
    latitude: float,
    longitude: float,
) -> dict[date, DayConditions]:
    return {
        day: DayConditions(
            capacity,
            power_ceiling_mw(meter, capacity),
            power_limit(meter, capacity),
            daylight_window(day, zone, latitude, longitude).windows,
        )
        for day, capacity in capacities.items()
    }


@dataclass(slots=True)
class Judgement:
    faults: dict[datetime, Fault] = field(default_factory=dict)
    standing_still: int = 0
    plateau: bool = False


def mean_power_mw(row: MeterReading) -> float:
    return float(row.energy_mwh) * (HOUR / _length(row))


def _length(row: MeterReading) -> timedelta:
    return row.ends_at - row.starts_at


def judge_readings[R: MeterReading](
    days: Mapping[date, Sequence[R]],
    conditions: Mapping[date, DayConditions],
    held: Set[datetime],
) -> Judgement:
    """Find valid readings that a plant cannot have produced; readings are ordered by time."""
    judgement = Judgement()
    valid = _valid(days)
    for row in valid:
        if _above_capacity(row, conditions[row.day]):
            judgement.faults[row.starts_at] = Fault.ABOVE_CAPACITY
    for row in _spikes(valid, conditions):
        judgement.faults.setdefault(row.starts_at, Fault.SPIKE)
    possible = {
        day: [
            row
            for row in rows
            if row.quality == "valid"
            and row.energy_mwh > 0
            and row.starts_at not in judgement.faults
        ]
        for day, rows in days.items()
    }
    peaks = _daylight_peaks(possible, conditions)
    for day, rows in possible.items():
        usual_peak = _usual_peak(peaks, conditions, day)
        for window in conditions[day].daylight:
            _judge_repeats(rows, conditions[day], window, usual_peak, held, judgement)
    return judgement


def _daylight_peaks(
    days: Mapping[date, Sequence[MeterReading]], conditions: Mapping[date, DayConditions]
) -> dict[date, float]:
    return {
        day: max(lit)
        for day, rows in days.items()
        if (lit := [mean_power_mw(row) for row in rows if not conditions[day].is_dark(row)])
    }


def _usual_peak(
    peaks: Mapping[date, float], conditions: Mapping[date, DayConditions], day: date
) -> float:
    """What the plant usually reaches around a day with the capacity it had on that day."""
    season = (day + timedelta(days=n) for n in range(-DAYS_OF_A_SEASON, DAYS_OF_A_SEASON + 1))
    capacity = conditions[day].capacity
    near = [
        peaks[other]
        for other in season
        if other in peaks and conditions[other].capacity == capacity
    ]
    return median(near or [0.0])


def produced_nothing(rows: Sequence[MeterReading], conditions: DayConditions) -> bool:
    """Whether zero readings cover all the daylight of a day."""
    lit = [row for row in rows if not conditions.is_dark(row)]
    daylight = sum((end - begin for begin, end in conditions.daylight), timedelta())
    covered = sum(
        (
            max(min(row.ends_at, end) - max(row.starts_at, begin), timedelta())
            for row in lit
            for begin, end in conditions.daylight
        ),
        timedelta(),
    )
    return (
        bool(lit)
        and all(row.quality == "valid" and row.energy_mwh == 0 for row in lit)
        and covered >= daylight
    )


def _valid[R: MeterReading](days: Mapping[date, Sequence[R]]) -> list[R]:
    return [row for rows in days.values() for row in rows if row.quality == "valid"]


def _above_capacity(row: MeterReading, conditions: DayConditions) -> bool:
    if conditions.solar_only and conditions.is_dark(row):
        return False
    return mean_power_mw(row) > conditions.maximum_mw


def _spikes[R: MeterReading](
    rows: Sequence[R], conditions: Mapping[date, DayConditions]
) -> Iterator[R]:
    for index in range(CALM_READINGS, len(rows) - CALM_READINGS):
        row = rows[index]
        day = conditions[row.day]
        if not day.solar_only or day.is_dark(row):
            continue
        around = rows[index - CALM_READINGS : index + CALM_READINGS + 1]
        if around[-1].ends_at - around[0].starts_at != len(around) * _length(row) or any(
            _length(near) != _length(row) for near in around
        ):
            continue
        neighbours = [mean_power_mw(near) for near in around if near is not row]
        if (
            max(neighbours) - min(neighbours) <= CALM_RANGE * day.ceiling_mw
            and mean_power_mw(row) - max(neighbours) > SPIKE_RISE * day.ceiling_mw
        ):
            yield row


def _holds(before: MeterReading, row: MeterReading) -> bool:
    return (
        row.energy_mwh == before.energy_mwh
        and row.starts_at == before.ends_at
        and _length(row) == _length(before)
    )


def held_by_logger(
    days: Mapping[date, Sequence[MeterReading]],
    conditions: Mapping[date, DayConditions],
) -> set[datetime]:
    """Starts of readings that one value holds through a night and the daylight on both sides.

    A night alone proves nothing: some meters repeat their last value until morning. The night
    must still hold what the meter wrote, before it is read as zero.
    """
    held: set[datetime] = set()
    for run in runs(_valid(days), _holds):
        lit = Counter(
            row.day
            for row in run
            if any(
                begin <= row.starts_at and row.ends_at <= end
                for begin, end in conditions[row.day].daylight
            )
        )
        if sum(count * _length(run[0]) > LONGEST_CHANCE_REPEAT for count in lit.values()) > 1:
            held.update(row.starts_at for row in run)
    return held


def _step_mw(rows: Sequence[MeterReading]) -> float:
    """The step in which a day's values are written, zero when they are too few to show it."""
    values = {round(mean_power_mw(row) * STEPS_PER_MW) for row in rows}
    return gcd(*values) / STEPS_PER_MW if len(values) >= FEWEST_VALUES_THAT_SHOW_A_STEP else 0.0


def _noon_change(capacity: Row) -> float:
    fixed = bool(capacity.arrays) and all(
        array.mount == MountKind.FIXED for array in capacity.arrays
    )
    return NOON_CHANGE_OF_FIXED_PANELS if fixed else NOON_CHANGE_OF_A_TRACKER


def _judge_repeats(
    rows: Sequence[MeterReading],
    conditions: DayConditions,
    window: tuple[datetime, datetime],
    usual_peak: float,
    held: Set[datetime],
    judgement: Judgement,
) -> None:
    begin, end = window
    capacity = conditions.capacity
    daylight = [row for row in rows if row.starts_at < end and row.ends_at > begin]
    limited = bool(conditions.power_limit_mw)
    peak = max(map(mean_power_mw, daylight), default=0.0)
    step = _step_mw(daylight)
    if limited:
        peak = max(peak, usual_peak)
    for group in runs(daylight, _holds):
        inside = sum(r.starts_at >= begin and r.ends_at <= end for r in group)
        duration = inside * _length(group[0])
        if duration <= LONGEST_CHANCE_REPEAT:
            continue
        power = mean_power_mw(group[0])
        by_logger = group[0].starts_at in held
        at_limit = limited and power >= 0.90 * conditions.ceiling_mw
        frozen = not at_limit and (
            by_logger
            or power < 0.98 * peak
            or power < 0.45 * capacity.dc_capacity_mw
            or (limited and step < _noon_change(capacity) * power)
        )
        standing = within_standing_power(power, capacity) and not by_logger
        if frozen and standing:
            judgement.standing_still += len(group)
        elif frozen:
            judgement.faults.update((row.starts_at, Fault.FROZEN) for row in group)
        elif duration > 4 * HOUR:
            judgement.plateau = True
