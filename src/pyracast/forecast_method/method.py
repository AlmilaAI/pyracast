from collections.abc import Callable, Mapping, Sequence
from dataclasses import replace
from datetime import UTC, date, datetime, time, timedelta
from itertools import pairwise
from math import fsum, isfinite
from types import MappingProxyType
from typing import cast
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import numpy as np

from . import chain, sun
from .analog import LEGACY_MIN_REFERENCE_MW
from .contract import (
    DatedFacts,
    DatedLayout,
    FixedMount,
    HourlyWeather,
    Member,
    MemberRun,
    MeterHour,
    MethodInput,
    MethodOutput,
    PanelArray,
    SingleAxisMount,
    TimeArray,
)
from .open_blend import (
    _world_days,
    build_world,
    in_force_on,
    issue_day,
    layouts_in_service,
    world_hours,
)

OPEN_BLEND_V2 = "open-blend-v2"
OPEN_BLEND_V3 = "open-blend-v3"
OPEN_BLEND_V4 = "open-blend-v4"
_HOUR = timedelta(hours=1)
_DAY = timedelta(days=1)
_SHARE_SUM_TOLERANCE = 1e-9

# The geometry every plant was assumed to have before arrays could be declared.
OPEN_BLEND_V2_MOUNT = SingleAxisMount(axis_azimuth=180.0, gcr=0.45, max_angle=55.0, backtrack=True)
OPEN_BLEND_V2_TRACKER = PanelArray(
    1.0,
    OPEN_BLEND_V2_MOUNT,
    gamma_pdc=-0.0035,
    u_c=29.0,
    u_v=0.0,
)


def _utc(instant: datetime, label: str) -> datetime:
    if instant.utcoffset() is None:
        raise ValueError(f"{label} must be timezone-aware")
    return instant.astimezone(UTC)


def _require_whole_hour_offset(local: datetime) -> None:
    if cast(timedelta, local.utcoffset()) % _HOUR:
        raise ValueError("Plant timezone must use whole-hour UTC offsets")


def _validated_meter(meter: tuple[MeterHour, ...], slot: datetime) -> tuple[MeterHour, ...]:
    by_start: dict[datetime, MeterHour] = {}
    for hour in meter:
        start = _utc(hour.start, "Meter hour")
        if start.minute or start.second or start.microsecond:
            raise ValueError("Meter hour must start on a whole UTC hour")
        if slot - start < _HOUR:
            raise ValueError("Meter hour ends after the slot")
        if start in by_start:
            raise ValueError("Duplicate meter hour")
        if not isfinite(hour.energy_mwh) or hour.energy_mwh < 0:
            raise ValueError("Meter energy must be finite and non-negative")
        by_start[start] = MeterHour(start, hour.energy_mwh)
    return tuple(by_start[start] for start in sorted(by_start))


def _validate_facts(facts: tuple[DatedFacts, ...], first_day: date) -> None:
    if any(left.first_day >= right.first_day for left, right in pairwise(facts)):
        raise ValueError("Dated facts must be strictly increasing")
    if not facts or facts[0].first_day > first_day:
        raise ValueError("Dated facts must cover the first world day")
    for fact in facts:
        if not all(isfinite(value) and value > 0 for value in (fact.dc_mw, fact.export_limit_mw)):
            raise ValueError("Capacities must be finite and positive")


def _validate_azimuth(azimuth: float) -> None:
    if not 0 <= azimuth < 360:
        raise ValueError("Azimuth must be at least 0 and below 360 degrees")


def _validate_mount(mount: object) -> None:
    match mount:
        case FixedMount():
            if not 0 <= mount.tilt <= 90:
                raise ValueError("Tilt must be between 0 and 90 degrees")
            _validate_azimuth(mount.azimuth)
        case SingleAxisMount():
            _validate_azimuth(mount.axis_azimuth)
            if not 0 < mount.gcr <= 1:
                raise ValueError("Ground coverage ratio must be above 0 and at most 1")
            if not 0 < mount.max_angle <= 90:
                raise ValueError("Rotation limit must be above 0 and at most 90 degrees")
            if not isinstance(mount.backtrack, bool):
                raise ValueError("Backtracking must be true or false")
        case _:
            raise ValueError(f"Unsupported mount: {type(mount).__name__}")


