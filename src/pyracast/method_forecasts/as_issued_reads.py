from collections import defaultdict
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, time, timedelta
from itertools import groupby

from pyracast.deletion_record import LiveScore
from pyracast.epias import TIMEZONE as MARKET_ZONE
from pyracast.incidents.evidence import IncidentEvidence, every_false_zeros, select_incidents
from pyracast.local_time import local_day_bounds
from pyracast.market_rules.rates import licensed_tolerance
from pyracast.market_rules.register import history as market_rule_history
from pyracast.market_rules.register import timeline as market_rule_timeline
from pyracast.metering.official_schedules import official_schedule_hours
from pyracast.plants.capacity import plant_capacity
from pyracast.plants.compared_hours import curtailed_hours
from pyracast.plants.comparison_figure import issued_hourly_forecast
from pyracast.plants.false_zeros import false_zero_spans
from pyracast.plants.intervals import Span, overlaps_any
from pyracast.plants.issued_forecasts import LiveIssue, live_issues_with_versions
from pyracast.plants.measurements import MeterHoursBySource, meter_hours_by_source
from pyracast.plants.meter_outages import meter_outages
from pyracast.plants.method_outlook import provisional_record_days
from pyracast.plants.models import MethodIssue, MethodIssueOrigin, Plant, PlantConfiguration
from pyracast.plants.morning_work import at_a_refresh_slot, morning_phase
from pyracast.plants.plan_source import OfficialPlanHour
from pyracast.plants.production import native_production_days
from pyracast.regions.models import Region
from pyracast.solar import daylight_window

from .as_issued_scores import (
    AsIssuedReport,
    CountedIssue,
    DayEvidence,
    DecisionDay,
    Meter,
    score_decision,
    summed_errors,
)
from .hourly_errors import round4
from .models import MethodCheck, MethodSlotJob, SlotStatus

HOUR = timedelta(hours=1)
DECISIONS = (time(9), time(12, 30), time(15, 30))
# Replay keeps the noon cutoff of the forecasts recorded for it.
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


def publication_times(
    plant_id: int, issues: Sequence[MethodIssue], *, require_evidence: bool
) -> dict[int, datetime]:
    # A morning check or successful refresh job records the time of its write.
    references = {row.reference_at for row in issues}
    refreshes = {
        reference: finished
        for reference, finished in MethodSlotJob.objects.filter(
            at_a_refresh_slot(),
            morning_phase(),
            plant_id=plant_id,
            slot_at__in=references,
            status=SlotStatus.SUCCEEDED,
            finished_at__isnull=False,
        ).values_list("slot_at", "finished_at")
    }
    checks = MethodCheck.objects.filter(job__plant_id=plant_id, job__slot_at__in=references)
    if require_evidence:
        checks = checks.filter(morning_phase("job__"))
    recorded = {
        (reference, day.get("label"), day.get("day")): finished
        for reference, finished, days in checks.order_by("-finished_at").values_list(
            "job__slot_at", "finished_at", "issued"
        )
        for day in days
    }
    shown = {}
    for row in issues:
        finished = recorded.get(
            (row.reference_at, row.slot_at.isoformat(), row.target_date.isoformat()),
            refreshes.get(row.reference_at),
        )
        if finished is not None or not require_evidence:
            shown[row.pk] = max(row.issued_at, finished or row.issued_at)
    return shown


@dataclass(frozen=True, slots=True)
class SpanCandidates:
    by_day: Mapping[date, Sequence[LiveIssue]]
    shown_at: Mapping[int, datetime]
    recalculated: frozenset[date]


