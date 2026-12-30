"""The live forecast standing before KGÜP filing, independent of plans and readings."""

from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from functools import partial
from typing import Literal

from pyracast.epias import TIMEZONE as MARKET_ZONE
from pyracast.incidents.evidence import (
    IncidentEvidence,
    plant_incident_revisions,
    select_incidents_from_revisions,
)
from pyracast.local_time import local_day_bounds
from pyracast.method_forecasts.as_issued_reads import publication_times
from pyracast.method_forecasts.other_figure import current_outage_figure
from pyracast.plants.compared_hours import decimal_interval_values
from pyracast.plants.comparison_figure import comparison_figure
from pyracast.plants.forecast_selection import ForecastOption
from pyracast.plants.incident_forecasts import load_counted_losses
from pyracast.plants.issued_forecasts import (
    comparison_issues_by_id,
    live_issue_rounds,
    versions_by_id,
)
from pyracast.plants.method_outlook import provisional_record_days
from pyracast.plants.models import MethodIssue, MethodIssueOrigin, MethodIssueVersion, Plant
from pyracast.plants.plan_source import plan_submission_deadline
from pyracast.plants.present_version import of_another_version, reserve

type Status = Literal[
    "live_on_time",
    "live_late",
    "recalculated",
    "missing",
    "invalid_forecast",
    "provisional_forecast",
]


@dataclass(frozen=True, slots=True)
class KgupDay:
    day: date
    status: Status
    has_recalculated: bool
    available_at: datetime | None = None
    selected: ForecastOption | None = None
    alternatives: tuple[ForecastOption, ...] = ()

    @property
    def forecast(self) -> dict[datetime, float]:
        if self.selected is None or self.selected.intervals is None:
            return {}
        return {start: float(value) for (start, _), value in self.selected.intervals.items()}


@dataclass(frozen=True, slots=True)
class _Round:
    issue_id: int
    shown: datetime
    version_id: int | None = None


def _rounds(
    issues: Sequence[MethodIssue], shown: Mapping[int, datetime], now: datetime
) -> tuple[dict[date, list[_Round]], dict[date, datetime]]:
    eligible: defaultdict[date, list[_Round]] = defaultdict(list)
    late: dict[date, datetime] = {}
    for issue in issues:
        day = issue.target_date
        published = shown.get(issue.pk)
        if published is None:
            continue
        ready = max(issue.reference_at, issue.slot_at, published)
        if ready > now:
            continue
        if ready < plan_submission_deadline(day):
            eligible[day].append(_Round(issue.pk, ready))
        elif ready.astimezone(MARKET_ZONE).date() < day:
            late.setdefault(day, ready)
    return dict(eligible), late


def _standing(
    plant_id: int, rounds: Mapping[date, list[_Round]], now: datetime, copies: bool
) -> dict[date, list[_Round]]:
    # Rank rounds before looking at revisions. Only trial copy checks need replaced figures.
    if not copies:
        rounds = {day: rows[:1] for day, rows in rounds.items()}
    days = {row.issue_id: day for day, rows in rounds.items() for row in rows}
    revisions = (
        MethodIssueVersion.objects.filter(
            plant_id=plant_id, issue_id__in=days, committed_at__lte=now
        )
        .order_by("issue_id", "-version_number")
        .values_list("issue_id", "pk", "committed_at")
    )
    versions: defaultdict[int, list[tuple[int, datetime]]] = defaultdict(list)
    for issue_id, pk, committed in revisions:
        if (copies or issue_id not in versions) and committed < plan_submission_deadline(
            days[issue_id]
        ):
            versions[issue_id].append((pk, committed))
    result: dict[date, list[_Round]] = {}
    for day, rows in rounds.items():
        options: list[_Round] = []
        for row in rows:
            options.extend(
                _Round(row.issue_id, max(row.shown, committed), pk)
                for pk, committed in versions[row.issue_id]
            )
            options.append(row)
        result[day] = options if copies else options[:1]
    return result


