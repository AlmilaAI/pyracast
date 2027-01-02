from collections import defaultdict
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime, timedelta

import numpy as np

from pyracast.forecast_method import chain
from pyracast.forecast_method.chain import ArrayInService, LayoutInService
from pyracast.forecast_method.contract import HourlyWeather, Member, WeatherHour
from pyracast.forecast_method.levels import METER_LAG_DAYS, MIN_DAY_HOURS
from pyracast.forecast_method.method import DEFAULT_TRACKER
from pyracast.forecast_method.weather_selection import RunSummary, daylight_starts, hours_on
from pyracast.hosted_weather.models import HostedRun
from pyracast.hosted_weather.selection import admissible_runs, at_point, summaries, summary
from pyracast.links.hours import read_hours
from pyracast.local_time import local_day_bounds
from pyracast.method_forecasts.assemble import CoverageIndex, StoredWeather, weather_hours_on
from pyracast.method_forecasts.clock_evidence import Hours
from pyracast.method_forecasts.gate import cycle_at, history_candidates, horizons
from pyracast.method_forecasts.inputs import (
    RecordedCall,
    has_complete_pre_exclusion_meter_pin,
    original_stop_revision_ids,
    read_weather,
    recorded_call,
)
from pyracast.outage_engine.stops import Span
from pyracast.plants.capacity import Row, begun_by, covering, local_day
from pyracast.plants.layout import dated_layouts
from pyracast.plants.measurement_policy import LinkedPin
from pyracast.plants.measurements import (
    Measurement,
    meter_configurations_at,
    select_configuration_meter,
)
from pyracast.plants.models import MethodIssue, MethodIssueVersion, PlantConfiguration

_REQUIRED_INPUT_KEYS = frozenset({"site", "as_of", "weather_ids", "meter_snapshot_ids"})
_INITIAL_WINDOW_DAYS = 3
_MAX_WINDOW_DAYS = 56

type _ConfigurationKey = tuple[int, datetime, int | None]
type _MeterScopeKey = tuple[
    int,
    datetime,
    datetime,
    datetime,
    str | None,
    tuple[int, ...],
    int | None,
    tuple[int, ...] | None,
    tuple[int, ...] | None,
    int,
    str,
    str,
    LinkedPin | None,
    tuple[Span, ...],
    Hours,
    Hours,
]
type _WeatherScopeKey = tuple[
    float, float, str, datetime, datetime, tuple[int, ...], tuple[Member, ...]
]


@dataclass
class _WeatherWindowCache:
    coverage: CoverageIndex = field(default_factory=lambda: CoverageIndex(()))
    loaded_hours: set[datetime] = field(default_factory=set)


@dataclass
class LatestProductionCache:
    """Per-request memoization shared across days of one plant read (for example PlantDaysView)."""

    configurations: dict[_ConfigurationKey, list[PlantConfiguration]] = field(default_factory=dict)
    meter_by_day: dict[_MeterScopeKey, dict[date, frozenset[datetime]]] = field(
        default_factory=dict
    )
    weather_coverage: dict[_WeatherScopeKey, _WeatherWindowCache] = field(default_factory=dict)
    weather_runs: dict[int, StoredWeather] = field(default_factory=dict)


def _used_members(diagnostics: object) -> tuple[Member, ...]:
    if not isinstance(diagnostics, Mapping):
        return ()
    raw_names: Sequence[object] = ()
    method = diagnostics.get("method")
    if isinstance(method, Mapping) and isinstance(levels := method.get("levels"), Mapping):
        raw_names = tuple(levels.keys())
    elif isinstance(members := diagnostics.get("members"), list):
        raw_names = members
    known = {member.value: member for member in Member}
    result: list[Member] = []
    for name in raw_names:
        if isinstance(name, str) and (member := known.get(name)) is not None:
            result.append(member)
    return tuple(dict.fromkeys(result))


def _meter_incident_revision_ids(
    issue: MethodIssue, version: MethodIssueVersion | None, call: RecordedCall
) -> list[int] | None:
    if version is None:
        return call.incident_revision_ids
    revisions = list(version.incident_revision_ids)
    if not has_complete_pre_exclusion_meter_pin(issue):
        return sorted({*revisions, *original_stop_revision_ids(issue, recorded_call(issue))})
    return revisions


