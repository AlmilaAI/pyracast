"""The live forecast standing before KGÜP filing, independent of plans and readings."""

from collections import defaultdict
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta
from functools import partial
from typing import Literal

from pyracast.epias import TIMEZONE as MARKET_ZONE
from pyracast.incidents.evidence import (
    IncidentEvidence,
    plant_incident_revisions,
    select_incidents,
    select_incidents_from_revisions,
)
from pyracast.incidents.models import IncidentRevision
from pyracast.local_time import local_day_bounds
from pyracast.method_forecasts.as_issued_reads import publication_times
from pyracast.method_forecasts.other_figure import current_outage_figure
from pyracast.plants.comparison_figure import comparison_figure, parse_figure_intervals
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
    late: bool = False


def _rounds(
    issues: Sequence[MethodIssue], shown: Mapping[int, datetime], now: datetime
) -> dict[date, list[_Round]]:
    eligible: defaultdict[date, list[_Round]] = defaultdict(list)
    late: dict[date, list[_Round]] = {}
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
            late.setdefault(day, [_Round(issue.pk, ready, late=True)])
    # Only classify a late round when the desk had no pre-filing publication.
    return late | dict(eligible)


def _standing(
    plant_id: int, rounds: Mapping[date, list[_Round]], now: datetime, copies: bool
) -> dict[date, list[_Round]]:
    # Rank rounds before looking at revisions. Only trial copy checks need replaced figures.
    if not copies:
        rounds = {day: rows[:1] for day, rows in rounds.items()}
    deadlines = {
        row.issue_id: local_day_bounds(day, MARKET_ZONE.key)[0]
        if row.late
        else plan_submission_deadline(day)
        for day, rows in rounds.items()
        for row in rows
    }
    revisions = (
        MethodIssueVersion.objects.filter(
            plant_id=plant_id, issue_id__in=deadlines, committed_at__lte=now
        )
        .order_by("issue_id", "-version_number")
        .values_list("issue_id", "pk", "committed_at")
    )
    versions: defaultdict[int, list[tuple[int, datetime]]] = defaultdict(list)
    for issue_id, pk, committed in revisions:
        if (copies or issue_id not in versions) and committed < deadlines[issue_id]:
            versions[issue_id].append((pk, committed))
    result: dict[date, list[_Round]] = {}
    for day, rows in rounds.items():
        options: list[_Round] = []
        for row in rows:
            options.extend(
                replace(row, shown=max(row.shown, committed), version_id=pk)
                for pk, committed in versions[row.issue_id]
            )
            options.append(row)
        result[day] = options if copies and not rows[0].late else options[:1]
    return result


