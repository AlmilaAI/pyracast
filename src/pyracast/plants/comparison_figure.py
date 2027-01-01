from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from itertools import pairwise
from math import isfinite
from typing import Any, cast

from pyracast.plants.compared_hours import (
    aggregate_decimal_intervals,
    as_decimal,
    hourly_forecast_values,
)
from pyracast.plants.day_reason import DayReason
from pyracast.plants.forecast_selection import IntervalKey, day_total
from pyracast.plants.forecasting import require_resolution
from pyracast.plants.incident_forecasts import IncidentEvidence
from pyracast.plants.intervals import DEFAULT_FORECAST_INTERVAL_MINUTES
from pyracast.plants.method_outlook import (
    Issue,
    OutageReplay,
    overlay_method_figure,
    past_method_issue,
    provisional_record_days,
    result_to_act_on,
)
from pyracast.plants.models import MethodIssue, MethodIssueOrigin, MethodIssueVersion, Plant
from pyracast.stored_data import CALCULATION_FAULTS, log_fault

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
    forecast_version_id: int | None = None
    committed_at: datetime | None = None
    has_unknown_outage: bool = False
    provisional_record_days: int | None = None
    calculated_afterwards: bool = False
    # The forecasts among these hours whose update has not come yet.
    awaiting: frozenset[int] = frozenset()
    adjusted: bool = False

    @property
    def updating(self) -> bool:
        return bool(self.awaiting)


def comparison_figure(
    issue: MethodIssue,
    *,
    context: str,
    resolution_minutes: int = DEFAULT_FORECAST_INTERVAL_MINUTES,
    version: MethodIssueVersion | None = None,
    plant: Plant | None = None,
    now: datetime | None = None,
    overlays: tuple[IncidentEvidence, ...] = (),
    losses: tuple[IncidentEvidence, ...] | None = None,
    replay: OutageReplay | None = None,
) -> Figure:
    require_resolution(resolution_minutes)
    active_version = version if issue.origin == MethodIssueOrigin.LIVE else None
    committed_at = active_version.committed_at if active_version is not None else issue.issued_at
    few_record_days = provisional_record_days(issue, active_version)
    try:
        public_issue: Issue | None = None
        scenario: dict[str, Any] | None = None
        if (overlays or losses is not None) and plant is not None and now is not None:
            normal, public_issue, scenario = overlay_method_figure(
                plant,
                issue,
                resolution_minutes,
                now,
                overlays,
                version=active_version,
                losses=losses,
                replay=replay,
            )
            result = dict(result_to_act_on(normal, scenario))
        else:
            result, public_issue, _ = past_method_issue(
                issue,
                resolution_minutes,
                version=active_version,
                include_frozen_scenario=False,
            )
        if issue.origin == MethodIssueOrigin.RETROSPECTIVE:
            public_issue = None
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
        resolution_minutes=cast(int, result["resolution_minutes"]),
        forecast_version_id=None if active_version is None else active_version.pk,
        committed_at=committed_at,
        has_unknown_outage=any(row.effect_unknown for row in overlays),
        awaiting=frozenset(
            {issue.pk} if "outage_update_pending" in result["quality_flags"] else ()
        ),
        adjusted="outage_adjusted" in result["quality_flags"],
        provisional_record_days=few_record_days,
        calculated_afterwards=issue.origin == MethodIssueOrigin.RETROSPECTIVE,
    )


def of_hours(parts: Sequence[tuple[Figure, frozenset[datetime] | None]]) -> Figure:
    """The figure of a day whose hours are judged by one forecast each. What is true of a single
    forecast, such as its time, is left out of a day that has several."""
    if len(parts) == 1 and parts[0][1] is None:
        return parts[0][0]
    intervals = sorted(
        (
            interval
            for figure, hours in parts
            for interval in figure.intervals
            if hours is None or _hour_of(interval) in hours
        ),
        key=lambda interval: datetime.fromisoformat(interval["start"]),
    )
    return Figure(
        None,
        intervals=tuple(intervals),
        resolution_minutes=parts[0][0].resolution_minutes,
        has_unknown_outage=any(figure.has_unknown_outage for figure, _ in parts),
        awaiting=frozenset().union(*(figure.awaiting for figure, _ in parts)),
        calculated_afterwards=any(figure.calculated_afterwards for figure, _ in parts),
        adjusted=any(figure.adjusted for figure, _ in parts),
    )


def _hour_of(interval: Mapping[str, Any]) -> datetime:
    start = datetime.fromisoformat(interval["start"]).astimezone(UTC)
    return start.replace(minute=0, second=0, microsecond=0)


def usable_hourly_figure(
    intervals: Sequence[Mapping[str, Any]],
) -> dict[tuple[datetime, datetime], float]:
    return {
        interval: value
        for interval, value in hourly_forecast_values(intervals).items()
        if value is not None and value >= 0
    }


def parse_figure_intervals(
    plant_id: int,
    day: date,
    figure: Figure | None,
    *,
    target_minutes: int,
    context: str = "performance",
) -> dict[IntervalKey, Decimal | None]:
    if figure is None or not figure.intervals:
        return {}
    source_minutes = figure.resolution_minutes or DEFAULT_FORECAST_INTERVAL_MINUTES
    expected = timedelta(minutes=source_minutes)
    entries: list[tuple[datetime, datetime, Decimal | None]] = []
    try:
        for interval in figure.intervals:
            start = datetime.fromisoformat(interval["start"]).astimezone(UTC)
            end = datetime.fromisoformat(interval["end"]).astimezone(UTC)
            if end - start != expected:
                continue
            raw_energy = interval.get("energy_mwh")
            if raw_energy is None:
                energy: Decimal | None = None
            elif (
                isinstance(raw_energy, int | float)
                and not isinstance(raw_energy, bool)
                and isfinite(raw_energy)
                and raw_energy >= 0
            ):
                energy = as_decimal(raw_energy)
            else:
                raise ValueError("Compared forecast energy must be finite and nonnegative.")
            entries.append((start, end, energy))
        entries.sort(key=lambda entry: entry[0])
        for (_, previous_end, _), (start, _, _) in pairwise(entries):
            if start < previous_end:
                raise ValueError("Compared forecast intervals overlap.")
        parsed = {(start, end): energy for start, end, energy in entries}
        if source_minutes == 15 and target_minutes == DEFAULT_FORECAST_INTERVAL_MINUTES:
            return aggregate_decimal_intervals(parsed, 15, DEFAULT_FORECAST_INTERVAL_MINUTES)
        if source_minutes != target_minutes:
            return {}
        return parsed
    except CALCULATION_FAULTS as error:
        log_fault("plant", plant_id, day, context, error)
        return {}


def issued_hourly_forecast(
    issue: MethodIssue, *, context: str, version: MethodIssueVersion | None = None
) -> dict[tuple[datetime, datetime], float]:
    try:
        return usable_hourly_figure(
            comparison_figure(
                issue, context=context, resolution_minutes=60, version=version
            ).intervals
        )
    except CALCULATION_FAULTS as error:
        log_fault("plant", issue.plant_id, issue.target_date, context, error)
        return {}
