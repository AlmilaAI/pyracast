from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime, timedelta

import numpy as np

from pyracast.forecast_method import chain
from pyracast.forecast_method.chain import ArrayInService, LayoutInService
from pyracast.forecast_method.contract import HourlyWeather, Member, WeatherHour
from pyracast.forecast_method.levels import METER_LAG_DAYS, MIN_DAY_HOURS
from pyracast.forecast_method.method import OPEN_BLEND_V2_TRACKER
from pyracast.forecast_method.open_blend import in_force_on
from pyracast.forecast_method.weather_selection import RunSummary, daylight_starts, hours_on
from pyracast.hosted_weather.models import HostedRun
from pyracast.irradiance import local_day_bounds
from pyracast.method_forecasts.assemble import (
    CoverageIndex,
    StoredWeather,
    horizons,
    weather_hours_on,
)
from pyracast.method_forecasts.gate import history_candidates, target_candidates
from pyracast.method_forecasts.inputs import (
    RecordedCall,
    has_complete_pre_exclusion_meter_pin,
    meter_window,
    original_stop_revision_ids,
    read_weather,
    recorded_call,
    visible_weather_snapshot,
)
from pyracast.plants.capacity import Row, covering, local_day
from pyracast.plants.layout import dated_layouts_if_computable
from pyracast.plants.measurements import (
    Measurement,
    meter_configurations_at,
    select_configuration_meter,
)
from pyracast.plants.models import MethodIssue, MethodIssueVersion

_REQUIRED_INPUT_KEYS = frozenset({"site", "as_of", "weather_ids", "meter_snapshot_ids"})

type _MeterCacheKey = tuple[
    int,
    datetime,
    datetime,
    datetime,
    str | None,
    tuple[int, ...],
    int | None,
    tuple[int, ...] | None,
    tuple[int, ...] | None,
    str,
    str,
]
type _WeatherSummaryKey = tuple[float, float, str, datetime, tuple[int, ...]]


@dataclass
class LatestProductionCache:
    """Per-request memoization shared across days of one plant read (for example PlantDaysView)."""

    meter_by_day: dict[_MeterCacheKey, dict[date, frozenset[datetime]]] = field(
        default_factory=dict
    )
    weather_coverage: dict[_WeatherSummaryKey, CoverageIndex] = field(default_factory=dict)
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
    revisions = (
        call.incident_revision_ids
        if call.incident_revision_ids is not None
        else list(version.incident_revision_ids)
    )
    if not has_complete_pre_exclusion_meter_pin(issue):
        return sorted({*revisions, *original_stop_revision_ids(issue, recorded_call(issue))})
    return revisions


def _meter_hours_by_day(
    issue: MethodIssue,
    call: RecordedCall,
    start: datetime,
    end: datetime,
    cutoff: datetime,
    meter_revision_ids: list[int] | None,
    zone: str,
    cache: LatestProductionCache,
) -> dict[date, frozenset[datetime]]:
    key: _MeterCacheKey = (
        issue.plant_id,
        start,
        end,
        cutoff,
        call.site.measurement_basis,
        tuple(call.snapshot_ids),
        call.meter_evidence_id_cutoff,
        tuple(call.meter_withdrawal_ids) if call.meter_withdrawal_ids is not None else None,
        tuple(meter_revision_ids) if meter_revision_ids is not None else None,
        call.meter_policy.value,
        call.measurement_selection_policy,
    )
    if key in cache.meter_by_day:
        return cache.meter_by_day[key]
    configurations = meter_configurations_at(
        issue.plant, cutoff, evidence_id_cutoff=call.meter_evidence_id_cutoff
    )
    rows: list[Measurement]
    rows, _ = select_configuration_meter(
        configurations,
        start,
        end,
        cutoff,
        measurement_basis=call.site.measurement_basis,
        snapshot_ids=call.snapshot_ids,
        evidence_id_cutoff=call.meter_evidence_id_cutoff,
        meter_withdrawal_ids=call.meter_withdrawal_ids,
        incident_revision_ids=meter_revision_ids,
        meter_policy=call.meter_policy,
        policy=call.measurement_selection_policy,
    )
    grouped: defaultdict[date, set[datetime]] = defaultdict(set)
    for row in rows:
        utc_start = row.starts_at.astimezone(UTC)
        grouped[local_day(utc_start, zone)].add(utc_start)
    result = {day: frozenset(hours) for day, hours in grouped.items()}
    cache.meter_by_day[key] = result
    return result


def _weather_coverage(call: RecordedCall, cache: LatestProductionCache) -> CoverageIndex:
    point = call.site.point
    key: _WeatherSummaryKey = (
        point.latitude,
        point.longitude,
        call.site.mode.value,
        call.as_of,
        tuple(call.weather_ids),
    )
    if key in cache.weather_coverage:
        return cache.weather_coverage[key]
    snapshot = visible_weather_snapshot(call.site, as_of=call.as_of, weather_ids=call.weather_ids)
    coverage = CoverageIndex(row for row in snapshot if row.available_at <= call.as_of)
    cache.weather_coverage[key] = coverage
    return coverage