def _option(
    plant: Plant,
    issue: MethodIssue,
    version: MethodIssueVersion | None,
    incidents: tuple[IncidentEvidence, ...] | None,
    limit: datetime,
) -> ForecastOption | None:
    figure = comparison_figure(
        issue,
        context="kgup_forecast",
        resolution_minutes=60,
        version=version,
        plant=plant,
        now=limit,
        overlays=tuple(row for row in incidents or () if row.stops_plant or row.effect_unknown),
        losses=incidents,
        replay=partial(current_outage_figure, pinned_capacity=True),
    )
    # A pending loss can hide the daily total while unaffected hours remain visible.
    if figure.reason is not None:
        if not figure.updating:
            return None
        stored = comparison_figure(
            issue, context="kgup_forecast", resolution_minutes=60, version=version
        )
        if stored.reason is not None:
            return None
    intervals = decimal_interval_values(figure.intervals)
    if not intervals:
        return None
    return ForecastOption(
        forecast_id=issue.pk,
        fetched_at=issue.issued_at,
        day_ahead=True,
        intervals=intervals,
        slot_at=issue.slot_at,
        version_id=figure.forecast_version_id,
        committed_at=figure.committed_at,
    )


def _issued_day(
    plant: Plant,
    rounds: Sequence[_Round],
    bases: Mapping[int, MethodIssue],
    versions: Mapping[int, MethodIssueVersion],
    incidents: tuple[IncidentEvidence, ...] | None,
    limit: datetime,
    recalculated: bool,
) -> KgupDay:
    chosen = rounds[0]
    day = bases[chosen.issue_id].target_date
    options: list[ForecastOption] = []
    for row in rounds:
        issue = bases[row.issue_id]
        version = versions[row.version_id] if row.version_id is not None else None
        if provisional_record_days(issue, version) is not None:
            if not options:
                return KgupDay(day, "provisional_forecast", recalculated, chosen.shown)
            continue
        option = _option(plant, issue, version, incidents, limit)
        if option is not None:
            options.append(option)
        elif not options:
            return KgupDay(day, "invalid_forecast", recalculated, chosen.shown)
    return KgupDay(day, "live_on_time", recalculated, chosen.shown, options[0], tuple(options[1:]))


def kgup_forecast_days(
    plant: Plant, first: date, last: date, now: datetime, *, check_copies: bool = False
) -> dict[date, KgupDay]:
    issues = [
        row
        for row in live_issue_rounds(plant.pk, first, last, known_by=now)
        .filter(~of_another_version(), ~reserve(), reference_at__lte=now, slot_at__lte=now)
        .only("target_date", "reference_at", "slot_at", "issued_at")
        if row.reference_at.astimezone(MARKET_ZONE).date()
        == row.slot_at.astimezone(MARKET_ZONE).date()
        == row.target_date - timedelta(days=1)
    ]
    shown = publication_times(plant.pk, issues, require_evidence=True)
    eligible, late = _rounds(issues, shown, now)
    standing = _standing(plant.pk, eligible, now, check_copies)
    recalculated = set(
        MethodIssue.objects.filter(
            plant=plant,
            origin=MethodIssueOrigin.RETROSPECTIVE,
            target_date__range=(first, last),
            issued_at__lte=now,
        ).values_list("target_date", flat=True)
    )
    revisions = plant_incident_revisions(
        plant.pk, min(now, plan_submission_deadline(last) - datetime.resolution)
    )
    picks = [row for rows in standing.values() for row in rows]
    bases = comparison_issues_by_id(
        plant.pk, {row.issue_id for row in picks}, with_overlay_fields=bool(revisions)
    )
    versions = versions_by_id(
        plant.pk, {row.version_id for row in picks if row.version_id is not None}
    )
    if revisions:
        load_counted_losses(plant.pk, [*bases.values(), *versions.values()])
    days: dict[date, KgupDay] = {}
    for offset in range((last - first).days + 1):
        day = first + timedelta(days=offset)
        recalc = day in recalculated
        if day not in standing:
            status: Status = "live_late" if day in late else "recalculated" if recalc else "missing"
            days[day] = KgupDay(day, status, recalc, late.get(day))
            continue
        limit = min(now, plan_submission_deadline(day) - datetime.resolution)
        start, end = local_day_bounds(day, MARKET_ZONE.key)
        incidents = (
            select_incidents_from_revisions(revisions, start, end, limit) if revisions else None
        )
        days[day] = _issued_day(plant, standing[day], bases, versions, incidents, limit, recalc)
    return days
