from collections.abc import Callable, Mapping
from dataclasses import replace
from datetime import UTC, date, datetime, time, timedelta
from itertools import pairwise
from math import isfinite
from types import MappingProxyType
from typing import cast
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import numpy as np

from . import chain, sun
from .contract import (
    DatedFacts,
    HourlyWeather,
    Member,
    MemberRun,
    MeterHour,
    MethodInput,
    MethodOutput,
    TimeArray,
    TrackerParams,
)
from .open_blend import _world_days, build_world, issue_day, world_hours

_VERSION = "open-blend-v2"
_HOUR = timedelta(hours=1)
_DAY = timedelta(days=1)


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
    starts = {}
    for day in (*days, days[-1] + _DAY):
        midnight = datetime.combine(day, time.min, zone)
        _require_whole_hour_offset(midnight)
        starts[day] = midnight.astimezone(UTC)
    return replace(
        inputs,
        runs=_validated_runs(inputs.runs, starts),
        history=_validated_runs(inputs.history, starts),
    ), starts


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


def open_blend_v2(inputs: MethodInput) -> MethodOutput:
    inputs, day_starts = _validated_inputs(inputs)
    site = inputs.plant.site
    hours = world_hours(inputs)
    world = build_world(
        inputs, sun.daylight_hours(site, hours), sun.hour_mid_elevation(site, hours)
    )
    by_member: dict[Member, list[MemberRun]] = {run.member: [] for run in inputs.runs}
    for run in (*inputs.history, *inputs.runs):
        if run.member in by_member:
            by_member[run.member].append(run)
    tracker = TrackerParams()
    chains = {
        member: chain.hourly_chain(
            site, tracker, _member_weather(hours, runs, day_starts), world.dc_mw
        )
        for member, runs in by_member.items()
    }
    return MethodOutput(
        _VERSION, tuple(issue_day(world, chains, day) for day in inputs.target_days)
    )


VERSIONS: Mapping[str, Callable[[MethodInput], MethodOutput]] = MappingProxyType(
    {_VERSION: open_blend_v2}
)


def forecast(version: str, inputs: MethodInput) -> MethodOutput:
    method = VERSIONS.get(version)
    if method is None:
        raise ValueError(f"Unknown forecast version: {version}")
    return method(inputs)
