from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from math import isclose, isfinite
from typing import cast
from zoneinfo import ZoneInfo

from pyracast.incidents.capacity_timeline import (
    CapacityInService,
    CapacityInServiceError,
)
from pyracast.incidents.models import OutageEffect, PlantIncident
from pyracast.incidents.operations import partial_outage
from pyracast.incidents.stop_readings import hours_in_daylight, meters_only_panels
from pyracast.local_time import local_day_bounds
from pyracast.plants.capacity import Row, capacity_rows, current_capacity, in_force
from pyracast.plants.measurements import Measurement, select_production_measurements
from pyracast.plants.models import MeasurementBasis, Plant, PlantConfiguration
from pyracast.plants.production import slot_value
from pyracast.shared_correction.part_out import PartInService

_HOUR = timedelta(hours=1)
# Real outdoor AC peak of panels stays below STC nameplate (44-plant check, Jan 2025-Mar 2026).
DC_PEAK_FACTOR = 0.90
CONTRADICTION_MULTIPLIER = 1.05
MIN_CONSECUTIVE_HOURS = 2


@dataclass(frozen=True, slots=True)
class ContradictionRun:
    starts_at: datetime
    ends_at: datetime
    peak_mw: float
    remaining_cap_mw: float


@dataclass(frozen=True, slots=True)
class DetectedContradiction:
    starts_at: datetime
    ends_at: datetime
    peak_mw: float
    remaining_cap_mw: float
    recorded_stations_out_count: int | None


def remaining_capacity_mw(
    installed: Row,
    capacity: CapacityInService,
    measurement_basis: str,
) -> float:
    """Maximum sustained AC output (MW) the remaining in-service plant can deliver."""
    bounds = [DC_PEAK_FACTOR * capacity.dc_mw]
    inverter_ac = (
        capacity.inverter_ac_mw if capacity.stations_out else installed.inverter_capacity_mw
    )
    if inverter_ac is not None and isfinite(inverter_ac) and inverter_ac > 0:
        bounds.append(inverter_ac)
    if (
        measurement_basis == MeasurementBasis.NET_EXPORT
        and installed.export_limit_mw is not None
        and isfinite(installed.export_limit_mw)
        and installed.export_limit_mw > 0
    ):
        export_limit = installed.export_limit_mw
        if capacity.stations_out and inverter_ac is None:
            export_limit = cast(PartInService, capacity.part_in_service(export_limit)).limit_mw
        bounds.append(export_limit)
    return min(bounds)


def find_contradicting_run(
    hours: Sequence[tuple[datetime, float | None]],
    remaining_cap_mw: float,
) -> ContradictionRun | None:
    """Longest-peak run of >= 2 consecutive daylight hours exceeding 1.05 * remaining_cap_mw."""
    if not isfinite(remaining_cap_mw) or remaining_cap_mw <= 0:
        return None
    threshold = CONTRADICTION_MULTIPLIER * remaining_cap_mw
    best: ContradictionRun | None = None
    run: list[tuple[datetime, float]] = []

    def commit() -> None:
        nonlocal best
        if len(run) < MIN_CONSECUTIVE_HOURS:
            return
        candidate = ContradictionRun(
            starts_at=run[0][0],
            ends_at=run[-1][0] + _HOUR,
            peak_mw=max(energy for _, energy in run),
            remaining_cap_mw=remaining_cap_mw,
        )
        if best is None or (candidate.peak_mw, candidate.ends_at) > (best.peak_mw, best.ends_at):
            best = candidate

    for starts_at, energy in hours:
        if (
            energy is not None
            and isfinite(energy)
            and energy > threshold
            and not isclose(energy, threshold)
        ):
            if run and starts_at - run[-1][0] != _HOUR:
                commit()
                run = []
            run.append((starts_at, energy))
        else:
            commit()
            run = []
    commit()
    return best


def _hourly_daylight_energy(
    configuration: PlantConfiguration, day: date, rows: list[Measurement]
) -> list[tuple[datetime, float | None]]:
    result: list[tuple[datetime, float | None]] = []
    for start in hours_in_daylight(configuration, day):
        value = slot_value(rows, start, start + _HOUR)
        result.append((start, None if value is None else value["energy_mwh"]))
    return result


def _state_limit(
    day: date,
    installed: Row,
    rows: Sequence[PlantIncident],
    measurement_basis: str,
    whole_cap: float,
) -> tuple[float, int | None] | None:
    in_service = CapacityInService(day, installed, tuple(partial_outage(row) for row in rows))
    if in_service.every_station_out:
        return None
    try:
        cap = remaining_capacity_mw(installed, in_service, measurement_basis)
    except CapacityInServiceError, ValueError:
        return None
    # Where the loss does not lower the limit, its return would not explain the output either.
    if not isfinite(cap) or cap <= 0 or cap >= whole_cap:
        return None
    return cap, len(in_service.stations_out) or None