def _day_windows(first_day: date, cutoff_day: date) -> Iterator[tuple[date, date]]:
    win_last = cutoff_day
    span = _INITIAL_WINDOW_DAYS
    while win_last >= first_day:
        win_first = max(first_day, win_last - timedelta(days=span - 1))
        yield win_first, win_last
        win_last = win_first - timedelta(days=1)
        span = min(span * 2, _MAX_WINDOW_DAYS)


def _configurations(
    issue: MethodIssue,
    cutoff: datetime,
    evidence_id_cutoff: int | None,
    cache: LatestProductionCache,
) -> list[PlantConfiguration]:
    key: _ConfigurationKey = (issue.plant_id, cutoff, evidence_id_cutoff)
    if key not in cache.configurations:
        cache.configurations[key] = meter_configurations_at(
            issue.plant, cutoff, evidence_id_cutoff=evidence_id_cutoff
        )
    return cache.configurations[key]


def _meter_hours_in_window(
    issue: MethodIssue,
    call: RecordedCall,
    window_start: datetime,
    window_end: datetime,
    cutoff: datetime,
    meter_revision_ids: list[int] | None,
    zone: str,
    win_first: date,
    win_last: date,
    cache: LatestProductionCache,
) -> dict[date, frozenset[datetime]]:
    key: _MeterScopeKey = (
        issue.plant_id,
        window_start,
        window_end,
        cutoff,
        call.site.measurement_basis,
        tuple(call.snapshot_ids),
        call.meter_evidence_id_cutoff,
        tuple(call.meter_withdrawal_ids) if call.meter_withdrawal_ids is not None else None,
        tuple(meter_revision_ids) if meter_revision_ids is not None else None,
        call.site.capacity.pk,
        call.meter_policy.value,
        call.measurement_selection_policy,
        call.linked_pin,
        call.left_out.spans,
        *(
            (call.left_out.clock.suspect, frozenset(call.left_out.clock.energies))
            if call.left_out.clock and not call.left_out.clock.pin["fallback"]
            else (frozenset(), frozenset())
        ),
    )
    day_cache = cache.meter_by_day.setdefault(key, {})
    span_days = (win_last - win_first).days + 1
    window_days = [win_first + timedelta(days=offset) for offset in range(span_days)]
    uncached = [day for day in window_days if day not in day_cache]
    if uncached:
        lo_day, hi_day = uncached[0], uncached[-1]
        chunk_start = max(window_start, local_day_bounds(lo_day, zone)[0])
        chunk_end = min(window_end, local_day_bounds(hi_day, zone)[1])
        configurations = _configurations(issue, cutoff, call.meter_evidence_id_cutoff, cache)
        linked: list[Measurement] = []
        if call.linked_pin:
            linked, _ = read_hours(
                call.linked_pin.window(chunk_end, start=chunk_start),
                issue.plant_id,
                call.site.measurement_basis,
                chunk_start,
                chunk_end,
                cutoff,
            )
        rows: list[Measurement]
        rows, _ = select_configuration_meter(
            configurations,
            chunk_start,
            chunk_end,
            cutoff,
            measurement_basis=call.site.measurement_basis,
            snapshot_ids=call.snapshot_ids,
            evidence_id_cutoff=call.meter_evidence_id_cutoff,
            meter_withdrawal_ids=call.meter_withdrawal_ids,
            incident_revision_ids=meter_revision_ids,
            capacity=call.site.capacity,
            meter_policy=call.meter_policy,
            policy=call.measurement_selection_policy,
            linked=linked,
        )
        grouped: defaultdict[date, set[datetime]] = defaultdict(set)
        for row in call.left_out.learning(rows):
            utc_start = row.starts_at.astimezone(UTC)
            grouped[local_day(utc_start, zone)].add(utc_start)
        fill_days = (hi_day - lo_day).days + 1
        for offset in range(fill_days):
            day = lo_day + timedelta(days=offset)
            day_cache[day] = frozenset(grouped.get(day, ()))
    return day_cache


def _needed_weather_hours(
    days: Sequence[tuple[date, tuple[datetime, ...], frozenset[datetime], frozenset[datetime]]],
    used: tuple[Member, ...],
    slot: datetime,
    lead_day: date,
) -> frozenset[datetime]:
    hours: set[datetime] = set()
    for day, starts, _, _ in days:
        for member in used:
            hours.update(history_candidates(member, slot, day, lead_day))
        hours.update(cycle_at(start.date(), 0) for start in starts)
    return frozenset(hours)


