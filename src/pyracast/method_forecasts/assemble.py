import hashlib
import json
import struct
from bisect import bisect_left
from collections import OrderedDict, defaultdict
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from functools import cached_property
from math import isfinite
from threading import Lock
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
    newest_complete,
)
from pyracast.forecast_method.weather_selection import (
    daylight_starts as daylight_starts,
)
from pyracast.forecast_method.weather_selection import (
    hours_on as hours_on,
)
from pyracast.hosted_weather.plan import Kind
from pyracast.method_forecasts.gate import (
    DAY,
    HOUR,
    Closing,
    cycle_at,
    history_candidates,
    runs_for_target,
)
from pyracast.method_forecasts.gate import horizons as _horizons


@dataclass(frozen=True)
class StoredWeather:
    id: int
    member: Member
    kind: Kind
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


type _DaylightCalculate = Callable[[Site, tuple[datetime, ...]], frozenset[datetime]]
type _DaylightKey = tuple[bytes, str, date, tuple[datetime, ...]]

_DEFAULT_DAYLIGHT_STARTS: _DaylightCalculate = daylight_starts
_DAYLIGHT_CACHE_LIMIT = 32_768
_daylight_lock = Lock()
_daylight_cache: OrderedDict[_DaylightKey, frozenset[datetime]] = OrderedDict()


def _site_cache_bytes(site: Site) -> bytes | None:
    coords = (site.latitude, site.longitude, site.altitude_m)
    if not all(
        not isinstance(v, bool) and isinstance(v, (int, float)) and isfinite(v) for v in coords
    ):
        return None
    return struct.pack(">ddd", site.latitude, site.longitude, site.altitude_m)


def _compute_daylight_from_hours(
    site: Site,
    hours_by_day: Mapping[date, tuple[datetime, ...]],
    calculate: _DaylightCalculate,
) -> dict[date, frozenset[datetime]]:
    light = calculate(site, tuple(start for starts in hours_by_day.values() for start in starts))
    return {day: light.intersection(starts) for day, starts in hours_by_day.items()}


def cached_daylight_by_day(
    site: Site,
    days: Iterable[date],
    zone: str,
    *,
    calculate: _DaylightCalculate | None = None,
) -> dict[date, frozenset[datetime]]:
    active = daylight_starts if calculate is None else calculate
    ordered_days = sorted(set(days))
    if not ordered_days:
        return {}
    hours_by_day = {day: hours_on(day, zone) for day in ordered_days}
    site_bytes = _site_cache_bytes(site) if active is _DEFAULT_DAYLIGHT_STARTS else None
    if site_bytes is None:
        return _compute_daylight_from_hours(site, hours_by_day, active)
    found: dict[date, frozenset[datetime]] = {}
    missing: list[date] = []
    with _daylight_lock:
        for day in ordered_days:
            key: _DaylightKey = (site_bytes, zone, day, hours_by_day[day])
            if (cached := _daylight_cache.get(key)) is not None:
                _daylight_cache.move_to_end(key)
                found[day] = cached
            else:
                missing.append(day)
    if missing:
        computed = _compute_daylight_from_hours(
            site, {day: hours_by_day[day] for day in missing}, active
        )
        with _daylight_lock:
            for day, day_light in computed.items():
                key = (site_bytes, zone, day, hours_by_day[day])
                _daylight_cache[key] = day_light
                _daylight_cache.move_to_end(key)
                found[day] = day_light
            while len(_daylight_cache) > _DAYLIGHT_CACHE_LIMIT:
                _daylight_cache.popitem(last=False)
    return {day: found[day] for day in ordered_days}


