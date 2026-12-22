from collections.abc import Iterable
from datetime import UTC, datetime

from pyracast.incidents.evidence import (
    IncidentEvidence as IncidentEvidence,
)
from pyracast.incidents.evidence import pinned_incidents, select_incidents
from pyracast.irradiance import local_day_bounds
from pyracast.plants.models import CalibrationRun

type ExcludedPeriods = tuple[tuple[datetime, datetime], ...]


def excludes_meter_hours(row: IncidentEvidence) -> bool:
    # A stop says nothing about the healthy plant; a partial outage stays and scales the panels.
    return row.stops_plant and row.cancelled_at is None


def hides_detection_hours(row: IncidentEvidence) -> bool:
    # No expected energy can be stated for a stop or an unknown effect; a partial outage scales it.
    return (row.stops_plant or row.effect_unknown) and row.cancelled_at is None


def impact_unknown(row: IncidentEvidence) -> bool:
    return row.effect_unknown


def incident_period(
    starts_at: datetime, ends_at: datetime | None, cancelled_at: datetime | None
) -> tuple[datetime, datetime | None] | None:
    if cancelled_at is not None:
        return None
    return starts_at.astimezone(UTC), ends_at.astimezone(UTC) if ends_at is not None else None


def excluded_periods(
    evidence: Iterable[IncidentEvidence], start: datetime, end: datetime
) -> ExcludedPeriods:
    start, end = start.astimezone(UTC), end.astimezone(UTC)
    periods = []
    for row in evidence:
        period = incident_period(row.starts_at, row.ends_at, row.cancelled_at)
        if period is None:
            continue
        left, right = max(start, period[0]), min(end, period[1] or end)
        if left < right:
            periods.append((left, right))
    merged: list[tuple[datetime, datetime]] = []
    for left, right in sorted(periods):
        if merged and left <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], right))
        else:
            merged.append((left, right))
    return tuple(merged)


def pin_incidents(
    plant_id: int, start: datetime, end: datetime, known_at: datetime
) -> tuple[list[int], ExcludedPeriods]:
    evidence = select_incidents(plant_id, start, end, known_at)
    return sorted(row.revision_id for row in evidence), excluded_periods(evidence, start, end)


def run_window(run: CalibrationRun) -> tuple[datetime, datetime]:
    start, _ = local_day_bounds(run.window_start, run.binding.timezone)
    _, end = local_day_bounds(run.window_end, run.binding.timezone)
    return start, end


def exclusions_changed(run: CalibrationRun, known_at: datetime) -> bool:
    start, end = run_window(run)
    pinned = pinned_incidents(run.plant_id, run.incident_revision_ids)
    current = select_incidents(run.plant_id, start, end, known_at)
    # A plan leaves out only hours without production, a recorded outage all of its hours.
    return any(
        excluded_periods((row for row in pinned if row.planned == planned), start, end)
        != excluded_periods((row for row in current if row.planned == planned), start, end)
        for planned in (False, True)
    )