def _weather_coverage_for_hours(
    call: RecordedCall,
    used: tuple[Member, ...],
    needed_hours: frozenset[datetime],
    cache: LatestProductionCache,
) -> CoverageIndex:
    point = call.site.point
    key: _WeatherScopeKey = (
        point.latitude,
        point.longitude,
        call.site.mode.value,
        call.as_of,
        call.site.slot,
        tuple(call.weather_ids),
        used,
    )
    entry = cache.weather_coverage.setdefault(key, _WeatherWindowCache())
    missing_hours = needed_hours - entry.loaded_hours
    if missing_hours:
        rows = at_point(
            admissible_runs(call.site.mode, call.as_of),
            point,
        ).filter(
            kind__in=("single_run", "fixed_24h"),
            model__in=[member.value for member in used],
            first_hour__in=sorted(missing_hours),
            first_hour__lte=call.site.slot,
            pk__in=call.weather_ids,
        )
        for row in summaries(rows.order_by("pk")):
            item = summary(row)
            if item.kind == "single_run":
                entry.coverage.named[item.member, item.first_hour].append(item)
            else:
                entry.coverage.fixed[item.member, item.first_hour] = item
        entry.loaded_hours.update(missing_hours)
    return entry.coverage


def _stored_runs(ids: Sequence[int], cache: LatestProductionCache) -> dict[int, StoredWeather]:
    missing = [pk for pk in dict.fromkeys(ids) if pk not in cache.weather_runs]
    if missing:
        queryset = (
            HostedRun.objects.filter(pk__in=missing).select_related("availability").defer("request")
        )
        for row in queryset:
            stored = read_weather(row)
            cache.weather_runs[stored.id] = stored
    return {pk: cache.weather_runs[pk] for pk in ids}


def _member_day_runs(
    coverage: CoverageIndex,
    member: Member,
    day: date,
    slot: datetime,
    lead_day: date,
    starts: tuple[datetime, ...],
    daylight: frozenset[datetime],
) -> tuple[str, tuple[RunSummary, ...]]:
    candidates = history_candidates(member, slot, day, lead_day)
    named = next(coverage.complete(member, candidates, daylight), None)
    if named is not None:
        return "single_run", (named,)
    return "fixed_24h", tuple(coverage.overlapping(member, starts))


def _day_weather_hours(
    kind: str,
    selected: tuple[RunSummary, ...],
    starts: tuple[datetime, ...],
    runs: Mapping[int, StoredWeather],
) -> tuple[WeatherHour, ...]:
    if kind == "single_run":
        return weather_hours_on(runs[selected[0].id], starts)
    held: dict[datetime, WeatherHour] = {}
    for summary_row in selected:
        held.update((hour.start, hour) for hour in runs[summary_row.id].hours)
    return tuple(
        held.get(start) or WeatherHour(start, None, None, None, None, None) for start in starts
    )


def _hourly_weather(starts: tuple[datetime, ...], hours: tuple[WeatherHour, ...]) -> HourlyWeather:
    stamps = np.array(
        [np.datetime64(start.astimezone(UTC).replace(tzinfo=None), "s") for start in starts],
        dtype="datetime64[s]",
    )
    values = (
        np.asarray(
            [
                (hour.ghi_wm2, hour.dni_wm2, hour.dhi_wm2, hour.temperature_c, hour.wind_speed_ms)
                for hour in hours
            ],
            dtype=np.float64,
        )
        .reshape(-1, 5)
        .T
    )
    ghi, dni, dhi, temperature, wind = values
    return HourlyWeather(stamps, ghi, dni, dhi, temperature, wind)


def _layout_for_day(rows: Sequence[Row], day: date, hour_count: int) -> LayoutInService:
    arrays = dated_layouts(begun_by(rows, day))[-1].arrays or (DEFAULT_TRACKER,)
    row = covering(rows, day)
    dc_mw = float(row.dc_capacity_mw)
    return LayoutInService(
        slice(0, hour_count),
        tuple(
            ArrayInService(array, np.full(hour_count, dc_mw * array.dc_share, dtype=np.float64))
            for array in arrays
        ),
    )