class CoverageIndex:
    def __init__(self, rows: Iterable[RunSummary]) -> None:
        self.named: dict[tuple[Member, datetime], list[RunSummary]] = defaultdict(list)
        self.fixed: dict[tuple[Member, datetime], RunSummary] = {}
        # Only target days read them: what is learnt has the shorter lead.
        self.two_days_lead: dict[tuple[Member, datetime], RunSummary] = {}
        self._days_by_zone: dict[str, tuple[date, ...]] = {}
        for row in rows:
            if row.kind == "single_run":
                self.named[row.member, row.first_hour].append(row)
            elif row.kind == "fixed_48h":
                self.two_days_lead[row.member, row.first_hour] = row
            else:
                self.fixed[row.member, row.first_hour] = row

    def _all_days(self, zone: str) -> tuple[date, ...]:
        cached = self._days_by_zone.get(zone)
        if cached is None:
            local = ZoneInfo(zone)
            days: set[date] = set()
            for _, start in self.named:
                initial = start.astimezone(local).date()
                days.update(initial + offset * DAY for offset in range(4))
            for _, start in self.fixed:
                days.update(
                    (start.astimezone(local).date(), (start + 23 * HOUR).astimezone(local).date())
                )
            cached = tuple(sorted(days))
            self._days_by_zone[zone] = cached
        return cached

    def history_days(self, first: date, end: date, zone: str) -> tuple[date, ...]:
        all_days = self._all_days(zone)
        if first >= end or not all_days:
            return ()
        return all_days[bisect_left(all_days, first) : bisect_left(all_days, end)]

    def complete(
        self, member: Member, candidates: Iterable[datetime], daylight: frozenset[datetime]
    ) -> Iterator[RunSummary]:
        for run in candidates:
            if row := newest_complete(self.named.get((member, run), ()), lambda _: daylight):
                yield row

    def at_two_days_lead(
        self, member: Member, day: date, daylight: frozenset[datetime]
    ) -> RunSummary | None:
        row = self.two_days_lead.get((member, cycle_at(day, 0)))
        return row if row is not None and row.complete(daylight) else None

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
    closing: Closing | None,
) -> tuple[SelectedTargetRun, ...]:
    targets: list[SelectedTargetRun] = []
    for day in days:
        for member in Member:
            selected = next(
                index.complete(member, runs_for_target(member, slot, day, closing), daylight[day]),
                None,
            )
            if selected is None and closing and closing.admits_fixed_lead(member, day, 2):
                selected = index.at_two_days_lead(member, day, daylight[day])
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
    closing: Closing | None = None,
) -> list[SelectedHistoryRun]:
    starts = hours_on(day, zone)
    selected_runs: list[SelectedHistoryRun] = []
    for member in Member:
        candidates = history_candidates(member, slot, day, first_live)
        if closing is not None:
            candidates = tuple(run for run in candidates if closing.admits(member, run))
        selected = next(index.complete(member, candidates, daylight), None)
        if selected is not None:
            selected_runs.append(SelectedHistoryRun(day, member, _SINGLE_RUN, (selected,)))
            continue
        fixed = tuple(
            row
            for row in index.overlapping(member, starts)
            if row.hour_count > 0
            and (closing is None or closing.admits_fixed_lead(member, row.first_hour.date()))
        )
        if fixed:
            selected_runs.append(SelectedHistoryRun(day, member, _FIXED_24H, fixed))
    return selected_runs


class SharedWeather:
    def __init__(
        self,
        site: Site,
        zone: str,
        slot: datetime,
        rows: Iterable[RunSummary],
        *,
        as_of: datetime,
        calculate: _DaylightCalculate | None = None,
    ) -> None:
        self.site = site
        self.zone = zone
        self.slot = slot
        self.slot_utc = slot.astimezone(UTC)
        self.as_of = as_of
        self.as_of_utc = as_of.astimezone(UTC)
        self._calculate = daylight_starts if calculate is None else calculate
        self._rows: tuple[RunSummary, ...] | None = rows if isinstance(rows, tuple) else None
        self.live_days = _horizons(slot, zone)
        self.index = CoverageIndex(
            row for row in rows if row.available_at.astimezone(UTC) <= self.as_of_utc
        )
        self._history_by_day: dict[date, tuple[SelectedHistoryRun, ...]] = {}

    def matches(
        self,
        site: Site,
        zone: str,
        slot: datetime,
        rows: Iterable[RunSummary],
        as_of: datetime,
        calculate: _DaylightCalculate,
    ) -> bool:
        return (
            self._rows is not None
            and rows is self._rows
            and self.site == site
            and self.zone == zone
            and self.slot_utc == slot.astimezone(UTC)
            and self.as_of_utc == as_of.astimezone(UTC)
            and self._calculate is calculate
        )

    def select_history_day(
        self, day: date, daylight_on_day: frozenset[datetime]
    ) -> tuple[SelectedHistoryRun, ...]:
        cached = self._history_by_day.get(day)
        if cached is None:
            cached = tuple(
                _select_history_day(
                    self.index, day, self.slot, self.live_days[0], self.zone, daylight_on_day
                )
            )
            self._history_by_day[day] = cached
        return cached

    def select(
        self,
        first: date,
        target_days: tuple[date, ...] | None = None,
        closing: Closing | None = None,
    ) -> WeatherSelection:
        days = self.live_days if target_days is None else target_days
        history_days = self.index.history_days(first, min(days[0], self.live_days[0]), self.zone)
        # A day is learnt from runs of the days before it.
        doubtful = (
            ()
            if closing is None
            else tuple(day for day in history_days if day > closing.earliest_late_run.date())
        )
        shared_days = history_days[: len(history_days) - len(doubtful)]
        missing_history = [day for day in shared_days if day not in self._history_by_day]
        daylight = cached_daylight_by_day(
            self.site,
            (*missing_history, *doubtful, *days),
            self.zone,
            calculate=self._calculate,
        )
        for day in missing_history:
            self.select_history_day(day, daylight[day])
        targets = _select_targets(self.index, days, self.slot, daylight, closing)
        history = [entry for day in shared_days for entry in self._history_by_day[day]]
        for day in doubtful:
            history += _select_history_day(
                self.index, day, self.slot, self.live_days[0], self.zone, daylight[day], closing
            )
        return WeatherSelection(days, targets, tuple(history))