def _detect_by_hour(
    day: date,
    installed: Row,
    row: PlantIncident,
    open_partials: Sequence[PlantIncident],
    since: datetime,
    hourly: Sequence[tuple[datetime, float | None]],
    measurement_basis: str,
    whole_cap: float,
    limits_cache: dict[tuple[int, ...], tuple[float, int | None] | None],
) -> DetectedContradiction | None:
    best: DetectedContradiction | None = None
    run: list[tuple[datetime, float, float, int | None]] = []

    def commit() -> None:
        nonlocal best
        if len(run) < MIN_CONSECUTIVE_HOURS:
            return
        counts = [count for _, _, _, count in run if count is not None]
        candidate = DetectedContradiction(
            starts_at=run[0][0],
            ends_at=run[-1][0] + _HOUR,
            peak_mw=max(energy for _, energy, _, _ in run),
            remaining_cap_mw=max(cap for _, _, cap, _ in run),
            recorded_stations_out_count=min(counts) if counts else None,
        )
        if best is None or (candidate.peak_mw, candidate.ends_at) > (best.peak_mw, best.ends_at):
            best = candidate

    for starts_at, energy in hourly:
        if starts_at < since or energy is None or not isfinite(energy):
            commit()
            run = []
            continue
        together = (
            [
                item
                for item in open_partials
                if item.effect == OutageEffect.STATIONS_OUT and item.starts_at <= starts_at
            ]
            if row.effect == OutageEffect.STATIONS_OUT
            else [row]
        )
        key = tuple(item.pk for item in together)
        if key not in limits_cache:
            limits_cache[key] = _state_limit(day, installed, together, measurement_basis, whole_cap)
        limit = limits_cache[key]
        if limit is None:
            commit()
            run = []
            continue
        cap, station_count = limit
        threshold = CONTRADICTION_MULTIPLIER * cap
        if energy > threshold and not isclose(energy, threshold):
            if run and starts_at - run[-1][0] != _HOUR:
                commit()
                run = []
            run.append((starts_at, energy, cap, station_count))
        else:
            commit()
            run = []
    commit()
    return best


def detect_partial_contradictions(
    plant: Plant,
    configuration: PlantConfiguration,
    open_partials: Sequence[PlantIncident],
    stated_at: Mapping[int, datetime],
    now: datetime,
) -> dict[int, DetectedContradiction]:
    """First completed day whose readings contradict each open partial loss on `plant`.

    Only daylight hours wholly covered by the record and starting at or after it was last stated
    count: earlier output was already known then.
    """
    zone = ZoneInfo(configuration.timezone)
    today = now.astimezone(zone).date()
    since = {row.pk: max(row.starts_at, stated_at[row.pk]) for row in open_partials}
    first_day = min((moment.astimezone(zone).date() for moment in since.values()), default=today)
    if first_day >= today:
        return {}
    today_start = local_day_bounds(today, zone.key)[0]
    selected = select_production_measurements(
        plant, configuration, local_day_bounds(first_day, zone.key)[0], today_start, now
    ).selection
    readings_by_day: defaultdict[date, list[Measurement]] = defaultdict(list)
    for item in selected.effective:
        if item.quality != "invalid":
            readings_by_day[item.starts_at.astimezone(zone).date()].append(item)
    capacity_history = capacity_rows(current_capacity(plant.pk)) if readings_by_day else ()

    found: dict[int, DetectedContradiction] = {}
    for day in sorted(readings_by_day):
        if len(found) == len(open_partials):
            break
        installed = in_force(capacity_history, day)
        if installed is None or not meters_only_panels(installed):
            continue
        hourly = _hourly_daylight_energy(configuration, day, readings_by_day[day])
        whole_cap = remaining_capacity_mw(
            installed, CapacityInService(day, installed, ()), configuration.measurement_basis
        )
        limits_cache: dict[tuple[int, ...], tuple[float, int | None] | None] = {}
        for row in open_partials:
            if row.pk in found or day < since[row.pk].astimezone(zone).date():
                continue
            detected = _detect_by_hour(
                day,
                installed,
                row,
                open_partials,
                since[row.pk],
                hourly,
                configuration.measurement_basis,
                whole_cap,
                limits_cache,
            )
            if detected is not None:
                found[row.pk] = detected
    return found
