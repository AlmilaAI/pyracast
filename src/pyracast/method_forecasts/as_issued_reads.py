from collections import defaultdict
from collections.abc import Sequence
from datetime import UTC, date, datetime, timedelta

from pyracast.epias import TIMEZONE as MARKET_ZONE
from pyracast.incidents.evidence import IncidentEvidence, select_incidents
from pyracast.irradiance import local_day_bounds
from pyracast.metering.official_schedules import official_schedule_hours
from pyracast.plants.comparison_figure import issued_hourly_forecast
from pyracast.plants.issued_forecasts import day_ahead_issues
from pyracast.plants.measurements import MeterHoursBySource, meter_hours_by_source
from pyracast.plants.models import MethodIssue, Plant, PlantConfiguration
from pyracast.plants.plan_source import (
    DAY_AHEAD_DECISION_RULE,
    OfficialPlanHour,
    day_ahead_decision_cutoff,
)
from pyracast.regions.models import Region
from pyracast.solar import daylight_window

from .as_issued_scores import AsIssuedReport, CountedIssue, DayEvidence, span_report

HOUR = timedelta(hours=1)


def as_issued_report(plant: Plant, first: date, last: date, now: datetime) -> AsIssuedReport:
    """Call inside `read_snapshot()`; meters, plans and outages are read as known at `now`."""
    days = [first + timedelta(days=offset) for offset in range((last - first).days + 1)]
    start, _ = local_day_bounds(first, MARKET_ZONE.key)
    _, end = local_day_bounds(last, MARKET_ZONE.key)
    configuration = plant.current_configuration
    location = configuration or plant.region
    issues = day_ahead_issues(plant.pk, {day: day_ahead_decision_cutoff(day) for day in days})
    meters = meter_hours_by_source(plant, start, end, now)
    plans = _matching_plans(plant, configuration, start, end, now)
    outages = select_incidents(plant.pk, start, end, now)
    return span_report(
        plant_id=plant.pk,
        decision_rule=DAY_AHEAD_DECISION_RULE,
        plan_source="epias_first_kgup",
        read_at=now,
        evidence=[
            _day_evidence(day, location, issues.get(day), meters, plans.get(day), outages)
            for day in days
        ],
    )


def _day_evidence(
    day: date,
    location: PlantConfiguration | Region,
    issue: MethodIssue | None,
    meters: MeterHoursBySource,
    plan: dict[datetime, float] | None,
    outages: Sequence[IncidentEvidence],
) -> DayEvidence:
    hours = _scored_hours(day, location)
    return DayEvidence(
        day=day,
        issue=None if issue is None else CountedIssue(issue.pk, issue.slot_at, issue.issued_at),
        scored_hours=hours,
        outage_hours=frozenset(
            hour for hour in hours if any(outage.overlaps(hour, hour + HOUR) for outage in outages)
        ),
        forecast={} if issue is None else _hourly_forecast(issue),
        provisional=meters.provisional,
        settlement=meters.settlement,
        plan=plan,
    )


def _scored_hours(day: date, location: PlantConfiguration | Region) -> tuple[datetime, ...]:
    start, end = local_day_bounds(day, MARKET_ZONE.key)
    windows = daylight_window(
        day, MARKET_ZONE.key, float(location.latitude), float(location.longitude)
    ).windows
    hours = (start + index * HOUR for index in range((end - start) // HOUR))
    return tuple(
        hour
        for hour in hours
        if any(begin < hour + HOUR and finish > hour for begin, finish in windows)
    )


def _hourly_forecast(issue: MethodIssue) -> dict[datetime, float]:
    return {
        start: value
        for (start, _), value in issued_hourly_forecast(issue, context="day_ahead_accuracy").items()
    }


def _matching_plans(
    plant: Plant,
    configuration: PlantConfiguration | None,
    start: datetime,
    end: datetime,
    now: datetime,
) -> dict[date, dict[datetime, float]]:
    basis = configuration.measurement_basis if configuration is not None else None
    zone = (configuration or plant.region).timezone
    by_day: defaultdict[date, list[OfficialPlanHour]] = defaultdict(list)
    for hour in official_schedule_hours(plant, start, end, known_by=now):
        by_day[hour.interval_start.astimezone(MARKET_ZONE).date()].append(hour)
    return {
        day: {hour.interval_start.astimezone(UTC): float(hour.planned_mwh) for hour in hours}
        for day, hours in by_day.items()
        if all(hour.matches_plant(basis, zone) for hour in hours)
    }
