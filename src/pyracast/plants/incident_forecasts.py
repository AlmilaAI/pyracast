from collections.abc import Iterable, Mapping
from dataclasses import asdict, dataclass
from datetime import UTC, date, datetime, timedelta
from typing import Any, cast

from pyracast.forecasts.models import ForecastSnapshot
from pyracast.forecasts.sources import snapshot_rows
from pyracast.incidents.evidence import (
    FalseZeros as FalseZeros,
)
from pyracast.incidents.evidence import (
    IncidentEvidence as IncidentEvidence,
)
from pyracast.incidents.evidence import (
    decode_false_zeros as decode_false_zeros,
)
from pyracast.incidents.evidence import (
    decode_scenario_incident as decode_scenario_incident,
)
from pyracast.incidents.evidence import (
    every_false_zeros_subquery as every_false_zeros_subquery,
)
from pyracast.incidents.evidence import (
    has_incident_revisions as has_incident_revisions,
)
from pyracast.incidents.evidence import select_incidents
from pyracast.irradiance import local_day_bounds
from pyracast.plants.capacity import Row, capacity_rows, in_force, latest_capacity
from pyracast.plants.forecasting import (
    forecast_daylight,
    power_intervals,
    power_limit,
    stored_figure,
    stored_instant,
)
from pyracast.plants.incident_policy import exclusions_changed, impact_unknown
from pyracast.plants.intervals import require_forecast_interval
from pyracast.plants.layout import method_cap_mw
from pyracast.plants.models import CalibrationRun, PlantConfiguration
from pyracast.plants.numerics import PowerInterval, forecast
from pyracast.plants.operating_limits import OperatingLimit, affected_power
from pyracast.plants.quarter_forecast import copy_hourly_day_totals
from pyracast.solar import Daylight, TimeWindows, daylight_energy_windows

SCENARIO_POLICY = "reported-operating-limits-v3"
EVIDENCE_CHANGED_FLAG = "calibration_evidence_changed"
UNKNOWN_IMPACT_FLAG = "unknown_outage_impact"
_HOUR = timedelta(hours=1)
_QUARTER = timedelta(seconds=900)
_ZERO = timedelta()


@dataclass(frozen=True)
class ScenarioResult:
    scenario: dict[str, object] | None
    evidence_changed: bool


@dataclass(frozen=True)
class MethodDayPower:
    steps: tuple[PowerInterval, ...]
    daylight: Daylight
    capacity: Row
    hourly_steps: tuple[PowerInterval, ...] | None = None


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
    """An unknown effect leaves the figures of a known stop: it is named beside them."""
    rows = tuple(incidents)
    stops = tuple(row for row in rows if row.stops_plant)
    return tuple(
        OperatingLimit(row.starts_at, row.ends_at, row.stops_plant) for row in stops or rows
    )


def _scenario_status(incidents: Iterable[IncidentEvidence], known_at: datetime) -> str:
    stops = [row for row in incidents if row.stops_plant]
    if not stops:
        return "unknown_impact"
    return "planned" if all(row.starts_at > known_at for row in stops) else "estimated"


def _limits_hour_aligned(
    limits: tuple[OperatingLimit, ...], start: datetime, end: datetime
) -> bool:
    start_utc, end_utc = start.astimezone(UTC), end.astimezone(UTC)
    for limit in limits:
        for boundary in (limit.start, limit.end):
            if boundary is None:
                continue
            moment = boundary.astimezone(UTC)
            if start_utc < moment < end_utc and (moment - start_utc) % _HOUR != _ZERO:
                return False
    return True


def issue_power_intervals(
    normal: Mapping[str, Any],
    resolution_minutes: int,
    *,
    hourly_steps: tuple[PowerInterval, ...] | None = None,
    allow_incomplete: bool = False,
) -> tuple[PowerInterval, ...]:
    require_forecast_interval(resolution_minutes)
    if resolution_minutes == 60:
        if hourly_steps is None:
            raise ValueError("Hourly steps are required for 60-minute scenarios.")
        return hourly_steps
    start = stored_instant(normal["start"])
    end = stored_instant(normal["end"])
    if end <= start:
        raise ValueError("Stored quarter forecast end must follow start.")
    rows = normal["intervals"]
    if not isinstance(rows, list) or not rows:
        raise ValueError("Stored quarter intervals must be a nonempty array.")
    steps: list[PowerInterval] = []
    expected_start = start
    for row in rows:
        if not isinstance(row, Mapping):
            raise TypeError("Stored quarter interval is not an object.")
        row_start = stored_instant(row["start"])
        row_end = stored_instant(row["end"])
        if row_start != expected_start or row_end - row_start != _QUARTER:
            raise ValueError("Stored quarter intervals must tile the day in 15-minute steps.")
        complete = row.get("complete")
        raw_energy = row.get("energy_mwh")
        if allow_incomplete and (complete is False or raw_energy is None):
            if raw_energy is not None or row.get("mean_power_mw") is not None:
                raise ValueError("Incomplete quarter interval must not carry energy or mean power.")
            steps.append(PowerInterval(row_start, row_end, None))
        else:
            if "complete" in row and complete is not True:
                raise ValueError("Stored quarter interval must be complete.")
            energy = stored_figure(row["energy_mwh"])
            if energy is None or energy < 0.0:
                raise ValueError("Stored quarter energy must be finite and nonnegative.")
            power_mw = energy * 4.0
            if "mean_power_mw" in row:
                mean_power = stored_figure(row["mean_power_mw"])
                if mean_power is None or mean_power != power_mw:
                    raise ValueError("Stored quarter mean power must equal 4 * energy_mwh.")
            steps.append(PowerInterval(row_start, row_end, power_mw))
        expected_start = row_end
    if expected_start != end:
        raise ValueError("Stored quarter intervals must cover the full day.")
    return tuple(steps)


