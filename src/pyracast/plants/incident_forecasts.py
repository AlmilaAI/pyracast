from collections.abc import Iterable, Mapping
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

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
from pyracast.plants.capacity import Row
from pyracast.plants.forecasting import (
    stored_figure,
    stored_instant,
)
from pyracast.plants.incident_policy import impact_unknown
from pyracast.plants.intervals import require_forecast_interval
from pyracast.plants.layout import method_cap_mw
from pyracast.plants.models import PlantConfiguration
from pyracast.plants.numerics import PowerInterval, forecast
from pyracast.plants.operating_limits import OperatingLimit, affected_power
from pyracast.plants.quarter_forecast import copy_hourly_day_totals
from pyracast.solar import Daylight, TimeWindows, daylight_energy_windows

SCENARIO_POLICY = "reported-operating-limits-v3"
UNKNOWN_IMPACT_FLAG = "unknown_outage_impact"
_HOUR = timedelta(hours=1)
_QUARTER = timedelta(seconds=900)
_ZERO = timedelta()


@dataclass(frozen=True)
class MethodDayPower:
    steps: tuple[PowerInterval, ...]
    daylight: Daylight
    capacity: Row
    hourly_steps: tuple[PowerInterval, ...] | None = None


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
        if "complete" in row and row["complete"] is not True:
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


def _limited_forecast(
    normal: Mapping[str, Any],
    configuration: PlantConfiguration,
    method_day: MethodDayPower,
    intervals: tuple[PowerInterval, ...],
    limits: tuple[OperatingLimit, ...],
    resolution_minutes: int,
    *,
    energy_windows: TimeWindows | None = None,
) -> dict[str, Any]:
    result: dict[str, Any] = forecast(
        affected_power(
            intervals,
            limits,
            normal_limit_mw=method_cap_mw(method_day.capacity, configuration.measurement_basis),
        ),
        start=method_day.steps[0].start,
        end=method_day.steps[-1].end,
        resolution_minutes=resolution_minutes,
        limit_mw=None,
        daylight=method_day.daylight,
        energy_windows=energy_windows,
    )
    result.update(
        (key, normal[key])
        for key in ("factor", "limit_mw", "model_version", "configuration")
        if key in normal
    )
    return result


def _scenario_envelope(
    normal: Mapping[str, Any],
    result: dict[str, Any],
    incidents: tuple[IncidentEvidence, ...],
    known_at: datetime,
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
            normal["quality_flags"]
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


@dataclass(frozen=True)
class KnownOutages:
    """`stops` are laid over a forecast that already holds its `losses` of stations or panels; None
    where nobody looked for them."""

    stops: tuple[IncidentEvidence, ...] = ()
    losses: tuple[IncidentEvidence, ...] | None = None


def known_outages(
    plant_id: int, start: datetime, end: datetime, known_at: datetime
) -> KnownOutages:
    """The records overlapping [start, end) known at `known_at`; those of unknown effect stand
    with the full stops."""
    stops: list[IncidentEvidence] = []
    losses: list[IncidentEvidence] = []
    for row in select_incidents(plant_id, start, end, known_at):
        (stops if row.stops_plant or row.effect_unknown else losses).append(row)
    return KnownOutages(tuple(stops), tuple(losses))


def overlay_records(
    plant_id: int, start: datetime, end: datetime, known_at: datetime
) -> tuple[IncidentEvidence, ...]:
    return known_outages(plant_id, start, end, known_at).stops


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
    normal: Mapping[str, Any],
    configuration: PlantConfiguration,
    method_day: MethodDayPower,
    incidents: tuple[IncidentEvidence, ...],
    resolution_minutes: int,
    known_at: datetime,
    *,
    hourly_scenario: Mapping[str, Any] | None = None,
) -> dict[str, object] | None:
    if not incidents:
        return None
    limits = operating_limits(incidents)
    hourly_steps = method_day.hourly_steps if resolution_minutes == 15 else None
    energy_windows = None
    if hourly_steps is not None:
        energy_windows = daylight_energy_windows(
            method_day.daylight,
            (
                (piece.start, piece.end)
                for piece in affected_power(hourly_steps, limits, normal_limit_mw=None)
            ),
        )
    result = _limited_forecast(
        normal,
        configuration,
        method_day,
        method_day.steps,
        limits,
        resolution_minutes,
        energy_windows=energy_windows,
    )
    if hourly_steps is not None and _limits_hour_aligned(
        limits, method_day.steps[0].start, method_day.steps[-1].end
    ):
        hourly_result = (
            hourly_scenario["result"]
            if hourly_scenario is not None
            else _limited_forecast(normal, configuration, method_day, hourly_steps, limits, 60)
        )
        copy_hourly_day_totals(result, hourly_result)
    return _scenario_envelope(normal, result, incidents, known_at)
