import hashlib
import json
from collections import defaultdict
from collections.abc import Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from functools import cached_property
from math import isfinite
from typing import Literal
from zoneinfo import ZoneInfo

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
from pyracast.forecast_method.weather_selection import (
    RunSummary,
    daylight_by_day,
    newest_complete,
)
from pyracast.forecast_method.weather_selection import (
    daylight_starts as daylight_starts,
)
from pyracast.forecast_method.weather_selection import (
    hours_on as hours_on,
)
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
    available_at: datetime
    sha256: str
    elevation_m: float
    version: int = 1

    @cached_property
    def summary(self) -> RunSummary:
        mask = sum(1 << i for i, hour in enumerate(self.hours) if _weather_complete(hour))
        return RunSummary(
            self.id,
            self.member,
            self.kind,
            self.hours[0].start,
            len(self.hours),
            self.version,
            self.fetched_at,
            self.available_at,
            self.elevation_m,
            self.sha256,
            mask,
        )


def slot_day(slot: datetime, zone: str) -> date:
    return slot.astimezone(ZoneInfo(zone)).date()


def morning_day_over(slot_at: datetime, zone: str, now: datetime) -> bool:
    return slot_day(slot_at, zone) < slot_day(now, zone)


def horizons(slot: datetime, zone: str) -> tuple[date, date]:
    today = slot_day(slot, zone)
    return today + DAY, today + 2 * DAY


def weather_hours_on(row: StoredWeather, starts: tuple[datetime, ...]) -> tuple[WeatherHour, ...]:
    first = row.hours[0].start
    return tuple(
        row.hours[at]
        if 0 <= (at := (start - first) // HOUR) < len(row.hours)
        else WeatherHour(start, None, None, None, None, None)
        for start in starts
    )


class CoverageIndex:
    def __init__(self, rows: Iterable[RunSummary]) -> None:
        self.named: dict[tuple[Member, datetime], list[RunSummary]] = defaultdict(list)
        self.fixed: dict[tuple[Member, datetime], RunSummary] = {}
        for row in rows:
            if row.kind == "single_run":
                self.named[row.member, row.first_hour].append(row)
            else:
                self.fixed[row.member, row.first_hour] = row

    def history_days(self, first: date, end: date, zone: str) -> tuple[date, ...]:
        local = ZoneInfo(zone)
        days: set[date] = set()
        for _, start in self.named:
            initial = start.astimezone(local).date()
            days.update(initial + offset * DAY for offset in range(4))
        for _, start in self.fixed:
            days.update(
                (start.astimezone(local).date(), (start + 23 * HOUR).astimezone(local).date())
            )
        return tuple(sorted(day for day in days if first <= day < end))

    def complete(
        self, member: Member, candidates: Iterable[datetime], daylight: frozenset[datetime]
    ) -> Iterator[RunSummary]:
        for run in candidates:
            if row := newest_complete(self.named.get((member, run), ()), lambda _: daylight):
                yield row

    def overlapping(self, member: Member, starts: tuple[datetime, ...]) -> Iterator[RunSummary]:
        for day in dict.fromkeys(start.date() for start in starts):
            if row := self.fixed.get((member, cycle_at(day, 0))):
                yield row


def chosen_weather_ids(
    plant: PlantFacts,
    slot: datetime,
    first: date,
    days: tuple[date, ...],
    rows: Iterable[RunSummary],
) -> set[int]:
    index = CoverageIndex(rows)
    lead_day = horizons(slot, plant.timezone)[0]
    history = index.history_days(first, min(days[0], lead_day), plant.timezone)
    daylight = daylight_by_day(
        plant.site, (*history, *days), plant.timezone, calculate=daylight_starts
    )
    chosen: set[int] = set()
    for day in history:
        starts = hours_on(day, plant.timezone)
        for member in Member:
            chosen.update(row.id for row in index.overlapping(member, starts))
            candidates = history_candidates(member, slot, day, lead_day)
            chosen.update(row.id for row in index.complete(member, candidates, daylight[day]))
    for day in days:
        for member in Member:
            targets = target_candidates(member, slot, day).ordered
            chosen.update(row.id for row in index.complete(member, targets, daylight[day]))
    return chosen


class WeatherIndex:
    def __init__(self, rows: Iterable[StoredWeather]) -> None:
        self.rows = {row.id: row for row in rows}
        self.coverage = CoverageIndex(row.summary for row in self.rows.values())

    def named_run(
        self,
        member: Member,
        day: date,
        candidates: Iterable[datetime],
        starts: tuple[datetime, ...],
        daylight: frozenset[datetime],
    ) -> tuple[MemberRun, StoredWeather] | None:
        selected = next(self.coverage.complete(member, candidates, daylight), None)
        if selected is None:
            return None
        row = self.rows[selected.id]
        return MemberRun(
            member, day, selected.first_hour, "single_run", weather_hours_on(row, starts)
        ), row

    def fixed_run(
        self, member: Member, day: date, starts: tuple[datetime, ...]
    ) -> MemberRun | None:
        held: dict[datetime, WeatherHour] = {}
        for summary in self.coverage.overlapping(member, starts):
            held.update((hour.start, hour) for hour in self.rows[summary.id].hours)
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
                sun_up,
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
    days = index.coverage.history_days(first, end, plant.timezone)
    daylight = (
        daylight_by_day(plant.site, days, plant.timezone, calculate=daylight_starts) if days else {}
    )
    for day in days:
        starts = hours_on(day, plant.timezone)
        candidates = {member: history_candidates(member, slot, day, lead_day) for member in Member}
        for member in Member:
            named = index.named_run(member, day, candidates[member], starts, daylight[day])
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
    rows: Iterable[RunSummary],
    meter_starts: Sequence[datetime],
    target_days: tuple[date, ...],
    thresholds: HistoryThresholds,
    *,
    as_of: datetime,
) -> dict[date, HistoryCoverageRefusal] | None:
    if not target_days:
        return None
    meter_hours = frozenset(start.astimezone(UTC) for start in meter_starts)
    live_days = horizons(slot, plant.timezone)
    max_cutoff = max(target_days) - timedelta(days=thresholds.meter_lag_days)
    history_end = min(max_cutoff + DAY, live_days[0])
    covered_by_member: dict[Member, dict[date, int]] = {member: {} for member in Member}
    covered_hours_by_day: dict[date, dict[datetime, set[Member]]] = defaultdict(
        lambda: defaultdict(set)
    )
    if meter_hours and first < history_end:
        index = CoverageIndex(row for row in rows if row.available_at <= as_of)
        days = index.history_days(first, history_end, plant.timezone)
        daylight = daylight_by_day(plant.site, days, plant.timezone, calculate=daylight_starts)
        for day in days:
            measured = daylight[day] & meter_hours
            if not measured:
                continue
            starts = hours_on(day, plant.timezone)
            for member in Member:
                candidates = history_candidates(member, slot, day, live_days[0])
                if next(index.complete(member, candidates, daylight[day]), None):
                    covered = measured
                else:
                    fixed = tuple(index.overlapping(member, starts))
                    covered = frozenset(t for t in measured if any(row.usable(t) for row in fixed))
                if covered:
                    covered_by_member[member][day] = len(covered)
                    for start in covered:
                        covered_hours_by_day[day][start].add(member)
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
    index = WeatherIndex(row for row in rows if row.available_at <= as_of)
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
