import hashlib
import json
from collections import defaultdict
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from functools import cache, partial
from math import isfinite
from typing import Literal
from zoneinfo import ZoneInfo

import numpy as np

from pyracast.forecast_method.contract import (
    DatedFacts,
    Member,
    MemberRun,
    MeterHour,
    MethodInput,
    PlantFacts,
    Site,
    WeatherHour,
)
from pyracast.forecast_method.sun import daylight_hours
from pyracast.method_forecasts.gate import (
    DAY,
    HOUR,
    cycle_at,
    history_candidates,
    target_candidates,
)


@dataclass(frozen=True)
class StoredWeather:
    id: int
    member: Member
    kind: Literal["single_run", "fixed_24h"]
    initialised_at: datetime | None
    hours: tuple[WeatherHour, ...]
    fetched_at: datetime
    sha256: str
    elevation_m: float
    version: int = 1


def slot_day(slot: datetime, zone: str) -> date:
    return slot.astimezone(ZoneInfo(zone)).date()


def morning_day_over(slot_at: datetime, zone: str, now: datetime) -> bool:
    return slot_day(slot_at, zone) < slot_day(now, zone)


def horizons(slot: datetime, zone: str) -> tuple[date, date]:
    today = slot_day(slot, zone)
    return today + DAY, today + 2 * DAY


