import hashlib
import json
from collections import defaultdict
from collections.abc import Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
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
from pyracast.method_forecasts.gate import horizons as _horizons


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


@dataclass(frozen=True)
class SelectedTargetRun:
    day: date
    member: Member
    run: RunSummary


@dataclass(frozen=True)
class SelectedHistoryRun:
    day: date
    member: Member
    kind: Literal["single_run", "fixed_24h"]
    runs: tuple[RunSummary, ...]


@dataclass(frozen=True)
class WeatherSelection:
    days: tuple[date, ...]
    targets: tuple[SelectedTargetRun, ...]
    history: tuple[SelectedHistoryRun, ...]
    _digests: dict[tuple[str, date | None], str] = field(
        default_factory=dict, compare=False, repr=False, hash=False
    )

    @property
    def target_ids(self) -> set[int]:
        return {entry.run.id for entry in self.targets}

    @property
    def history_ids(self) -> set[int]:
        return {row.id for entry in self.history for row in entry.runs}

    @property
    def first_history_day(self) -> date | None:
        return self.history[0].day if self.history else None

    def digest(self, zone: str, *, up_to: date | None = None) -> str:
        limit = (
            None if up_to is None or not self.history or self.history[-1].day <= up_to else up_to
        )
        key = (zone, limit)
        if key not in self._digests:
            self._digests[key] = _digest(
                {
                    "timezone": zone,
                    "history": [
                        {
                            "day": entry.day,
                            "member": entry.member.value,
                            "kind": entry.kind,
                            "runs": [
                                [
                                    row.id,
                                    row.version,
                                    row.first_hour,
                                    row.hour_count,
                                    row.sha256,
                                    row.usable_mask,
                                ]
                                for row in entry.runs
                            ],
                        }
                        for entry in self.history
                        if limit is None or entry.day <= limit
                    ],
                }
            )
        return self._digests[key]


_SINGLE_RUN: Literal["single_run"] = "single_run"
_FIXED_24H: Literal["fixed_24h"] = "fixed_24h"


def _select_targets(
    index: CoverageIndex,
    days: tuple[date, ...],
    slot: datetime,
    daylight: Mapping[date, frozenset[datetime]],
) -> tuple[SelectedTargetRun, ...]:
    targets: list[SelectedTargetRun] = []
    for day in days:
        for member in Member:
            selected = next(
                index.complete(member, target_candidates(member, slot, day).ordered, daylight[day]),
                None,
            )
            if selected is not None:
                targets.append(SelectedTargetRun(day, member, selected))
    return tuple(targets)


def _select_history_day(
    index: CoverageIndex,
    day: date,
    slot: datetime,
    first_live: date,
    zone: str,
    daylight: frozenset[datetime],
) -> list[SelectedHistoryRun]:
    starts = hours_on(day, zone)
    selected_runs: list[SelectedHistoryRun] = []
    for member in Member:
        candidates = history_candidates(member, slot, day, first_live)
        selected = next(index.complete(member, candidates, daylight), None)
        if selected is not None:
            selected_runs.append(SelectedHistoryRun(day, member, _SINGLE_RUN, (selected,)))
            continue
        fixed = tuple(row for row in index.overlapping(member, starts) if row.hour_count > 0)
        if fixed:
            selected_runs.append(SelectedHistoryRun(day, member, _FIXED_24H, fixed))
    return selected_runs


def select_weather(
    plant: PlantFacts,
    slot: datetime,
    first: date,
    rows: Iterable[RunSummary],
    *,
    as_of: datetime,
    target_days: tuple[date, ...] | None = None,
) -> WeatherSelection:
    live_days = _horizons(slot, plant.timezone)
    days = live_days if target_days is None else target_days
    index = CoverageIndex(row for row in rows if row.available_at <= as_of)
    history_days = index.history_days(first, min(days[0], live_days[0]), plant.timezone)
    daylight = daylight_by_day(
        plant.site, (*history_days, *days), plant.timezone, calculate=daylight_starts
    )
    targets = _select_targets(index, days, slot, daylight)
    history = tuple(
        entry
        for day in history_days
        for entry in _select_history_day(
            index, day, slot, live_days[0], plant.timezone, daylight[day]
        )
    )
    return WeatherSelection(days, targets, history)