def quarter_archive_scenario(
    normal: dict[str, Any],
    configuration: PlantConfiguration,
    capacity: Row,
    quarter_steps: tuple[PowerInterval, ...],
    incidents: tuple[IncidentEvidence, ...],
    bounds: tuple[datetime, datetime],
    daylight: Daylight,
    energy_windows: TimeWindows,
    known_at: datetime,
    *,
    evidence_changed: bool,
    hourly_scenario: Mapping[str, Any] | None = None,
) -> dict[str, object] | None:
    if not incidents:
        return None
    limits = operating_limits(incidents)
    result = _limited_forecast(
        normal,
        configuration,
        capacity,
        quarter_steps,
        limits,
        bounds,
        15,
        daylight,
        energy_windows=energy_windows,
        factor=1.0,
        method=False,
    )
    if hourly_scenario is not None and _limits_hour_aligned(limits, bounds[0], bounds[1]):
        copy_hourly_day_totals(result, cast(Mapping[str, Any], hourly_scenario["result"]))
    return _scenario_envelope(
        normal, result, incidents, known_at, evidence_changed=evidence_changed
    )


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
    factor: float | None = None,
    method: bool = False,
) -> dict[str, Any]:
    effective_factor = (1.0 if method else normal["factor"]) if factor is None else factor
    result: dict[str, Any] = forecast(
        affected_power(
            intervals,
            limits,
            normal_limit_mw=method_cap_mw(capacity, configuration.measurement_basis)
            if method
            else power_limit(configuration, capacity),
            factor=effective_factor,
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


def _scenario_envelope(
    normal: dict[str, Any],
    result: dict[str, Any],
    incidents: tuple[IncidentEvidence, ...],
    known_at: datetime,
    *,
    evidence_changed: bool,
) -> dict[str, object]:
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
            + ([UNKNOWN_IMPACT_FLAG] if unknown else [])
        )
    )
    return {
        "evaluated_at": known_at.isoformat(),
        "status": _scenario_status(incidents, known_at),
        "incident_revision_ids": [row.revision_id for row in incidents],
        "incidents": [{**asdict(row), "id": row.incident_id} for row in incidents],
        "result": result,
    }


def overlay_records(
    plant_id: int, start: datetime, end: datetime, known_at: datetime
) -> tuple[IncidentEvidence, ...]:
    """Full stops and unknown-effect records overlapping [start, end) known at `known_at`."""
    return tuple(
        row
        for row in select_incidents(plant_id, start, end, known_at)
        if row.stops_plant or row.effect_unknown
    )


def scenario_records(
    plant_id: int, start: datetime, end: datetime, known_at: datetime
) -> tuple[IncidentEvidence, ...]:
    """The stops and records of unknown effect known at `known_at` that make a scenario for
    [start, end): none unless the day is over or one of them is ongoing or still to come then. A
    partial outage makes none: the issued forecast already carries it."""
    incidents = overlay_records(plant_id, start, end, known_at)
    needed = known_at >= end or any(
        row.ends_at is None or row.ends_at > known_at for row in incidents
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
    configuration: PlantConfiguration | None = None,
    incidents: tuple[IncidentEvidence, ...] | None = None,
    hourly_scenario: Mapping[str, Any] | None = None,
) -> ScenarioResult:
    normal: dict[str, Any] = outlook["result"]
    if configuration is not None:
        if (
            configuration.pk != outlook["configuration_id"]
            or configuration.plant_id != outlook["plant_id"]
        ):
            raise ValueError("Preloaded configuration does not match outlook.")
    else:
        configurations = PlantConfiguration.objects.filter(
            pk=outlook["configuration_id"], plant_id=outlook["plant_id"]
        )
        configuration = (
            configurations.select_related("binding").get()
            if method_day is None
            else configurations.get()
        )
    if method_day is None:
        start, end = local_day_bounds(target_date, configuration.timezone)
        if evidence_changed is None and outlook["calibration_id"] is not None:
            calibration = CalibrationRun.objects.select_related("binding").get(
                pk=outlook["calibration_id"], configuration=configuration
            )
            evidence_changed = exclusions_changed(calibration, known_at)
    else:
        start, end = method_day.steps[0].start, method_day.steps[-1].end
    evidence_changed = bool(evidence_changed)
    if incidents is None:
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
        limits = operating_limits(incidents)
        energy_windows_15 = (
            daylight_energy_windows(
                method_day.daylight,
                (
                    (piece.start, piece.end)
                    for piece in affected_power(
                        method_day.hourly_steps,
                        limits,
                        normal_limit_mw=None,
                        factor=1.0,
                    )
                ),
            )
            if resolution_minutes == 15 and method_day.hourly_steps is not None
            else None
        )
        result = _limited_forecast(
            normal,
            configuration,
            method_day.capacity,
            method_day.steps,
            limits,
            (start, end),
            resolution_minutes,
            method_day.daylight,
            energy_windows=energy_windows_15,
            method=True,
        )
        if (
            resolution_minutes == 15
            and method_day.hourly_steps is not None
            and _limits_hour_aligned(limits, start, end)
        ):
            hourly_result = (
                cast(Mapping[str, Any], hourly_scenario["result"])
                if hourly_scenario is not None
                else _limited_forecast(
                    normal,
                    configuration,
                    method_day.capacity,
                    method_day.hourly_steps,
                    limits,
                    (start, end),
                    60,
                    method_day.daylight,
                    method=True,
                )
            )
            copy_hourly_day_totals(result, hourly_result)
    return ScenarioResult(
        _scenario_envelope(normal, result, incidents, known_at, evidence_changed=evidence_changed),
        evidence_changed,
    )
