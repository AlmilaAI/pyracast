from collections import defaultdict
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta

from pyracast.epias import TIMEZONE as MARKET_ZONE
from pyracast.incidents.evidence import IncidentEvidence, every_false_zeros, select_incidents
from pyracast.local_time import local_day_bounds
from pyracast.metering.official_schedules import official_schedule_hours
from pyracast.plants.capacity import plant_capacity
from pyracast.plants.compared_hours import curtailed_hours
from pyracast.plants.comparison_figure import issued_hourly_forecast
from pyracast.plants.false_zeros import false_zero_spans
from pyracast.plants.intervals import Span, overlaps_any
from pyracast.plants.issued_forecasts import day_ahead_issues
from pyracast.plants.measurements import MeterHoursBySource, meter_hours_by_source
from pyracast.plants.meter_outages import meter_outages
from pyracast.plants.models import MethodIssue, Plant, PlantConfiguration
from pyracast.plants.plan_source import OfficialPlanHour
from pyracast.plants.production import native_production_days
from pyracast.regions.models import Region
from pyracast.solar import daylight_window

from .as_issued_scores import AsIssuedReport, CountedIssue, DayEvidence, Meter, span_report

HOUR = timedelta(hours=1)
# Operator/lab day-ahead accuracy cutoff: 12:00 Europe/Istanbul on the day before.
DAY_AHEAD_DECISION_TIME = time(12)
DAY_AHEAD_DECISION_RULE = f"{DAY_AHEAD_DECISION_TIME:%H:%M} {MARKET_ZONE.key} on the day before"


def day_ahead_decision_cutoff(target_date: date) -> datetime:
    return datetime.combine(
        target_date - timedelta(days=1), DAY_AHEAD_DECISION_TIME, MARKET_ZONE
    ).astimezone(UTC)


@dataclass(frozen=True)
class SpanTruth:
    location: PlantConfiguration | Region
    meters: MeterHoursBySource
    plans: Mapping[date, Mapping[datetime, float]]
    outages: Mapping[Meter, tuple[IncidentEvidence, ...]]
    curtailed: Sequence[Span]
    false_zeros: Mapping[Meter, Sequence[Span]]

    def outage_hours(self, hours: Collection[datetime]) -> dict[Meter, frozenset[datetime]]:
        """The hours each meter leaves out."""
        return {
            meter: frozenset(hour for hour in hours if self.outages_in(meter, hour))
            for meter in _by_meter(self.meters)
        }

    def outages_in(self, meter: Meter, hour: datetime) -> tuple[IncidentEvidence, ...]:
        """A planned stop needs the reading that confirms it."""
        read = hour in _by_meter(self.meters)[meter]
        return tuple(
            row
            for row in self.outages[meter]
            if row.overlaps(hour, hour + HOUR) and (read or not row.planned)
        )

    def curtailed_hours(self, hours: Collection[datetime]) -> frozenset[datetime]:
        return _within(self.curtailed, hours)

    def false_zero_hours(self, hours: Collection[datetime]) -> dict[Meter, frozenset[datetime]]:
        return {meter: _within(spans, hours) for meter, spans in self.false_zeros.items()}


def _within(spans: Sequence[Span], hours: Collection[datetime]) -> frozenset[datetime]:
    return frozenset(hour for hour in hours if overlaps_any(spans, hour, hour + HOUR))


def _by_meter(meters: MeterHoursBySource) -> dict[Meter, Mapping[datetime, float]]:
    return {"settlement": meters.settlement, "provisional": meters.provisional}


def span_truth(plant: Plant, first: date, last: date, now: datetime) -> SpanTruth:
    start, _ = local_day_bounds(first, MARKET_ZONE.key)
    _, end = local_day_bounds(last, MARKET_ZONE.key)
    configuration = plant.current_configuration
    location = configuration or plant.region
    meters = meter_hours_by_source(plant, start, end, now)
    outages = meter_outages(
        plant.pk, select_incidents(plant.pk, start, end, now), now, location.timezone
    )
    return SpanTruth(
        location=location,
        meters=meters,
        plans=_matching_plans(plant, configuration, start, end, now),
        outages={
            meter: outages.answered_by(
                (hour, hour + HOUR, energy) for hour, energy in readings.items()
            )
            for meter, readings in _by_meter(meters).items()
        },
        curtailed=[
            span
            for day in native_production_days(
                plant, first, last, now, configuration=configuration
            ).days
            for span in curtailed_hours(day.slots, local_day_bounds(day.date, location.timezone)[0])
        ],
        false_zeros=_false_zeros(plant, meters, location.timezone, now),
    )


def _false_zeros(
    plant: Plant, meters: MeterHoursBySource, zone: str, now: datetime
) -> dict[Meter, Sequence[Span]]:
    if not (runs := every_false_zeros(plant.pk, now)):
        return {}
    installations = plant_capacity(plant)[1]
    return {
        meter: false_zero_spans(runs, installations, zone, readings)
        for meter, readings in _by_meter(meters).items()
    }


def as_issued_report(plant: Plant, first: date, last: date, now: datetime) -> AsIssuedReport:
    """Call inside `read_snapshot()`; meters, plans and outages are read as known at `now`."""
    days = [first + timedelta(days=offset) for offset in range((last - first).days + 1)]
    issues = day_ahead_issues(plant.pk, {day: day_ahead_decision_cutoff(day) for day in days})
    truth = span_truth(plant, first, last, now)
    return span_report(
        plant_id=plant.pk,
        decision_rule=DAY_AHEAD_DECISION_RULE,
        plan_source="epias_first_kgup",
        read_at=now,
        evidence=[
            day_evidence(
                truth,
                day,
                counted_issue(issues.get(day)),
                counted_figure(issues.get(day), context="day_ahead_accuracy"),
            )
            for day in days
        ],
    )


def counted_issue(issue: MethodIssue | None) -> CountedIssue | None:
    return None if issue is None else CountedIssue(issue.pk, issue.slot_at, issue.issued_at)


def counted_figure(issue: MethodIssue | None, *, context: str) -> dict[datetime, float]:
    if issue is None:
        return {}
    return by_hour_start(issued_hourly_forecast(issue, context=context))


def by_hour_start(figure: Mapping[tuple[datetime, datetime], float]) -> dict[datetime, float]:
    return {start: value for (start, _), value in figure.items()}


def day_evidence(
    truth: SpanTruth,
    day: date,
    issue: CountedIssue | None,
    forecast: Mapping[datetime, float],
) -> DayEvidence:
    hours = _scored_hours(day, truth.location)
    return DayEvidence(
        day=day,
        issue=issue,
        scored_hours=hours,
        outage_hours=truth.outage_hours(hours),
        curtailed_hours=truth.curtailed_hours(hours),
        false_zero_hours=truth.false_zero_hours(hours),
        forecast=forecast,
        provisional=truth.meters.provisional,
        settlement=truth.meters.settlement,
        plan=truth.plans.get(day),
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
