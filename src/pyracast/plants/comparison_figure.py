from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any, cast

from pyracast.forecasts.faults import CALCULATION_FAULTS, log_fault
from pyracast.forecasts.selection import day_total
from pyracast.plants.compared_hours import hourly_forecast_values
from pyracast.plants.day_reason import DayReason
from pyracast.plants.forecasting import require_resolution
from pyracast.plants.intervals import DEFAULT_FORECAST_INTERVAL_MINUTES
from pyracast.plants.method_outlook import Issue, past_method_issue, retrospective_value
from pyracast.plants.models import MethodIssue, MethodIssueOrigin

# Days are compared at the forecast screen's default resolution, so they compare its figures.
RESOLUTION_MINUTES = DEFAULT_FORECAST_INTERVAL_MINUTES


@dataclass(frozen=True)
class Figure:
    energy_mwh: float | None
    reason: DayReason | None = None
    issue: Issue | None = None
    forecast_slot_at: datetime | None = None
    forecast_id: int | None = None
    intervals: tuple[dict[str, Any], ...] = ()
    resolution_minutes: int | None = None


def comparison_figure(
    issue: MethodIssue,
    *,
    context: str,
    resolution_minutes: int = DEFAULT_FORECAST_INTERVAL_MINUTES,
) -> Figure:
    require_resolution(resolution_minutes)
    try:
        public_issue: Issue | None = None
        if issue.origin == MethodIssueOrigin.RETROSPECTIVE:
            result = retrospective_value(issue, resolution_minutes)
        else:
            result, public_issue, _ = past_method_issue(issue, resolution_minutes)
        total = day_total(result)
        if total is not None and total < 0:
            raise ValueError("Stored forecast energy must be nonnegative.")
    except CALCULATION_FAULTS as error:
        log_fault("plant", issue.plant_id, issue.target_date, context, error)
        return Figure(None, DayReason.INVALID_FORECAST_DATA)
    return Figure(
        total,
        DayReason.INVALID_FORECAST_DATA if total is None else None,
        public_issue,
        forecast_slot_at=issue.slot_at,
        forecast_id=issue.pk,
        intervals=tuple(result["intervals"]),
        resolution_minutes=cast(int | None, result.get("resolution_minutes")),
    )


def usable_hourly_figure(
    intervals: Sequence[Mapping[str, Any]],
) -> dict[tuple[datetime, datetime], float]:
    return {
        interval: value
        for interval, value in hourly_forecast_values(intervals).items()
        if value is not None and value >= 0
    }


def issued_hourly_forecast(
    issue: MethodIssue, *, context: str
) -> dict[tuple[datetime, datetime], float]:
    try:
        return usable_hourly_figure(
            comparison_figure(issue, context=context, resolution_minutes=60).intervals
        )
    except CALCULATION_FAULTS as error:
        log_fault("plant", issue.plant_id, issue.target_date, context, error)
        return {}