def _validate_array(array: PanelArray) -> None:
    if not 0 < array.dc_share <= 1:
        raise ValueError("DC share must be above 0 and at most 1")
    _validate_mount(array.mount)
    if not isfinite(array.gamma_pdc):
        raise ValueError("Temperature coefficient must be finite")
    if not (isfinite(array.u_c) and array.u_c > 0):
        raise ValueError("Constant heat loss must be finite and positive")
    if not (isfinite(array.u_v) and array.u_v >= 0):
        raise ValueError("Wind heat loss must be finite and non-negative")


def _validate_layouts(layouts: tuple[DatedLayout, ...], first_day: date) -> None:
    if any(left.first_day >= right.first_day for left, right in pairwise(layouts)):
        raise ValueError("Dated layouts must be strictly increasing")
    if not layouts or layouts[0].first_day > first_day:
        raise ValueError("Dated layouts must cover the first world day")
    for layout in layouts:
        if not layout.arrays:
            raise ValueError("A dated layout must have at least one array")
        for array in layout.arrays:
            _validate_array(array)
        if abs(fsum(array.dc_share for array in layout.arrays) - 1) > _SHARE_SUM_TOLERANCE:
            raise ValueError("The DC shares of a layout must sum to 1")


def _validate_wind(runs: tuple[MemberRun, ...], layouts: tuple[DatedLayout, ...]) -> None:
    first_days = [layout.first_day for layout in layouts]
    for run in runs:
        layout = layouts[in_force_on(first_days, run.day)]
        if any(array.u_v > 0 for array in layout.arrays) and any(
            hour.wind_speed_ms is not None and hour.wind_speed_ms < 0 for hour in run.hours
        ):
            raise ValueError("Wind speed must not be negative")


def _validate_run(run: MemberRun, start: datetime, stop: datetime) -> MemberRun:
    initialised_at = (
        None if run.initialised_at is None else _utc(run.initialised_at, "Run initialisation")
    )
    if len(run.hours) != (stop - start) // _HOUR:
        raise ValueError("Run hours must match the local day")
    for offset, hour in enumerate(run.hours):
        if _utc(hour.start, "Weather hour") != start + offset * _HOUR:
            raise ValueError("Run hours must match the local day")
        if any(
            value is not None and not isfinite(value)
            for value in (hour.ghi_wm2, hour.dni_wm2, hour.dhi_wm2)
        ):
            raise ValueError("Radiation must be finite")
        if any(
            value is not None and not isfinite(value)
            for value in (hour.temperature_c, hour.wind_speed_ms)
        ):
            raise ValueError("Temperature and wind must be finite")
    return replace(run, initialised_at=initialised_at)


def _validated_runs(
    runs: tuple[MemberRun, ...], starts: Mapping[date, datetime]
) -> tuple[MemberRun, ...]:
    by_day: dict[tuple[Member, date], MemberRun] = {}
    for run in runs:
        key = (run.member, run.day)
        if key in by_day:
            raise ValueError("Duplicate member run for a local day")
        by_day[key] = _validate_run(run, starts[run.day], starts[run.day + _DAY])
    return tuple(by_day[key] for key in sorted(by_day))


