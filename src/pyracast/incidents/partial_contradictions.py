from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from math import isclose, isfinite
from zoneinfo import ZoneInfo

from pyracast.incidents.capacity_timeline import (
    CapacityInService,
    CapacityInServiceError,
    PartialOutage,
)
from pyracast.incidents.models import OutageEffect, PlantIncident
from pyracast.incidents.stop_readings import hours_in_daylight, meters_only_panels
from pyracast.local_time import local_day_bounds
from pyracast.plants.capacity import Row, capacity_rows, current_capacity, in_force
from pyracast.plants.measurements import Measurement, select_production_measurements
from pyracast.plants.models import MeasurementBasis, Plant, PlantConfiguration
from pyracast.plants.production import slot_value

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
        bounds.append(installed.export_limit_mw)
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


def _partial_outage_from_row(row: PlantIncident) -> PartialOutage:
    return PartialOutage(
        starts_at=row.starts_at,
        ends_at=row.ends_at,
        stations=frozenset(row.stations_out),
        panels_mw=row.available_dc_mw,
    )


def _hourly_daylight_energy(
    configuration: PlantConfiguration, day: date, rows: list[Measurement]
) -> list[tuple[datetime, float | None]]:
    result: list[tuple[datetime, float | None]] = []
    for start in hours_in_daylight(configuration, day):
        value = slot_value(rows, start, start + _HOUR)
        result.append((start, None if value is None else value["energy_mwh"]))
    return result


def _detect_station_contradiction(
    day: date,
    installed: Row,
    station_rows: Sequence[PlantIncident],
    hourly: Sequence[tuple[datetime, float | None]],
    measurement_basis: str,
) -> DetectedContradiction | None:
    station_losses = tuple(_partial_outage_from_row(row) for row in station_rows)
    cis = CapacityInService(day, installed, station_losses)
    if cis.every_station_out:
        return None
    try:
        cap = remaining_capacity_mw(installed, cis, measurement_basis)
    except CapacityInServiceError, ValueError:
        return None
    if cap <= 0 or (run := find_contradicting_run(hourly, cap)) is None:
        return None
    return DetectedContradiction(
        starts_at=run.starts_at,
        ends_at=run.ends_at,
        peak_mw=run.peak_mw,
        remaining_cap_mw=run.remaining_cap_mw,
        recorded_stations_out_count=len(cis.stations_out),
    )


def _detect_panel_contradiction(
    day: date,
    installed: Row,
    row: PlantIncident,
    hourly: Sequence[tuple[datetime, float | None]],
    measurement_basis: str,
) -> DetectedContradiction | None:
    cis = CapacityInService(day, installed, (_partial_outage_from_row(row),))
    try:
        cap = remaining_capacity_mw(installed, cis, measurement_basis)
    except CapacityInServiceError, ValueError:
        return None
    if (run := find_contradicting_run(hourly, cap)) is None:
        return None
    return DetectedContradiction(
        starts_at=run.starts_at,
        ends_at=run.ends_at,
        peak_mw=run.peak_mw,
        remaining_cap_mw=run.remaining_cap_mw,
        recorded_stations_out_count=None,
    )


def _detect_day_contradictions(
    day: date,
    installed: Row,
    active: Sequence[PlantIncident],
    remaining_ids: set[int],
    hourly: Sequence[tuple[datetime, float | None]],
    measurement_basis: str,
    found: dict[int, DetectedContradiction],
) -> None:
    station_rows = [row for row in active if row.effect == OutageEffect.STATIONS_OUT]
    if station_rows and any(row.pk in remaining_ids for row in station_rows):
        detected = _detect_station_contradiction(
            day, installed, station_rows, hourly, measurement_basis
        )
        if detected is not None:
            for row in station_rows:
                if row.pk in remaining_ids:
                    found[row.pk] = detected
                    remaining_ids.remove(row.pk)

    for row in active:
        if row.effect != OutageEffect.REDUCED_CAPACITY or row.pk not in remaining_ids:
            continue
        detected = _detect_panel_contradiction(day, installed, row, hourly, measurement_basis)
        if detected is not None:
            found[row.pk] = detected
            remaining_ids.remove(row.pk)


def detect_partial_contradictions(
    plant: Plant,
    configuration: PlantConfiguration,
    open_partials: Sequence[PlantIncident],
    now: datetime,
) -> dict[int, DetectedContradiction]:
    """Newest completed-day meter contradiction for each open partial loss on `plant`."""
    if not open_partials:
        return {}
    zone = ZoneInfo(configuration.timezone)
    today = now.astimezone(zone).date()
    yesterday = today - timedelta(days=1)
    first_day = min(row.starts_at.astimezone(zone).date() for row in open_partials)
    if first_day > yesterday:
        return {}
    window_start, _ = local_day_bounds(first_day, zone.key)
    today_start, _ = local_day_bounds(today, zone.key)
    selected = select_production_measurements(
        plant, configuration, window_start, today_start, now
    ).selection
    readings_by_day: defaultdict[date, list[Measurement]] = defaultdict(list)
    for item in selected.effective:
        if item.quality != "invalid":
            readings_by_day[item.starts_at.astimezone(zone).date()].append(item)
    if not readings_by_day:
        return {}
    capacity_history = capacity_rows(current_capacity(plant.pk))
    if not capacity_history:
        return {}

    found: dict[int, DetectedContradiction] = {}
    remaining_ids = {row.pk for row in open_partials}
    span_days = (yesterday - first_day).days
    for offset in range(span_days + 1):
        if not remaining_ids:
            break
        day = yesterday - timedelta(days=offset)
        day_rows = readings_by_day.get(day)
        installed = in_force(capacity_history, day) if day_rows else None
        if day_rows is None or installed is None or not meters_only_panels(installed):
            continue
        day_start, _ = local_day_bounds(day, zone.key)
        active = [row for row in open_partials if row.starts_at <= day_start]
        if not any(row.pk in remaining_ids for row in active):
            continue
        hourly = _hourly_daylight_energy(configuration, day, day_rows)
        _detect_day_contradictions(
            day, installed, active, remaining_ids, hourly, configuration.measurement_basis, found
        )
    return found
