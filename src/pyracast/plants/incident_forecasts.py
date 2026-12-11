from collections.abc import Iterable, Mapping
from dataclasses import asdict, dataclass
from datetime import date, datetime
from typing import Any, cast

from pyracast.forecasts.models import ForecastSnapshot
from pyracast.forecasts.sources import snapshot_rows
from pyracast.incidents.evidence import IncidentEvidence, select_incidents
from pyracast.irradiance import local_day_bounds
from pyracast.plants.capacity import Row, capacity_rows, in_force, latest_capacity
from pyracast.plants.forecasting import (
    forecast_daylight,
    power_intervals,
    power_limit,
)
from pyracast.plants.incident_policy import exclusions_changed, impact_unknown
from pyracast.plants.layout import method_cap_mw
from pyracast.plants.models import CalibrationRun, PlantConfiguration
from pyracast.plants.numerics import PowerInterval, forecast
from pyracast.plants.operating_limits import OperatingLimit, affected_power
from pyracast.solar import Daylight, TimeWindows

SCENARIO_POLICY = "reported-operating-limits-v3"
EVIDENCE_CHANGED_FLAG = "calibration_evidence_changed"


@dataclass(frozen=True)
class ScenarioResult:
    scenario: dict[str, object] | None
    evidence_changed: bool


@dataclass(frozen=True)
class MethodDayPower:
    steps: tuple[PowerInterval, ...]
    daylight: Daylight
    capacity: Row


def with_calibration_evidence(result: dict[str, object], changed: bool) -> dict[str, object]:
    flags = cast(list[str], result["quality_flags"])
    if changed == (EVIDENCE_CHANGED_FLAG in flags):
        return result
    updated = (
        [*flags, EVIDENCE_CHANGED_FLAG]
        if changed
        else [flag for flag in flags if flag != EVIDENCE_CHANGED_FLAG]
    )
    return {**result, "quality_flags": updated}


def operating_limits(incidents: Iterable[IncidentEvidence]) -> tuple[OperatingLimit, ...]:
    return tuple(OperatingLimit(row.starts_at, row.ends_at, row.stops_plant) for row in incidents)


def _limited_forecast(
    normal: dict[str, Any],
    configuration: PlantConfiguration,
    capacity: Row,
    intervals: tuple[PowerInterval, ...],
    limits: tuple[OperatingLimit, ...],
    bounds: tuple[datetime, datetime],
    resolution_minutes: int,
    daylight: Daylight,
    *,
    energy_windows: TimeWindows | None = None,
    method: bool = False,
) -> dict[str, Any]:
    result: dict[str, Any] = forecast(
        affected_power(
            intervals,
            limits,
            normal_limit_mw=method_cap_mw(capacity, configuration.measurement_basis)
            if method
            else power_limit(configuration, capacity),
            factor=1.0 if method else normal["factor"],
        ),
        start=bounds[0],
        end=bounds[1],
        resolution_minutes=resolution_minutes,
        limit_mw=None,
        daylight=daylight,
        energy_windows=energy_windows,
    )
    result.update(
        (key, normal[key])
        for key in ("factor", "limit_mw", "model_version", "configuration")
        if key in normal
    )
    if method:
        result["quality_flags"].remove("unvalidated_plant_proxy")
    return result


def scenario_records(
    plant_id: int, start: datetime, end: datetime, known_at: datetime
) -> tuple[IncidentEvidence, ...]:
    """The stops and records of unknown effect known at `known_at` that make a scenario for
    [start, end): none unless the day is over or one of them is ongoing then. A partial outage
    makes none: the issued forecast already carries it."""
    incidents = tuple(
        row
        for row in select_incidents(plant_id, start, end, known_at)
        if row.stops_plant or row.effect_unknown
    )
    needed = known_at >= end or any(
        row.starts_at <= known_at and (row.ends_at is None or row.ends_at > known_at)
        for row in incidents
    )
    return incidents if needed else ()


def incident_scenario(
    outlook: Mapping[str, Any],
    target_date: date,
    resolution_minutes: int,
    known_at: datetime,
    *,
    evidence_changed: bool | None = None,
    method_day: MethodDayPower | None = None,
) -> ScenarioResult:
    normal: dict[str, Any] = outlook["result"]
    configurations = PlantConfiguration.objects.filter(
        pk=outlook["configuration_id"], plant_id=outlook["plant_id"]
    )
    if method_day is None:
        configuration = configurations.select_related("binding").get()
        start, end = local_day_bounds(target_date, configuration.timezone)
        if evidence_changed is None and outlook["calibration_id"] is not None:
            calibration = CalibrationRun.objects.select_related("binding").get(
                pk=outlook["calibration_id"], configuration=configuration
            )
            evidence_changed = exclusions_changed(calibration, known_at)
    else:
        configuration = configurations.get()
        start, end = method_day.steps[0].start, method_day.steps[-1].end
    evidence_changed = bool(evidence_changed)
    incidents = scenario_records(configuration.plant_id, start, end, known_at)
    if not incidents:
        return ScenarioResult(None, evidence_changed)
    if method_day is None:
        snapshot = ForecastSnapshot.objects.defer("raw_payload").get(
            pk=normal["provenance"]["snapshot_id"], job__binding_id=configuration.binding_id
        )
        revision = latest_capacity(configuration.plant_id, as_of=snapshot.collected_at)
        if revision is None:
            return ScenarioResult(None, evidence_changed)
        rows = capacity_rows(revision)
        capacity = in_force(rows, target_date)
        if capacity is None:
            return ScenarioResult(None, evidence_changed)
        daylight, energy_windows = forecast_daylight(
            configuration, target_date, snapshot_rows(snapshot)
        )
        intervals = power_intervals(
            snapshot, configuration, model_version=normal["model_version"], rows=rows
        )
        result = _limited_forecast(
            normal,
            configuration,
            capacity,
            intervals,
            operating_limits(incidents),
            (start, end),
            resolution_minutes,
            daylight,
            energy_windows=energy_windows,
        )
    else:
        result = _limited_forecast(
            normal,
            configuration,
            method_day.capacity,
            method_day.steps,
            operating_limits(incidents),
            (start, end),
            resolution_minutes,
            method_day.daylight,
            method=True,
        )
    unknown = any(impact_unknown(row) for row in incidents)
    provenance = normal.get("provenance")
    result["provenance"] = {
        **(provenance if isinstance(provenance, dict) else {}),
        "scenario_policy": SCENARIO_POLICY,
        "evaluated_at": known_at.isoformat(),
        "incident_revision_ids": [row.revision_id for row in incidents],
    }
    result["quality_flags"] = list(
        dict.fromkeys(
            cast(list[str], with_calibration_evidence(normal, evidence_changed)["quality_flags"])
            + result["quality_flags"]
            + ["conditional_on_reported_availability"]
            + (["unknown_outage_impact"] if unknown else [])
        )
    )
    scenario: dict[str, object] = {
        "evaluated_at": known_at.isoformat(),
        "status": "unknown_impact" if unknown else "estimated",
        "incident_revision_ids": [row.revision_id for row in incidents],
        "incidents": [{**asdict(row), "id": row.incident_id} for row in incidents],
        "result": result,
    }
    return ScenarioResult(scenario, evidence_changed)