def span_candidates(plant_id: int, first: date, last: date, now: datetime) -> SpanCandidates:
    last_limit = datetime.combine(last - timedelta(days=1), DECISIONS[-1], MARKET_ZONE)
    issues = live_issues_with_versions(
        plant_id, first, last, known_by=min(now, last_limit - datetime.resolution)
    )
    by_day: defaultdict[date, list[LiveIssue]] = defaultdict(list)
    for row in issues:
        by_day[row.issue.target_date].append(row)
    recalculated = frozenset(
        MethodIssue.objects.filter(
            plant_id=plant_id,
            origin=MethodIssueOrigin.RETROSPECTIVE,
            target_date__range=(first, last),
            issued_at__lte=now,
        ).values_list("target_date", flat=True)
    )
    return SpanCandidates(
        by_day,
        publication_times(plant_id, [row.issue for row in issues], require_evidence=False),
        recalculated,
    )


def _forecast_at_decision(
    evidence: DayEvidence, span: SpanCandidates, clock: time, now: datetime
) -> DecisionDay:
    day = evidence.day
    is_morning = clock == DECISIONS[0]
    limit = datetime.combine(day - timedelta(days=1), clock, MARKET_ZONE)
    if not is_morning:
        limit -= datetime.resolution
    limit = min(now, limit)
    shown = next(
        (
            row
            for row in span.by_day.get(day, ())
            if span.shown_at[row.issue.pk] <= limit and (not is_morning or row.is_morning)
        ),
        None,
    )
    if shown is None:
        return DecisionDay(
            evidence, None, "recalculated" if day in span.recalculated else "no_live_forecast"
        )
    issue = shown.issue
    version = next((row for row in shown.versions if row.committed_at <= limit), None)
    if is_morning and provisional_record_days(issue, version) is not None:
        return DecisionDay(evidence, None, "provisional_forecast")
    figure = issued_hourly_forecast(issue, context="day_ahead_accuracy", version=version)
    return DecisionDay(
        replace(evidence, issue=counted_issue(issue), forecast=by_hour_start(figure)),
        span.shown_at[issue.pk] if version is None else version.committed_at,
    )


def as_issued_report(plant: Plant, first: date, last: date, now: datetime) -> AsIssuedReport:
    candidates = span_candidates(plant.pk, first, last, now)
    truth = span_truth(plant, first, last, now)
    rules = market_rule_timeline(market_rule_history())
    evidence = [
        day_evidence(truth, first + timedelta(days=offset), None, {})
        for offset in range((last - first).days + 1)
    ]
    morning_clock, *later_clocks = DECISIONS
    morning = [_forecast_at_decision(day, candidates, morning_clock, now) for day in evidence]
    decisions = {
        f"{morning_clock:%H:%M}": score_decision(
            morning, tolerance_for=lambda day: licensed_tolerance(rules, day)
        )
    }
    for clock in later_clocks:
        scored = [_forecast_at_decision(day, candidates, clock, now) for day in evidence]
        decisions[f"{clock:%H:%M}"] = score_decision(
            scored, morning, tolerance_for=lambda day: licensed_tolerance(rules, day)
        )
    return AsIssuedReport(plant.pk, first, last, now, decisions)


def live_score(plant: Plant, days: Collection[date], now: datetime) -> LiveScore | None:
    """What the live forecasts of these days add to our score at the last decision of the day
    before; null without a day. Read it before they are deleted."""
    if not days:
        return None
    decided: list[DecisionDay] = []
    # A month at a time: a plant may have years of them.
    for _month, together in groupby(sorted(days), key=lambda day: (day.year, day.month)):
        month = list(together)
        candidates = span_candidates(plant.pk, month[0], month[-1], now)
        truth = span_truth(plant, month[0], month[-1], now)
        decided += [
            _forecast_at_decision(
                day_evidence(truth, day, None, {}), candidates, DECISIONS[-1], now
            )
            for day in month
        ]
    scored, errors = summed_errors(decided)
    return LiveScore(scored, errors.hours, round4(errors.absolute), round4(errors.metered))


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
    hours = daylight_hours(day, truth.location)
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


def daylight_hours(day: date, location: PlantConfiguration | Region) -> tuple[datetime, ...]:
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