def hours_on(day: date, zone: str) -> tuple[datetime, ...]:
    local = ZoneInfo(zone)
    first = datetime.combine(day, time.min, local).astimezone(UTC)
    end = datetime.combine(day + DAY, time.min, local).astimezone(UTC)
    if first.minute or end.minute:
        raise ValueError("Plant timezone must use whole-hour UTC offsets")
    return tuple(first + i * HOUR for i in range((end - first) // HOUR))


def daylight_starts(site: Site, starts: tuple[datetime, ...]) -> frozenset[datetime]:
    epochs = np.array([int(start.timestamp()) for start in starts], dtype="datetime64[s]")
    return frozenset(
        start for start, sun_up in zip(starts, daylight_hours(site, epochs), strict=True) if sun_up
    )


def _daylight_check(site: Site, starts: tuple[datetime, ...]) -> Callable[[datetime], bool]:
    daytime = cache(partial(daylight_starts, site, starts))
    return lambda start: start in daytime()


def weather_hours_on(row: StoredWeather, starts: tuple[datetime, ...]) -> tuple[WeatherHour, ...]:
    first = row.hours[0].start
    return tuple(
        row.hours[at]
        if 0 <= (at := (start - first) // HOUR) < len(row.hours)
        else WeatherHour(start, None, None, None, None, None)
        for start in starts
    )


def missing_daylight(
    hours: tuple[WeatherHour, ...], is_daylight: Callable[[datetime], bool]
) -> tuple[datetime, ...]:
    return tuple(
        hour.start
        for hour in hours
        if None in (hour.ghi_wm2, hour.dni_wm2, hour.dhi_wm2, hour.temperature_c)
        and is_daylight(hour.start)
    )


class WeatherIndex:
    def __init__(self, rows: Iterable[StoredWeather]) -> None:
        self.named: dict[tuple[Member, datetime], list[StoredWeather]] = {}
        self.fixed: dict[tuple[Member, datetime], StoredWeather] = {}
        for row in rows:
            self._add(row)
        for versions in self.named.values():
            versions.sort(key=lambda version: (version.version, version.id), reverse=True)

    def _add(self, row: StoredWeather) -> None:
        if row.initialised_at is None:
            self.fixed[row.member, row.hours[0].start] = row
        else:
            self.named.setdefault((row.member, row.initialised_at), []).append(row)

    def named_run(
        self,
        member: Member,
        day: date,
        candidates: Iterable[datetime],
        starts: tuple[datetime, ...],
        is_daylight: Callable[[datetime], bool],
    ) -> tuple[MemberRun, StoredWeather] | None:
        for run in candidates:
            for row in self.named.get((member, run), ()):
                hours = weather_hours_on(row, starts)
                if not missing_daylight(hours, is_daylight):
                    return MemberRun(member, day, run, "single_run", hours), row
        return None

    def fixed_run(
        self, member: Member, day: date, starts: tuple[datetime, ...]
    ) -> MemberRun | None:
        held: dict[datetime, WeatherHour] = {}
        for utc_day in dict.fromkeys(start.date() for start in starts):
            row = self.fixed.get((member, cycle_at(utc_day, 0)))
            if row is not None:
                held.update((hour.start, hour) for hour in row.hours)
        if not held:
            return None
        return MemberRun(
            member,
            day,
            None,
            "fixed_24h",
            tuple(
                held.get(start) or WeatherHour(start, None, None, None, None, None)
                for start in starts
            ),
        )


def target_rows(
    site: Site, zone: str, slot: datetime, days: tuple[date, ...], index: WeatherIndex
) -> Iterator[tuple[MemberRun, StoredWeather]]:
    for day in days:
        starts = hours_on(day, zone)
        sun_up = daylight_starts(site, starts)
        for member in Member:
            run = index.named_run(
                member,
                day,
                target_candidates(member, slot, day).ordered,
                starts,
                sun_up.__contains__,
            )
            if run is not None:
                yield run


def select_targets(
    site: Site, zone: str, slot: datetime, days: tuple[date, ...], rows: Iterable[StoredWeather]
) -> tuple[MemberRun, ...]:
    return tuple(run for run, _ in target_rows(site, zone, slot, days, WeatherIndex(rows)))


def _history(
    plant: PlantFacts, slot: datetime, first: date, end: date, lead_day: date, index: WeatherIndex
) -> Iterator[MemberRun]:
    for offset in range((end - first).days):
        day = first + offset * DAY
        starts = hours_on(day, plant.timezone)
        candidates = {member: history_candidates(member, slot, day, lead_day) for member in Member}
        is_daylight = _daylight_check(plant.site, starts)
        for member in Member:
            named = index.named_run(member, day, candidates[member], starts, is_daylight)
            run = named[0] if named is not None else index.fixed_run(member, day, starts)
            if run is not None:
                yield run


@dataclass(frozen=True)
class HistoryThresholds:
    meter_lag_days: int
    min_day_hours: int
    min_meter_days: int
    min_meter_hours: int
    min_history_hours: int
    min_members: int


ZERO_HISTORY_THRESHOLDS = HistoryThresholds(0, 0, 0, 0, 0, 0)


def _weather_complete(hour: WeatherHour) -> bool:
    return all(
        value is not None and isfinite(value)
        for value in (hour.ghi_wm2, hour.dni_wm2, hour.dhi_wm2, hour.temperature_c)
    )


@dataclass(frozen=True)
class HistoryCoverageRefusal:
    status: Literal["short_meter_history", "short_analog_history"]
    member_meter_counts: tuple[tuple[int, int], ...]
    covered_daylight_hours: int | None = None


def _covered_counts(
    day_counts: Mapping[date, int], cutoff: date, thresholds: HistoryThresholds
) -> tuple[int, int]:
    counts = [
        count
        for day, count in day_counts.items()
        if day <= cutoff and count >= thresholds.min_day_hours
    ]
    return len(counts), sum(counts)


def history_refusal(
    plant: PlantFacts,
    slot: datetime,
    first: date,
    rows: Iterable[StoredWeather],
    meter_starts: Sequence[datetime],
    target_days: tuple[date, ...],
    thresholds: HistoryThresholds,
    *,
    as_of: datetime,
) -> dict[date, HistoryCoverageRefusal] | None:
    if not target_days:
        return None
    unique_starts = tuple(sorted({start.astimezone(UTC) for start in meter_starts}))
    daylight_meter = daylight_starts(plant.site, unique_starts) if unique_starts else frozenset()
    live_days = horizons(slot, plant.timezone)
    max_cutoff = max(target_days) - timedelta(days=thresholds.meter_lag_days)
    history_end = min(max_cutoff + DAY, live_days[0])
    covered_by_member: dict[Member, dict[date, int]] = {member: {} for member in Member}
    covered_hours_by_day: dict[date, dict[datetime, set[Member]]] = defaultdict(
        lambda: defaultdict(set)
    )
    if daylight_meter and first < history_end:
        index = WeatherIndex(row for row in rows if row.fetched_at <= as_of)
        for run in _history(plant, slot, first, history_end, live_days[0], index):
            count = 0
            for hour in run.hours:
                if hour.start in daylight_meter and _weather_complete(hour):
                    count += 1
                    covered_hours_by_day[run.day][hour.start].add(run.member)
            if count:
                covered_by_member[run.member][run.day] = count
    refusals: dict[date, HistoryCoverageRefusal] = {}
    for day in target_days:
        cutoff = day - timedelta(days=thresholds.meter_lag_days)
        counts = {
            member: _covered_counts(days, cutoff, thresholds)
            for member, days in covered_by_member.items()
        }
        ready_members = {
            member
            for member, (d, h) in counts.items()
            if d >= thresholds.min_meter_days and h >= thresholds.min_meter_hours
        }
        if len(ready_members) < thresholds.min_members:
            refusals[day] = HistoryCoverageRefusal("short_meter_history", tuple(counts.values()))
            continue
        analog_hours = sum(
            1
            for hist_day, hours in covered_hours_by_day.items()
            if hist_day <= cutoff
            for members in hours.values()
            if len(members & ready_members) >= thresholds.min_members
        )
        if analog_hours < thresholds.min_history_hours:
            refusals[day] = HistoryCoverageRefusal(
                "short_analog_history", tuple(counts.values()), analog_hours
            )
            continue
        return None
    return refusals


def assemble(
    plant: PlantFacts,
    slot: datetime,
    first: date,
    rows: Iterable[StoredWeather],
    meter: tuple[MeterHour, ...],
    *,
    as_of: datetime,
    target_days: tuple[date, ...] | None = None,
) -> MethodInput:
    inputs, _ = assemble_with_weather(
        plant, slot, first, rows, meter, as_of=as_of, target_days=target_days
    )
    return inputs


def assemble_with_weather(
    plant: PlantFacts,
    slot: datetime,
    first: date,
    rows: Iterable[StoredWeather],
    meter: tuple[MeterHour, ...],
    *,
    as_of: datetime,
    target_days: tuple[date, ...] | None = None,
) -> tuple[MethodInput, tuple[tuple[MemberRun, StoredWeather], ...]]:
    live_days = horizons(slot, plant.timezone)
    days = live_days if target_days is None else target_days
    index = WeatherIndex(row for row in rows if row.fetched_at <= as_of)
    chosen = tuple(target_rows(plant.site, plant.timezone, slot, days, index))
    inputs = MethodInput(
        plant,
        slot,
        days,
        tuple(run for run, _ in chosen),
        tuple(_history(plant, slot, first, min(days[0], live_days[0]), live_days[0], index)),
        tuple(sorted(meter, key=lambda hour: hour.start)),
    )
    return inputs, chosen


def _iso(value: object) -> str:
    if isinstance(value, date):
        return value.isoformat()
    raise TypeError(type(value).__name__)


def canonical_json(value: object) -> str:
    return json.dumps(value, default=_iso, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _digest(value: object) -> str:
    return hashlib.sha256(canonical_json(value).encode()).hexdigest()


def history_digest(history: tuple[MemberRun, ...]) -> str:
    return _digest([vars(run) | {"hours": [vars(hour) for hour in run.hours]} for run in history])


def meter_digest(meter: tuple[MeterHour, ...]) -> str:
    return _digest([vars(hour) for hour in meter])


def facts_digest(facts: tuple[DatedFacts, ...]) -> str:
    return _digest([vars(fact) for fact in facts])


def layout_digest(layout: Sequence[Mapping[str, object]]) -> str:
    return _digest(list(layout))