def _option(
    plant: Plant,
    issue: MethodIssue,
    version: MethodIssueVersion | None,
    incidents: tuple[IncidentEvidence, ...] | None,
    limit: datetime,
    *,
    allow_partial: bool = False,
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
    # Forecast callers (allow_partial=True) also preserve valid hours on stored partial days
    # while sales scoring keeps incomplete days excluded.
    if figure.reason is not None and not (allow_partial and figure.intervals):
        if not figure.updating:
            return None
        stored = comparison_figure(
            issue, context="kgup_forecast", resolution_minutes=60, version=version
        )
        if stored.reason is not None:
            return None
    parsed = parse_figure_intervals(
        plant.pk, issue.target_date, figure, target_minutes=60, context="kgup_forecast"
    )
    intervals = {key: value for key, value in parsed.items() if value is not None}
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


def _visible_states(
    rounds: Sequence[_Round],
    revisions: Mapping[int, Sequence[IncidentRevision]],
    limit: datetime,
    check_copies: bool,
) -> Iterator[tuple[_Round, datetime]]:
    chosen = rounds[0]
    if chosen.late or not check_copies:
        yield chosen, chosen.shown if chosen.late else limit
        return

    # A higher-ranked publication replaces every lower-ranked one immediately,
    # even when the latter has a revision committed at the same instant or later.
    first = min(row.shown for row in rounds)
    changes = {
        rev.created_at
        for history in revisions.values()
        for rev in history
        if first < rev.created_at <= limit
    }
    before = limit + datetime.resolution
    for row in rounds:
        if row.shown >= before:
            continue
        times = {row.shown} | {at for at in changes if row.shown < at < before}
        newest, *earlier = sorted(times, reverse=True)
        yield row, limit if row is chosen else newest
        for at in earlier:
            yield row, at
        before = row.shown


def _issued_day(
    plant: Plant,
    rounds: Sequence[_Round],
    bases: Mapping[int, MethodIssue],
    versions: Mapping[int, MethodIssueVersion],
    revisions: Mapping[int, Sequence[IncidentRevision]],
    limit: datetime,
    recalculated: bool,
    check_copies: bool,
    *,
    allow_partial: bool = False,
    day_incidents: tuple[IncidentEvidence, ...] | None = None,
) -> KgupDay:
    chosen = rounds[0]
    day = bases[chosen.issue_id].target_date
    start, end = local_day_bounds(day, MARKET_ZONE.key)
    options: list[ForecastOption] = []
    for row, at in _visible_states(rounds, revisions, limit, check_copies):
        issue = bases[row.issue_id]
        version = versions[row.version_id] if row.version_id is not None else None
        if provisional_record_days(issue, version) is not None:
            if row is chosen:
                return KgupDay(day, "provisional_forecast", recalculated, chosen.shown)
            continue
        incidents = (
            day_incidents
            if day_incidents is not None
            else (
                select_incidents_from_revisions(revisions, start, end, at)
                if revisions and not row.late
                else None
            )
        )
        option = _option(plant, issue, version, incidents, at, allow_partial=allow_partial)
        if option is None:
            if not options:
                return KgupDay(day, "invalid_forecast", recalculated, chosen.shown)
        elif all(option.intervals != other.intervals for other in options):
            options.append(option)
    if chosen.late:
        return KgupDay(day, "live_late", recalculated, chosen.shown)
    return KgupDay(day, "live_on_time", recalculated, chosen.shown, options[0], tuple(options[1:]))


def kgup_forecast_days(
    plant: Plant,
    first: date,
    last: date,
    now: datetime,
    *,
    check_copies: bool = False,
    allow_partial: bool = False,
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
    rounds = _rounds(issues, shown, now)
    standing = _standing(plant.pk, rounds, now, check_copies)
    recalculated = set(
        MethodIssue.objects.filter(
            plant=plant,
            origin=MethodIssueOrigin.RETROSPECTIVE,
            target_date__range=(first, last),
            issued_at__lte=now,
        ).values_list("target_date", flat=True)
    )
    single_day = first == last and not check_copies
    revisions: Mapping[int, Sequence[IncidentRevision]] = {}
    single_incidents: tuple[IncidentEvidence, ...] | None = None
    if single_day:
        if first in standing and not standing[first][0].late:
            single_limit = min(now, plan_submission_deadline(first) - datetime.resolution)
            start, end = local_day_bounds(first, MARKET_ZONE.key)
            single_incidents = select_incidents(plant.pk, start, end, single_limit)
    elif standing:
        revisions = plant_incident_revisions(
            plant.pk, min(now, plan_submission_deadline(last) - datetime.resolution)
        )
    has_incidents = bool(single_incidents) or bool(revisions)
    picks = [row for rows in standing.values() for row in rows]
    bases = comparison_issues_by_id(
        plant.pk, {row.issue_id for row in picks}, with_overlay_fields=has_incidents
    )
    versions = versions_by_id(
        plant.pk, {row.version_id for row in picks if row.version_id is not None}
    )
    if has_incidents:
        load_counted_losses(plant.pk, [*bases.values(), *versions.values()])
    days: dict[date, KgupDay] = {}
    for offset in range((last - first).days + 1):
        day = first + timedelta(days=offset)
        recalc = day in recalculated
        if day not in standing:
            days[day] = KgupDay(day, "recalculated" if recalc else "missing", recalc)
            continue
        limit = min(now, plan_submission_deadline(day) - datetime.resolution)
        days[day] = _issued_day(
            plant,
            standing[day],
            bases,
            versions,
            revisions,
            limit,
            recalc,
            check_copies,
            allow_partial=allow_partial,
            day_incidents=single_incidents if single_day else None,
        )
    return days