def materialize_targets(
    targets: Sequence[SelectedTargetRun],
    rows: Mapping[int, StoredWeather],
    zone: str,
) -> tuple[tuple[MemberRun, StoredWeather], ...]:
    result: list[tuple[MemberRun, StoredWeather]] = []
    for entry in targets:
        row = rows[entry.run.id]
        starts = hours_on(entry.day, zone)
        run = MemberRun(
            entry.member,
            entry.day,
            entry.run.first_hour,
            "single_run",
            weather_hours_on(row, starts),
        )
        result.append((run, row))
    return tuple(result)


def materialize_history(
    history: Sequence[SelectedHistoryRun],
    rows: Mapping[int, StoredWeather],
    zone: str,
) -> tuple[MemberRun, ...]:
    result: list[MemberRun] = []
    for entry in history:
        starts = hours_on(entry.day, zone)
        if entry.kind == "single_run":
            selected = entry.runs[0]
            result.append(
                MemberRun(
                    entry.member,
                    entry.day,
                    selected.first_hour,
                    "single_run",
                    weather_hours_on(rows[selected.id], starts),
                )
            )
        else:
            held: dict[datetime, WeatherHour] = {}
            for selected in entry.runs:
                held.update((hour.start, hour) for hour in rows[selected.id].hours)
            result.append(
                MemberRun(
                    entry.member,
                    entry.day,
                    None,
                    "fixed_24h",
                    tuple(
                        held.get(start) or WeatherHour(start, None, None, None, None, None)
                        for start in starts
                    ),
                )
            )
    return tuple(result)


@dataclass(frozen=True)
class HistoryThresholds:
    meter_lag_days: int
    min_day_hours: int
    min_meter_days: int
    min_meter_hours: int
    min_members: int


ZERO_HISTORY_THRESHOLDS = HistoryThresholds(0, 0, 0, 0, 0)


def _weather_complete(hour: WeatherHour) -> bool:
    return all(
        value is not None and isfinite(value)
        for value in (hour.ghi_wm2, hour.dni_wm2, hour.dhi_wm2, hour.temperature_c)
    )


@dataclass(frozen=True)
class HistoryCoverageRefusal:
    member_meter_counts: tuple[tuple[int, int], ...]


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
    live_days = _horizons(slot, plant.timezone)
    max_cutoff = max(target_days) - timedelta(days=thresholds.meter_lag_days)
    history_end = min(max_cutoff + DAY, live_days[0])
    covered_by_member: dict[Member, dict[date, int]] = {member: {} for member in Member}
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
    refusals: dict[date, HistoryCoverageRefusal] = {}
    for day in target_days:
        cutoff = day - timedelta(days=thresholds.meter_lag_days)
        counts = tuple(
            _covered_counts(days, cutoff, thresholds) for days in covered_by_member.values()
        )
        ready = sum(
            days >= thresholds.min_meter_days and hours >= thresholds.min_meter_hours
            for days, hours in counts
        )
        if ready >= thresholds.min_members:
            return None
        refusals[day] = HistoryCoverageRefusal(counts)
    return refusals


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
    by_id = {row.id: row for row in rows if row.available_at <= as_of}
    selection = select_weather(
        plant,
        slot,
        first,
        (row.summary for row in by_id.values()),
        as_of=as_of,
        target_days=target_days,
    )
    chosen = materialize_targets(selection.targets, by_id, plant.timezone)
    inputs = MethodInput(
        plant,
        slot,
        selection.days,
        tuple(run for run, _ in chosen),
        materialize_history(selection.history, by_id, plant.timezone),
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