def _validated_inputs(inputs: MethodInput) -> tuple[MethodInput, dict[date, datetime]]:
    try:
        zone = ZoneInfo(inputs.plant.timezone)
    except (ValueError, ZoneInfoNotFoundError) as exc:
        raise ValueError("Unknown plant timezone") from exc
    slot = _utc(inputs.slot_at, "Slot")
    local_slot = slot.astimezone(zone)
    _require_whole_hour_offset(local_slot)
    targets = inputs.target_days
    if not targets or any(left >= right for left, right in pairwise(targets)):
        raise ValueError("Target days must be non-empty and strictly increasing")
    if targets[0] < local_slot.date():
        raise ValueError("Target days must not precede the local slot date")
    if any(run.day not in targets for run in inputs.runs):
        raise ValueError("Run must belong to a target day")
    if any(run.day >= targets[0] for run in inputs.history):
        raise ValueError("History must precede the first target day")

    inputs = replace(inputs, slot_at=slot, meter=_validated_meter(inputs.meter, slot))
    days = _world_days(inputs, zone)
    _validate_facts(inputs.plant.facts_by_date, days[0])
    _validate_layouts(inputs.plant.layouts_by_date, days[0])
    starts = {}
    for day in (*days, days[-1] + _DAY):
        midnight = datetime.combine(day, time.min, zone)
        _require_whole_hour_offset(midnight)
        starts[day] = midnight.astimezone(UTC)
    runs = _validated_runs(inputs.runs, starts)
    history = _validated_runs(inputs.history, starts)
    _validate_wind((*history, *runs), inputs.plant.layouts_by_date)
    return replace(inputs, runs=runs, history=history), starts


def _member_weather(
    starts: TimeArray, runs: list[MemberRun], day_starts: Mapping[date, datetime]
) -> HourlyWeather:
    values = np.full((5, len(starts)), np.nan)
    for run in runs:
        midnight = np.datetime64(day_starts[run.day].replace(tzinfo=None), "s")
        first = starts.searchsorted(midnight)
        rows = np.asarray(
            [
                (hour.ghi_wm2, hour.dni_wm2, hour.dhi_wm2, hour.temperature_c, hour.wind_speed_ms)
                for hour in run.hours
            ],
            dtype=np.float64,
        )
        values[:, first : first + len(rows)] = rows.reshape(-1, 5).T
    ghi, dni, dhi, temperature, wind = values
    return HourlyWeather(starts, ghi, dni, dhi, temperature, wind)


def _open_blend(
    version: str, inputs: MethodInput, *, minimum_reference_mw: float | None = None
) -> MethodOutput:
    inputs, day_starts = _validated_inputs(inputs)
    site = inputs.plant.site
    hours = world_hours(inputs)
    world = build_world(
        inputs, sun.daylight_hours(site, hours), sun.hour_mid_elevation(site, hours)
    )
    layouts = layouts_in_service(world, inputs.plant.layouts_by_date)
    by_member: dict[Member, list[MemberRun]] = {run.member: [] for run in inputs.runs}
    for run in (*inputs.history, *inputs.runs):
        if run.member in by_member:
            by_member[run.member].append(run)
    chains = {
        member: chain.hourly_chain(site, layouts, _member_weather(hours, runs, day_starts))
        for member, runs in by_member.items()
    }
    days = tuple(
        issue_day(world, chains, day, minimum_reference_mw=minimum_reference_mw)
        for day in inputs.target_days
    )
    return MethodOutput(version, days)


def open_blend_v2(inputs: MethodInput) -> MethodOutput:
    if any(layout.arrays != (OPEN_BLEND_V2_TRACKER,) for layout in inputs.plant.layouts_by_date):
        raise ValueError(f"{OPEN_BLEND_V2} computes only its single-axis tracker")
    return _open_blend(OPEN_BLEND_V2, inputs, minimum_reference_mw=LEGACY_MIN_REFERENCE_MW)


def open_blend_v3(inputs: MethodInput) -> MethodOutput:
    return _open_blend(OPEN_BLEND_V3, inputs, minimum_reference_mw=LEGACY_MIN_REFERENCE_MW)


def open_blend_v4(inputs: MethodInput) -> MethodOutput:
    return _open_blend(OPEN_BLEND_V4, inputs)


VERSIONS: Mapping[str, Callable[[MethodInput], MethodOutput]] = MappingProxyType(
    {
        OPEN_BLEND_V2: open_blend_v2,
        OPEN_BLEND_V3: open_blend_v3,
        OPEN_BLEND_V4: open_blend_v4,
    }
)


def choose_version(layouts: Sequence[DatedLayout]) -> str:
    return OPEN_BLEND_V4


def forecast(version: str, inputs: MethodInput) -> MethodOutput:
    method = VERSIONS.get(version)
    if method is None:
        raise ValueError(f"Unknown forecast version: {version}")
    return method(inputs)
