from collections import Counter
from collections.abc import Iterable, Iterator, Mapping, Sequence, Set
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from decimal import Decimal
from enum import StrEnum
from itertools import groupby
from typing import Protocol

from pyracast.plants.capacity import Row
from pyracast.plants.forecasting import MeterPoint, power_ceiling_mw, power_limit
from pyracast.plants.production_changes import PLAUSIBLE_CAPACITY_FACTOR
from pyracast.plants.standing import within_standing_power
from pyracast.solar import TimeWindows, daylight_window

HOUR = timedelta(hours=1)
MINUTE = timedelta(minutes=1)
LONGEST_CHANCE_REPEAT = 2 * HOUR
MOST_SOLAR_CAPACITY_FACTOR = 1.10
# Broken clouds lift one quarter-hour far above its two neighbours on ordinary days, so a spike
# needs two calm readings on each side. Shares of the power ceiling.
SPIKE_RISE = 0.40
CALM_RANGE = 0.05
CALM_READINGS = 2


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

    def is_dark(self, row: MeterReading) -> bool:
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
    return float(row.energy_mwh) * (HOUR / (row.ends_at - row.starts_at))


def judge_readings[R: MeterReading](
    days: Mapping[date, Sequence[R]],
    conditions: Mapping[date, DayConditions],
    minutes: int,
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
    for day, rows in days.items():
        possible = [
            row
            for row in rows
            if row.quality == "valid"
            and row.energy_mwh > 0
            and row.starts_at not in judgement.faults
        ]
        for window in conditions[day].daylight:
            _judge_repeats(possible, minutes, conditions[day], window, held, judgement)
    return judgement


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
    # A battery or another source adds to what the panels deliver.
    factor = MOST_SOLAR_CAPACITY_FACTOR if conditions.solar_only else PLAUSIBLE_CAPACITY_FACTOR
    return mean_power_mw(row) > factor * conditions.ceiling_mw


def _spikes[R: MeterReading](
    rows: Sequence[R], conditions: Mapping[date, DayConditions]
) -> Iterator[R]:
    for index in range(CALM_READINGS, len(rows) - CALM_READINGS):
        row = rows[index]
        day = conditions[row.day]
        if not day.solar_only or day.is_dark(row):
            continue
        around = rows[index - CALM_READINGS : index + CALM_READINGS + 1]
        if around[-1].ends_at - around[0].starts_at != len(around) * (row.ends_at - row.starts_at):
            continue
        neighbours = [mean_power_mw(near) for near in around if near is not row]
        if (
            max(neighbours) - min(neighbours) <= CALM_RANGE * day.ceiling_mw
            and mean_power_mw(row) - max(neighbours) > SPIKE_RISE * day.ceiling_mw
        ):
            yield row


def _constant_runs[R: MeterReading](rows: Iterable[R], minutes: int) -> Iterator[list[R]]:
    for _, items in groupby(
        enumerate(rows),
        key=lambda pair: (pair[1].energy_mwh, pair[1].starts_at - pair[0] * minutes * MINUTE),
    ):
        yield [row for _, row in items]


def held_by_logger(
    days: Mapping[date, Sequence[MeterReading]],
    conditions: Mapping[date, DayConditions],
    minutes: int,
) -> set[datetime]:
    """Starts of readings that one value holds through a night and the daylight on both sides.

    A night alone proves nothing: some meters repeat their last value until morning. The night
    must still hold what the meter wrote, before it is read as zero.
    """
    held: set[datetime] = set()
    for run in _constant_runs(_valid(days), minutes):
        lit = Counter(
            row.day
            for row in run
            if any(
                begin <= row.starts_at and row.ends_at <= end
                for begin, end in conditions[row.day].daylight
            )
        )
        if sum(count * minutes * MINUTE > LONGEST_CHANCE_REPEAT for count in lit.values()) > 1:
            held.update(row.starts_at for row in run)
    return held


def _judge_repeats(
    rows: Sequence[MeterReading],
    minutes: int,
    conditions: DayConditions,
    window: tuple[datetime, datetime],
    held: Set[datetime],
    judgement: Judgement,
) -> None:
    begin, end = window
    capacity = conditions.capacity
    daylight = [row for row in rows if row.starts_at < end and row.ends_at > begin]
    peak = max((float(row.energy_mwh) for row in daylight), default=0.0)
    for group in _constant_runs(daylight, minutes):
        duration = minutes * MINUTE * sum(r.starts_at >= begin and r.ends_at <= end for r in group)
        if duration <= LONGEST_CHANCE_REPEAT:
            continue
        energy = float(group[0].energy_mwh)
        power = energy * 60 / minutes
        frozen = (
            power < 0.90 * conditions.ceiling_mw
            if conditions.power_limit_mw
            else (energy < 0.98 * peak or power < 0.45 * capacity.dc_capacity_mw)
        )
        standing = within_standing_power(power, capacity) and group[0].starts_at not in held
        if frozen and standing:
            judgement.standing_still += len(group)
        elif frozen:
            judgement.faults.update((row.starts_at, Fault.FROZEN) for row in group)
        elif duration > 4 * HOUR:
            judgement.plateau = True
