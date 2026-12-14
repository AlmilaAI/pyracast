from bisect import bisect_right
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, time, timedelta
from itertools import groupby
from typing import cast
from zoneinfo import ZoneInfo

import numpy as np
import numpy.typing as npt

from .analog import AnalogDay, analog_day, reference_boundary_mw
from .blend import MIN_MEMBERS, blend_members
from .chain import ArrayInService, LayoutInService
from .contract import (
    BoolArray,
    ChainMatrices,
    DatedLayout,
    DayDiagnostics,
    DayForecast,
    DayStages,
    FloatArray,
    HourForecast,
    Member,
    MethodInput,
    TimeArray,
)
from .levels import METER_LAG_DAYS, fit_levels, level_gate_counts

EMPTY_STAGES = DayStages((), (), (), (), (), (), ())


@dataclass(frozen=True)
class World:
    days: tuple[date, ...]
    starts: TimeArray
    day_index: npt.NDArray[np.intp]
    daylight: BoolArray
    mid_elevation: FloatArray
    dc_mw: FloatArray
    cap_mw: FloatArray
    meter_mwh: FloatArray
    runs: Mapping[tuple[Member, date], datetime | None]


def _utc_second(instant: datetime) -> np.datetime64:
    return np.datetime64(instant.astimezone(UTC).replace(tzinfo=None), "s")


def _world_days(inputs: MethodInput, zone: ZoneInfo) -> tuple[date, ...]:
    first = min(
        inputs.target_days[0],
        min((run.day for run in inputs.history), default=inputs.target_days[0]),
        min(
            (hour.start.astimezone(zone).date() for hour in inputs.meter),
            default=inputs.target_days[0],
        ),
    )
    return tuple(
        first + timedelta(days=offset)
        for offset in range((inputs.target_days[-1] - first).days + 1)
    )


def _day_start(day: date, zone: ZoneInfo) -> np.datetime64:
    return _utc_second(datetime.combine(day, time.min, zone))


def _hours(first: date, last: date, zone: ZoneInfo) -> TimeArray:
    return np.arange(
        _day_start(first, zone),
        _day_start(last + timedelta(days=1), zone),
        np.timedelta64(1, "h"),
        dtype="datetime64[s]",
    )


def in_force_on(first_days: Sequence[date], day: date) -> int:
    return bisect_right(first_days, day) - 1


def world_hours(inputs: MethodInput) -> TimeArray:
    zone = ZoneInfo(inputs.plant.timezone)
    days = _world_days(inputs, zone)
    return _hours(days[0], days[-1], zone)


def build_world(inputs: MethodInput, daylight: BoolArray, mid_elevation: FloatArray) -> World:
    zone = ZoneInfo(inputs.plant.timezone)
    days = _world_days(inputs, zone)
    starts = _hours(days[0], days[-1], zone)
    day_index = np.searchsorted(
        np.array([_day_start(day, zone) for day in days[1:]], dtype="datetime64[s]"),
        starts,
        side="right",
    )
    facts = inputs.plant.facts_by_date
    changes = tuple(fact.first_day for fact in facts)
    by_day = [facts[in_force_on(changes, day)] for day in days]
    meter = np.full(len(starts), np.nan)
    meter_starts = np.array(
        [_utc_second(hour.start) for hour in inputs.meter], dtype="datetime64[s]"
    )
    meter[starts.searchsorted(meter_starts)] = [hour.energy_mwh for hour in inputs.meter]
    return World(
        days,
        starts,
        day_index,
        daylight,
        mid_elevation,
        np.array([fact.dc_mw for fact in by_day], dtype=np.float64)[day_index],
        np.array([fact.export_limit_mw for fact in by_day], dtype=np.float64)[day_index],
        meter,
        {(run.member, run.day): run.initialised_at for run in inputs.runs},
    )


def layouts_in_service(world: World, layouts: Sequence[DatedLayout]) -> tuple[LayoutInService, ...]:
    first_days = [layout.first_day for layout in layouts]
    in_force = [in_force_on(first_days, day) for day in world.days]
    spans = []
    for index, group in groupby(range(len(world.days)), key=in_force.__getitem__):
        day_indices = list(group)
        start, stop = np.searchsorted(world.day_index, (day_indices[0], day_indices[-1] + 1))
        if start == stop:
            continue
        hours = slice(int(start), int(stop))
        arrays = tuple(
            ArrayInService(array, world.dc_mw[hours] * array.dc_share)
            for array in layouts[index].arrays
        )
        spans.append(LayoutInService(hours, arrays))
    return tuple(spans)