def _stored_runs(ids: Sequence[int], cache: LatestProductionCache) -> dict[int, StoredWeather]:
    missing = [pk for pk in dict.fromkeys(ids) if pk not in cache.weather_runs]
    if missing:
        queryset = (
            HostedRun.objects.filter(pk__in=missing).select_related("availability").defer("request")
        )
        for row in queryset:
            stored = read_weather(row)
            cache.weather_runs[stored.id] = stored
    return {pk: cache.weather_runs[pk] for pk in ids if pk in cache.weather_runs}


def _member_day_runs(
    coverage: CoverageIndex,
    member: Member,
    day: date,
    slot: datetime,
    lead_day: date,
    history_end: date,
    starts: tuple[datetime, ...],
    daylight: frozenset[datetime],
) -> tuple[str, tuple[RunSummary, ...]]:
    if day < history_end:
        candidates = history_candidates(member, slot, day, lead_day)
        named = next(coverage.complete(member, candidates, daylight), None)
        if named is not None:
            return "single_run", (named,)
        return "fixed_24h", tuple(coverage.overlapping(member, starts))
    candidates = target_candidates(member, slot, day).ordered
    named = next(coverage.complete(member, candidates, daylight), None)
    return ("single_run", (named,)) if named is not None else ("single_run", ())


def _day_weather_hours(
    kind: str,
    selected: tuple[RunSummary, ...],
    starts: tuple[datetime, ...],
    runs: Mapping[int, StoredWeather],
) -> tuple[WeatherHour, ...]:
    if kind == "single_run":
        return weather_hours_on(runs[selected[0].id], starts)
    held: dict[datetime, WeatherHour] = {}
    for summary in selected:
        held.update((hour.start, hour) for hour in runs[summary.id].hours)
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
    layouts = dated_layouts_if_computable(rows)
    first_days = [layout.first_day for layout in layouts]
    index = in_force_on(first_days, day) if layouts else -1
    arrays = (
        layouts[index].arrays if index >= 0 and layouts[index].arrays else (OPEN_BLEND_V2_TRACKER,)
    )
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


def latest_usable_production_day(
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
    window = meter_window(call.site, call.meter_known_by, rows=rows)
    live_days = horizons(call.site.slot, zone)
    target_days = live_days if call.target_days is None else call.target_days
    if version is not None:
        max_meter_end, _ = local_day_bounds(min(target_days), zone)
        window = replace(window, end=min(window.end, max_meter_end))
    if window.end <= window.start:
        return None
    first_day = local_day(window.start, zone)
    cutoff_day = min(
        issue.target_date - timedelta(days=METER_LAG_DAYS),
        local_day(window.end - timedelta(seconds=1), zone),
    )
    if cutoff_day < first_day:
        return None
    _, cutoff_end = local_day_bounds(cutoff_day, zone)
    effective_end = min(window.end, cutoff_end)
    memo = LatestProductionCache() if cache is None else cache
    meter_revisions = _meter_incident_revision_ids(issue, version, call)
    meter_by_day = _meter_hours_by_day(
        issue,
        call,
        window.start,
        effective_end,
        window.cutoff,
        meter_revisions,
        zone,
        memo,
    )
    history_end = min(target_days[0], live_days[0])
    target_set = frozenset(target_days)
    candidate_days = sorted(
        (
            day
            for day, hours in meter_by_day.items()
            if first_day <= day <= cutoff_day
            and len(hours) >= MIN_DAY_HOURS
            and (day < history_end or day in target_set)
        ),
        reverse=True,
    )
    if not candidate_days:
        return None
    coverage = _weather_coverage(call, memo)
    site = call.site.plant.site
    for day in candidate_days:
        starts = hours_on(day, zone)
        daylight = daylight_starts(site, starts)
        measured_daylight = daylight & meter_by_day[day]
        if len(measured_daylight) < MIN_DAY_HOURS:
            continue
        measured_indices = tuple(
            index for index, start in enumerate(starts) if start in measured_daylight
        )
        # Filter members by RunSummary bitmasks first, then load HostedRun rows only for survivors.
        survivors: list[tuple[str, tuple[RunSummary, ...]]] = []
        run_ids: list[int] = []
        for member in used:
            kind, selected = _member_day_runs(
                coverage,
                member,
                day,
                call.site.slot,
                live_days[0],
                history_end,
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
            if not all(run.id in runs for run in selected):
                continue
            weather_hours = _day_weather_hours(kind, selected, starts, runs)
            if _member_day_is_usable(call, rows, day, starts, measured_indices, weather_hours):
                return day
    return None