def _member_day_is_usable(
    call: RecordedCall,
    rows: Sequence[Row],
    day: date,
    starts: tuple[datetime, ...],
    measured_indices: tuple[int, ...],
    weather_hours: tuple[WeatherHour, ...],
) -> bool:
    weather = _hourly_weather(starts, weather_hours)
    layout = _layout_for_day(rows, day, len(starts))
    power = chain.hourly_chain(call.site.plant.site, (layout,), weather).power_mw
    eligible = sum(
        1
        for index in measured_indices
        if bool(np.isfinite(power[index]).all()) and float(power[index].mean()) > 0.0
    )
    return eligible >= MIN_DAY_HOURS


def latest_usable_production_day(  # noqa: C901
    issue: MethodIssue,
    *,
    version: MethodIssueVersion | None = None,
    rows: Sequence[Row],
    cache: LatestProductionCache | None = None,
) -> date | None:
    """Derive the last plant-local day that contributed a usable measured value to the level of
    the displayed issue or version, using only its recorded inputs and diagnostics."""
    stored = version.inputs if version is not None else issue.inputs
    if not isinstance(stored, Mapping) or not _REQUIRED_INPUT_KEYS.issubset(stored):
        return None
    diagnostics = version.diagnostics if version is not None else issue.diagnostics
    used = _used_members(diagnostics)
    if not used:
        return None
    call = recorded_call(
        issue,
        capacity=version.capacity if version is not None else None,
        stored=stored,
    )
    if not call.weather_ids:
        return None
    zone = call.site.plant.timezone
    window = call.window_from(rows)
    live_days = horizons(call.site.slot, zone)
    target_days = live_days if call.target_days is None else call.target_days
    if version is not None:
        max_meter_end, _ = local_day_bounds(min(target_days), zone)
        window = replace(window, end=min(window.end, max_meter_end))
    if window.end <= window.start:
        return None
    history_end = min(target_days[0], live_days[0])
    first_day = local_day(window.start, zone)
    cutoff_day = min(
        call.read_through or issue.target_date - timedelta(days=METER_LAG_DAYS),
        local_day(window.end - timedelta(seconds=1), zone),
        history_end - timedelta(days=1),
    )
    if cutoff_day < first_day:
        return None
    memo = LatestProductionCache() if cache is None else cache
    meter_revisions = _meter_incident_revision_ids(issue, version, call)
    site = call.site.plant.site
    for win_first, win_last in _day_windows(first_day, cutoff_day):
        day_cache = _meter_hours_in_window(
            issue,
            call,
            window.start,
            window.end,
            window.cutoff,
            meter_revisions,
            zone,
            win_first,
            win_last,
            memo,
        )
        eligible_days: list[
            tuple[date, tuple[datetime, ...], frozenset[datetime], frozenset[datetime]]
        ] = []
        span_days = (win_last - win_first).days + 1
        for offset in range(span_days):
            day = win_last - timedelta(days=offset)
            hours = day_cache[day]
            if len(hours) < MIN_DAY_HOURS:
                continue
            starts = hours_on(day, zone)
            daylight = daylight_starts(site, starts)
            measured_daylight = daylight & hours
            if len(measured_daylight) >= MIN_DAY_HOURS:
                eligible_days.append((day, starts, daylight, measured_daylight))
        if not eligible_days:
            continue
        needed_hours = _needed_weather_hours(eligible_days, used, call.site.slot, live_days[0])
        coverage = _weather_coverage_for_hours(call, used, needed_hours, memo)
        for day, starts, daylight, measured_daylight in eligible_days:
            measured_indices = tuple(
                index for index, start in enumerate(starts) if start in measured_daylight
            )
            # Filter members by RunSummary bitmasks first, then load HostedRun rows for survivors.
            survivors: list[tuple[str, tuple[RunSummary, ...]]] = []
            run_ids: list[int] = []
            for member in used:
                kind, selected = _member_day_runs(
                    coverage,
                    member,
                    day,
                    call.site.slot,
                    live_days[0],
                    starts,
                    daylight,
                )
                if not selected:
                    continue
                usable_count = sum(
                    1 for start in measured_daylight if any(run.usable(start) for run in selected)
                )
                if usable_count < MIN_DAY_HOURS:
                    continue
                survivors.append((kind, selected))
                run_ids.extend(run.id for run in selected)
            if not survivors:
                continue
            runs = _stored_runs(run_ids, memo)
            for kind, selected in survivors:
                weather_hours = _day_weather_hours(kind, selected, starts, runs)
                if _member_day_is_usable(call, rows, day, starts, measured_indices, weather_hours):
                    return day
    return None