def _day_hours(
    starts: TimeArray, daylight: BoolArray, hard: FloatArray, analog: AnalogDay
) -> tuple[HourForecast, ...]:
    hours = []
    for start, sun_up, blend, p50, usable in zip(
        starts, daylight, hard, analog.p50_mw, analog.usable, strict=True
    ):
        instant = cast(datetime, start.item()).replace(tzinfo=UTC)
        if not sun_up:
            hours.append(HourForecast(instant, 0.0, "blend"))
        elif np.isfinite(p50):
            hours.append(HourForecast(instant, float(p50), "analog" if usable else "low_sun"))
        elif np.isfinite(blend):
            hours.append(HourForecast(instant, float(blend), "blend"))
        else:
            hours.append(HourForecast(instant, None, "missing"))
    return tuple(hours)


def _finite_hour_values(values: FloatArray) -> tuple[float | None, ...]:
    return tuple(float(value) if np.isfinite(value) else None for value in values)


def _stages(
    world: World,
    chains: Mapping[Member, ChainMatrices],
    used: tuple[Member, ...],
    target: BoolArray,
    hard: FloatArray,
    analog: AnalogDay,
) -> DayStages:
    target_chains = {
        member: ChainMatrices(chains[member].power_mw[target], chains[member].clear_mw[target])
        for member in used
    }
    unity = blend_members(
        target_chains,
        dict.fromkeys(used, np.ones(len(world.days))),
        world.day_index[target],
        world.cap_mw[target],
    )
    low_sun = ~analog.usable & np.isfinite(analog.p50_mw)
    corrected = np.where(low_sun, analog.low_sun_corrected_mw, np.nan)
    floored = np.maximum(corrected, 0.0)
    corrected[analog.usable] = analog.corrected_substeps_mw.mean(axis=1)
    floored[analog.usable] = np.maximum(analog.corrected_substeps_mw, 0.0).mean(axis=1)
    return DayStages(
        daylight=tuple(map(bool, world.daylight[target])),
        unity_mw=_finite_hour_values(unity.hard_mw),
        blend_mw=_finite_hour_values(hard),
        pooled_mw=_finite_hour_values(analog.pooled_mw[target]),
        uncapped_mw=_finite_hour_values(analog.uncapped_mw[target]),
        corrected_mw=_finite_hour_values(corrected),
        floored_mw=_finite_hour_values(floored),
    )


def issue_day(
    world: World,
    chains: Mapping[Member, ChainMatrices],
    day: date,
    *,
    minimum_reference_mw: float | None = None,
) -> DayForecast:
    day_index = world.days.index(day)
    target = world.day_index == day_index
    meter = np.where(world.day_index <= day_index - METER_LAG_DAYS, world.meter_mwh, np.nan)
    meter_days = len(np.unique(world.day_index[np.isfinite(meter)]))
    present = tuple(member for member in Member if (member, day) in world.runs)
    levels = {}
    for member in present:
        fitted = fit_levels(world, chains[member].power_mw, meter)
        if np.isfinite(fitted[day_index]):
            levels[member] = fitted

    used = tuple(levels)
    diagnostics = DayDiagnostics(
        {member: float(levels[member][day_index]) for member in used},
        {member: world.runs[member, day] for member in used},
        None,
        0,
        meter_days,
    )
    if len(present) < MIN_MEMBERS:
        return DayForecast(day, "too_few_members", used, (), diagnostics, EMPTY_STAGES)

    def history_diagnostics() -> DayDiagnostics:
        counts = tuple(
            level_gate_counts(world, chains[member].power_mw, meter, day_index - METER_LAG_DAYS)
            for member in present
        )
        return replace(diagnostics, member_meter_counts=counts)

    if len(used) < MIN_MEMBERS:
        return DayForecast(
            day, "short_meter_history", used, (), history_diagnostics(), EMPTY_STAGES
        )

    blend = blend_members(chains, levels, world.day_index, world.cap_mw)
    boundary = (
        reference_boundary_mw(float(world.cap_mw[target][0]))
        if minimum_reference_mw is None
        else minimum_reference_mw
    )
    analog = analog_day(world, blend, target, meter, minimum_reference_mw=boundary)
    daylight = world.daylight[target]
    hard = blend.hard_mw[target]
    finite_daylight = hard[daylight & np.isfinite(hard)]
    diagnostics = replace(
        diagnostics,
        blend_mwh=float(finite_daylight.sum()) if len(finite_daylight) else None,
        analog_history_hours=analog.history_hours,
    )
    if not analog.ready:
        return DayForecast(
            day, "short_analog_history", used, (), history_diagnostics(), EMPTY_STAGES
        )
    hours = _day_hours(world.starts[target], daylight, hard, analog)
    if any(hour.power_mw is None for hour in hours):
        return DayForecast(day, "missing_hours", used, hours, diagnostics, None)
    try:
        stages = _stages(world, chains, used, target, hard, analog)
    except Exception as error:
        return DayForecast(day, "issued", used, hours, diagnostics, None, stages_error=error)
    return DayForecast(day, "issued", used, hours, diagnostics, stages)