def _resolve_shared_weather(
    shared_weather: SharedWeather | None,
    site: Site,
    zone: str,
    slot: datetime,
    rows: Iterable[RunSummary],
    as_of: datetime,
) -> SharedWeather:
    active = daylight_starts
    if shared_weather is not None and shared_weather.matches(site, zone, slot, rows, as_of, active):
        return shared_weather
    return SharedWeather(site, zone, slot, rows, as_of=as_of, calculate=active)


def select_weather(
    plant: PlantFacts,
    slot: datetime,
    first: date,
    rows: Iterable[RunSummary],
    *,
    as_of: datetime,
    target_days: tuple[date, ...] | None = None,
    shared_weather: SharedWeather | None = None,
    closing: Closing | None = None,
) -> WeatherSelection:
    weather = _resolve_shared_weather(shared_weather, plant.site, plant.timezone, slot, rows, as_of)
    return weather.select(first, target_days, closing)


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
            row.initialised_at,
            row.kind,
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


def _measured_day_batches(
    days: Sequence[date],
    zone: str,
    meter_hours: frozenset[datetime],
    batch_size: int,
) -> Iterator[list[tuple[date, frozenset[datetime]]]]:
    batch: list[tuple[date, frozenset[datetime]]] = []
    for day in reversed(days):
        if day_meter := meter_hours.intersection(hours_on(day, zone)):
            batch.append((day, day_meter))
            if len(batch) == batch_size:
                yield batch
                batch = []
    if batch:
        yield batch


def _covered_hour_count(entry: SelectedHistoryRun, measured: frozenset[datetime]) -> int:
    if entry.kind == "single_run":
        return len(measured)
    return sum(1 for t in measured if any(row.usable(t) for row in entry.runs))


def _initial_ready_members(thresholds: HistoryThresholds) -> int:
    return sum(thresholds.min_meter_days <= 0 and thresholds.min_meter_hours <= 0 for _ in Member)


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
    shared_weather: SharedWeather | None = None,
) -> dict[date, HistoryCoverageRefusal] | None:
    if not target_days:
        return None
    meter_hours = frozenset(start.astimezone(UTC) for start in meter_starts)
    live_days = _horizons(slot, plant.timezone)
    lag = timedelta(days=thresholds.meter_lag_days)
    cutoffs = tuple((day, day - lag) for day in target_days)
    max_cutoff = max(cutoff for _, cutoff in cutoffs)
    history_end = min(max_cutoff + DAY, live_days[0])
    initially_ready = _initial_ready_members(thresholds) >= thresholds.min_members
    covered_by_member: dict[Member, dict[date, int]] = {member: {} for member in Member}
    if meter_hours and first < history_end:
        weather = _resolve_shared_weather(
            shared_weather, plant.site, plant.timezone, slot, rows, as_of
        )
        days = weather.index.history_days(first, history_end, plant.timezone)
        if initially_ready:
            if days:
                cached_daylight_by_day(
                    plant.site, (days[-1],), plant.timezone, calculate=weather._calculate
                )
            return None
        batch_size = min(max(thresholds.min_meter_days + 4, 16), 64)
        counted_days = {member: 0 for member in Member}
        counted_hours = {member: 0 for member in Member}
        ready_members: set[Member] = set()
        for batch in _measured_day_batches(days, plant.timezone, meter_hours, batch_size):
            daylight = cached_daylight_by_day(
                plant.site,
                (day for day, _ in batch),
                plant.timezone,
                calculate=weather._calculate,
            )
            for day, day_meter in batch:
                measured = daylight[day] & day_meter
                if not measured:
                    continue
                for entry in weather.select_history_day(day, daylight[day]):
                    covered_count = _covered_hour_count(entry, measured)
                    if not covered_count:
                        continue
                    member = entry.member
                    covered_by_member[member][day] = covered_count
                    if covered_count >= thresholds.min_day_hours:
                        counted_days[member] += 1
                        counted_hours[member] += covered_count
                        if (
                            counted_days[member] >= thresholds.min_meter_days
                            and counted_hours[member] >= thresholds.min_meter_hours
                        ):
                            ready_members.add(member)
                if len(ready_members) >= thresholds.min_members:
                    return None
    if initially_ready:
        return None
    return {
        day: HistoryCoverageRefusal(
            tuple(
                _covered_counts(member_days, cutoff, thresholds)
                for member_days in covered_by_member.values()
            )
        )
        for day, cutoff in cutoffs
    }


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
    as_of_utc = as_of.astimezone(UTC)
    by_id = {row.id: row for row in rows if row.available_at.astimezone(UTC) <= as_of_utc}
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
