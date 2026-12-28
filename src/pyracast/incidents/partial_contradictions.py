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
_DAY = timedelta(days=1)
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


def _detect(
    day: date,
    installed: Row,
    rows: Sequence[PlantIncident],
    hourly: Sequence[tuple[datetime, float | None]],
    measurement_basis: str,
) -> DetectedContradiction | None:
    in_service = CapacityInService(day, installed, tuple(partial_outage(row) for row in rows))
    if in_service.every_station_out:
        return None
    whole = CapacityInService(day, installed, ())
    try:
        cap = remaining_capacity_mw(installed, in_service, measurement_basis)
    except CapacityInServiceError, ValueError:
        return None
    # Where the loss does not lower the limit, its return would not explain the output either.
    if cap >= remaining_capacity_mw(installed, whole, measurement_basis):
        return None
    if (run := find_contradicting_run(hourly, cap)) is None:
        return None
    return DetectedContradiction(
        starts_at=run.starts_at,
        ends_at=run.ends_at,
        peak_mw=run.peak_mw,
        remaining_cap_mw=run.remaining_cap_mw,
        recorded_stations_out_count=len(in_service.stations_out) or None,
    )


def detect_partial_contradictions(
    plant: Plant,
    configuration: PlantConfiguration,
    open_partials: Sequence[PlantIncident],
    stated_at: Mapping[int, datetime],
    now: datetime,
) -> dict[int, DetectedContradiction]:
    """First completed day whose readings contradict each open partial loss on `plant`.

    Only days after the loss began and after a person last stated it count: a record covers its
    first day whole although the fault may have come at noon, and earlier output was known then.
    """
    zone = ZoneInfo(configuration.timezone)
    today = now.astimezone(zone).date()
    asked_from = {
        row.pk: max(row.starts_at, stated_at[row.pk]).astimezone(zone).date() + _DAY
        for row in open_partials
    }
    first_day = min(asked_from.values(), default=today)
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
        day_start = local_day_bounds(day, zone.key)[0]
        active = [row for row in open_partials if row.starts_at <= day_start]
        stations = [row for row in active if row.effect == OutageEffect.STATIONS_OUT]
        for row in active:
            if row.pk in found or day < asked_from[row.pk]:
                continue
            together = stations if row.effect == OutageEffect.STATIONS_OUT else [row]
            detected = _detect(day, installed, together, hourly, configuration.measurement_basis)
            if detected is not None:
                found[row.pk] = detected
    return found
