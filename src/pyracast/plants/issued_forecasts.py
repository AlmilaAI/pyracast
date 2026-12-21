from collections import defaultdict
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from functools import reduce
from operator import or_
from typing import TYPE_CHECKING, Any, TypedDict, cast
from zoneinfo import ZoneInfo

from django.contrib.postgres.expressions import ArraySubquery
from django.db.models import (
    Case,
    Exists,
    F,
    JSONField,
    OuterRef,
    Q,
    QuerySet,
    Subquery,
    Value,
    When,
)
from django.db.models.functions import Coalesce

from pyracast.forecasts.faults import DamagedStoredDataError, decoding, log_fault
from pyracast.forecasts.selection import ForecastOption, day_total, is_day_ahead
from pyracast.json_transforms import KeyTransform
from pyracast.plants.capacity import (
    Row,
    capacity_rows,
    capacity_rows_subquery,
    covering,
    decode_capacity_rows,
)
from pyracast.plants.forecast_archive import forecast_cutoff
from pyracast.plants.forecasting import stored_figure

from .models import (
    METHOD_SERIES,
    ForecastUpdateCallScope,
    ForecastUpdateState,
    ForecastUpdateStatus,
    MethodIssue,
    MethodIssueOrigin,
    MethodIssueRefusal,
    MethodIssueStatus,
    MethodIssueVersion,
    Plant,
    PlantConfiguration,
    PlantProductionPlan,
    ProductionPlanSource,
)

if TYPE_CHECKING:
    from django_stubs_ext import WithAnnotations


ISSUE_STALE_AFTER = timedelta(days=1, minutes=15)
_COMPARISON_FIGURE_FIELDS = (
    "plant_id",
    "version",
    "target_date",
    "origin",
    "slot_at",
    "issued_at",
    "payloads",
    "outage_scenarios",
)


@dataclass(frozen=True, slots=True)
class Issued:
    issue: MethodIssue

    @property
    def capacity(self) -> Row:
        return capacity_for_issue(self.issue)


class _IssueSummary(TypedDict):
    daylight: object
    complete: object
    energy_mwh: object


class _PlanIssueIds(TypedDict):
    live_issue_id: int | None
    historical_issue_ids: list[int]
    current_measurement_basis: str | None


def issue_at_current_basis() -> Q:
    return Q(
        plant__current_configuration__isnull=False,
        configuration__measurement_basis=F("plant__current_configuration__measurement_basis"),
    )


def _eligible_issues(
    plant_id: int, known_by: datetime, *, current_basis_only: bool = True
) -> QuerySet[MethodIssue]:
    issues = MethodIssue.objects.customer_visible().filter(
        plant_id=plant_id,
        origin=MethodIssueOrigin.LIVE,
        status=MethodIssueStatus.ISSUED,
        mode="paid",
        issued_at__lte=known_by,
    )
    return issues.filter(issue_at_current_basis()) if current_basis_only else issues


def _with_capacity(issues: QuerySet[MethodIssue]) -> QuerySet[MethodIssue]:
    return issues.select_related("capacity", "facts").annotate(
        pinned_rows=capacity_rows_subquery(OuterRef("capacity_id"))
    )


def capacity_rows_for_issue(issue: MethodIssue) -> tuple[Row, ...]:
    held = getattr(issue, "pinned_rows", None)
    return capacity_rows(issue.capacity) if held is None else decode_capacity_rows(held)


def capacity_for_issue(issue: MethodIssue) -> Row:
    return covering(capacity_rows_for_issue(issue), issue.target_date)


def capacity_rows_for_source(
    issue: MethodIssue, version: MethodIssueVersion | None = None
) -> tuple[Row, ...]:
    if version is None:
        return capacity_rows_for_issue(issue)
    held = getattr(version, "pinned_rows", None)
    return capacity_rows(version.capacity) if held is None else decode_capacity_rows(held)


def capacity_for_source(issue: MethodIssue, version: MethodIssueVersion | None = None) -> Row:
    return covering(capacity_rows_for_source(issue, version), issue.target_date)


def call_key_tuple(issue: MethodIssue, zone: str) -> tuple[datetime, datetime, str]:
    slot_local_day = issue.reference_at.astimezone(ZoneInfo(zone)).date()
    scope = (
        ForecastUpdateCallScope.TODAY
        if issue.target_date == slot_local_day
        else ForecastUpdateCallScope.AHEAD
    )
    return (issue.reference_at, issue.slot_at, scope)


def call_update_status(
    plant_id: int, call_key: tuple[datetime, datetime, str]
) -> tuple[str, datetime] | None:
    reference_at, slot_at, call_scope = call_key
    return (
        ForecastUpdateState.objects.filter(
            plant_id=plant_id,
            reference_at=reference_at,
            slot_at=slot_at,
            call_scope=call_scope,
        )
        .values_list("status", "available_at")
        .first()
    )


def issue_at_current_location() -> Q:
    return Q(
        configuration__latitude=F("plant__region__latitude"),
        configuration__longitude=F("plant__region__longitude"),
        configuration__timezone=F("plant__region__timezone"),
    )


def latest_current_issue_at(region_id: OuterRef) -> Subquery:
    issues = (
        MethodIssue.objects.customer_visible()
        .filter(
            issue_at_current_location(),
            plant__region_id=region_id,
            version__in=METHOD_SERIES,
            origin=MethodIssueOrigin.LIVE,
            status=MethodIssueStatus.ISSUED,
            mode="paid",
        )
        .order_by("-issued_at", "-pk")
    )
    return Subquery(issues.values("issued_at")[:1])


def issued_days(
    plant_id: int,
    first: date,
    last: date,
    *,
    known_by: datetime,
    slot_until: datetime | None = None,
) -> dict[date, Issued]:
    issues = (
        _eligible_issues(plant_id, known_by)
        .select_related("configuration")
        .filter(
            issue_at_current_location(),
            version__in=METHOD_SERIES,
            target_date__range=(first, last),
        )
    )
    if slot_until is not None:
        issues = issues.filter(slot_at__lte=slot_until)
    issues = issues.order_by("target_date", "-slot_at", "-issued_at", "-pk").distinct("target_date")
    return {issue.target_date: Issued(issue) for issue in _with_capacity(issues)}


def _version_summary_rows(
    plant_id: int,
    issue_ids: Collection[int],
    known_by: datetime,
    *,
    include_intervals: bool = False,
) -> dict[int, list[Any]]:
    if not issue_ids:
        return {}
    hourly = KeyTransform("60", "payloads")
    annotations: dict[str, Any] = {
        "daylight": KeyTransform("daylight", hourly),
        "complete": KeyTransform("complete", hourly),
        "energy_mwh": KeyTransform("energy_mwh", hourly),
    }
    if include_intervals:
        annotations["hourly_intervals"] = KeyTransform("intervals", hourly)
    rows = (
        MethodIssueVersion.objects.filter(
            plant_id=plant_id,
            issue_id__in=issue_ids,
            committed_at__lte=known_by,
        )
        .only("id", "issue_id", "version_number", "day_fingerprint", "committed_at")
        .annotate(**annotations)
        .order_by("issue_id", "-version_number")
    )
    by_issue: dict[int, list[Any]] = defaultdict(list)
    for row in rows:
        by_issue[row.issue_id].append(row)
    return by_issue


def _option_for_candidate(
    plant_id: int,
    issue: Any,
    version: Any | None,
    cutoffs: dict[tuple[int, date], datetime],
) -> ForecastOption | None:
    day = issue.target_date
    if issue.origin == MethodIssueOrigin.RETROSPECTIVE:
        return ForecastOption(
            issue.pk,
            issue.issued_at,
            day_ahead=True,
            slot_at=issue.slot_at,
            version_id=None,
            committed_at=issue.issued_at,
        )
    source = version if version is not None else issue
    try:
        total = _option_total(source, issue_id=issue.pk)
    except DamagedStoredDataError as damage:
        log_fault("plant", plant_id, day, "options", damage)
        return None
    configuration = cast(PlantConfiguration, issue.configuration)
    key = (configuration.pk, day)
    if key not in cutoffs:
        cutoffs[key] = forecast_cutoff(day - timedelta(days=1), configuration)
    return ForecastOption(
        issue.pk,
        issue.issued_at,
        is_day_ahead(issue.issued_at, cutoffs[key], by_approval=False),
        total,
        slot_at=issue.slot_at,
        version_id=None if version is None else version.pk,
        committed_at=issue.issued_at if version is None else version.committed_at,
    )


def _version_at_limit(versions: Sequence[Any], limit: datetime | None = None) -> Any | None:
    if limit is None:
        return versions[0] if versions else None
    for version in versions:
        if version.committed_at < limit:
            return version
    return None


def _resolve_version_at_limit(
    issue: Any, versions: Sequence[Any], limit: datetime | None = None
) -> tuple[Any, Any | None] | None:
    if limit is None:
        if issue.origin != MethodIssueOrigin.LIVE:
            return (issue, None)
        return (issue, _version_at_limit(versions))
    if issue.origin == MethodIssueOrigin.RETROSPECTIVE:
        return (issue, None) if issue.slot_at < limit else None
    if issue.slot_at >= limit or issue.issued_at >= limit:
        return None
    return (issue, _version_at_limit(versions, limit))


def _resolve_past_day_versions(
    day_issues: list[Any],
    versions_by_issue: Mapping[int, list[Any]],
    refusals_by_issue: Mapping[int, list[tuple[str, datetime]]],
    pending_calls: set[tuple[datetime, datetime, str]],
    excluded: set[int],
) -> list[tuple[Any, Any | None]]:
    live_issues = [row for row in day_issues if row.origin == MethodIssueOrigin.LIVE]

    fp_newest_commit: dict[str, datetime] = {}
    for row in live_issues:
        for ver in versions_by_issue.get(row.pk, ()):
            prev = fp_newest_commit.get(ver.day_fingerprint)
            if prev is None or ver.committed_at > prev:
                fp_newest_commit[ver.day_fingerprint] = ver.committed_at

    ordered_fps = sorted(fp_newest_commit.keys(), key=lambda fp: fp_newest_commit[fp], reverse=True)
    day_settled = not any(
        call_key_tuple(row, cast(PlantConfiguration, row.configuration).timezone) in pending_calls
        for row in live_issues
    )

    if day_settled and any(row.pk in excluded for row in live_issues):
        remaining = [row for row in live_issues if row.pk not in excluded]
        if not remaining:
            return [(row, None) for row in day_issues]
        return [
            (row, versions_by_issue[row.pk][0] if versions_by_issue.get(row.pk) else None)
            for row in remaining
        ]

    for index, fp in enumerate(ordered_fps):
        is_newest = index == 0
        resolved: list[tuple[Any, Any | None]] = []
        reached_count = 0
        blocked = False
        for row in live_issues:
            vers = versions_by_issue.get(row.pk, ())
            matched_ver = next((v for v in vers if v.day_fingerprint == fp), None)
            if matched_ver is not None:
                resolved.append((row, matched_ver))
                reached_count += 1
                continue
            refs = refusals_by_issue.get(row.pk, ())
            if any(ref_fp == fp for ref_fp, _ in refs):
                # Evicted at this fingerprint.
                continue
            latest_ver = vers[0] if vers else None
            latest_at = latest_ver.committed_at if latest_ver is not None else row.issued_at
            has_newer_refusal = any(ref_at > latest_at for _, ref_at in refs)
            if day_settled and is_newest and not has_newer_refusal:
                resolved.append((row, latest_ver))
                continue
            blocked = True
            break
        if not blocked and reached_count > 0:
            return resolved
    return [(row, None) for row in day_issues]


def issue_options(
    plant_id: int,
    target_dates: Collection[date],
    *,
    known_by: datetime,
    today: date,
    include_retrospective: bool = False,
    extra_pending_calls: Collection[tuple[datetime, datetime, str]]
    | Callable[[], Collection[tuple[datetime, datetime, str]]] = (),
    has_incidents_expr: Any | None = None,
    has_incidents_out: list[bool] | None = None,
    has_live_out: list[bool] | None = None,
    out_intervals: dict[tuple[int, int | None], list[dict[str, Any]]] | None = None,
) -> dict[date, tuple[ForecastOption, ...]]:
    hourly = KeyTransform("60", "payloads")
    candidates = _eligible_issues(plant_id, known_by).filter(
        (Q(target_date__gte=today) & issue_at_current_location())
        | Q(target_date__lt=today, issued_at__lt=F("cutoff_at")),
        version__in=METHOD_SERIES,
    )
    if include_retrospective and target_dates:
        candidates |= _retrospective_issues(
            plant_id, min(target_dates), max(target_dates), today, known_by=known_by
        )
    annotations: dict[str, Any] = {
        "daylight": KeyTransform("daylight", hourly),
        "complete": KeyTransform("complete", hourly),
        "energy_mwh": KeyTransform("energy_mwh", hourly),
        "has_versions": Exists(
            MethodIssueVersion.objects.filter(
                plant_id=plant_id,
                issue_id=OuterRef("pk"),
                committed_at__lte=known_by,
            )
        ),
    }
    if any(day < today for day in target_dates):
        annotations["has_settled_update"] = Exists(
            ForecastUpdateState.objects.filter(
                plant_id=plant_id,
                status__in=(ForecastUpdateStatus.REFUSED, ForecastUpdateStatus.FAILED),
                settled_at__lte=known_by,
            )
        )
    if has_incidents_expr is not None:
        annotations["has_incidents"] = has_incidents_expr
        annotations["hourly_intervals"] = Case(
            When(
                Q(target_date__lt=today, origin=MethodIssueOrigin.LIVE) & has_incidents_expr,
                then=KeyTransform("intervals", hourly),
            ),
            default=Value(None),
            output_field=JSONField(),
        )
    issues = list(
        candidates.select_related("configuration")
        .filter(target_date__in=target_dates)
        .only(
            "origin",
            "target_date",
            "reference_at",
            "slot_at",
            "issued_at",
            "configuration__timezone",
            "configuration__latitude",
            "configuration__longitude",
        )
        .annotate(**annotations)
        .order_by("target_date", "-slot_at", "-issued_at", "-pk")
    )
    if not issues:
        if has_live_out is not None:
            has_live_out.append(False)
        return {}
    has_inc = bool(getattr(issues[0], "has_incidents", True))
    if has_incidents_expr is not None and has_incidents_out is not None:
        has_incidents_out.append(has_inc)

    live_ids = [row.pk for row in issues if row.origin == MethodIssueOrigin.LIVE]
    if has_live_out is not None:
        has_live_out.append(bool(live_ids))
    versioned_live_ids = [
        row.pk
        for row in issues
        if row.origin == MethodIssueOrigin.LIVE and getattr(row, "has_versions", False)
    ]
    versions_by_issue = (
        _version_summary_rows(
            plant_id,
            versioned_live_ids,
            known_by,
            include_intervals=out_intervals is not None and has_inc,
        )
        if versioned_live_ids
        else {}
    )

    refusals_by_issue: dict[int, list[tuple[str, datetime]]] = defaultdict(list)
    pending_calls: set[tuple[datetime, datetime, str]] = set()
    excluded: set[int] = set()
    has_past = any(row.target_date < today for row in issues)
    if has_past and (versions_by_issue or getattr(issues[0], "has_settled_update", False)):
        resolved_extra = (
            extra_pending_calls() if callable(extra_pending_calls) else extra_pending_calls
        )
        if isinstance(resolved_extra, Mapping):
            for row in issues:
                key = call_key_tuple(row, cast(PlantConfiguration, row.configuration).timezone)
                decision = resolved_extra.get(key)
                if decision in (ForecastUpdateStatus.REFUSED, ForecastUpdateStatus.FAILED):
                    excluded.add(row.pk)
                elif decision is not None:
                    pending_calls.add(key)
        else:
            pending_calls.update(resolved_extra)
        for issue_id, day_fp, recorded_at in MethodIssueRefusal.objects.filter(
            plant_id=plant_id,
            issue_id__in=live_ids,
            recorded_at__lte=known_by,
        ).values_list("issue_id", "day_fingerprint", "recorded_at"):
            refusals_by_issue[issue_id].append((day_fp, recorded_at))
        if not isinstance(resolved_extra, Mapping):
            states = ForecastUpdateState.objects.filter(
                Q(settled_at__isnull=True) | Q(settled_at__lte=known_by), plant_id=plant_id
            )
            for ref_at, slot_at, scope, status, targets in states.values_list(
                "reference_at", "slot_at", "call_scope", "status", "target_issues"
            ):
                if status in (ForecastUpdateStatus.FAILED, ForecastUpdateStatus.REFUSED):
                    excluded.update(pk for pk, _ in targets)
                else:
                    pending_calls.add((ref_at, slot_at, scope))

    grouped_by_day: defaultdict[date, list[Any]] = defaultdict(list)
    for row in issues:
        grouped_by_day[row.target_date].append(row)

    cutoffs: dict[tuple[int, date], datetime] = {}
    by_day: dict[date, tuple[ForecastOption, ...]] = {}
    for day, day_issues in grouped_by_day.items():
        if day < today:
            pairs = _resolve_past_day_versions(
                day_issues, versions_by_issue, refusals_by_issue, pending_calls, excluded
            )
        else:
            pairs = [
                resolved
                for row in day_issues
                if (resolved := _resolve_version_at_limit(row, versions_by_issue.get(row.pk, ())))
                is not None
            ]
        options: list[ForecastOption] = []
        for row, version in pairs:
            opt = _option_for_candidate(plant_id, row, version, cutoffs)
            if opt is not None:
                options.append(opt)
                if out_intervals is not None and day < today:
                    source = version if version is not None else row
                    raw_intervals = getattr(source, "hourly_intervals", None)
                    if isinstance(raw_intervals, list):
                        out_intervals[(opt.forecast_id, opt.version_id)] = raw_intervals
        if options:
            by_day[day] = tuple(options)
    return by_day


def _option_total(row: Any, *, issue_id: int | None = None) -> float | None:
    with decoding("method_issue", row.pk if issue_id is None else issue_id):
        summary = {"complete": row.complete, "energy_mwh": row.energy_mwh}
        _check_summary(summary)
        daylight = row.daylight
        if daylight is not None:
            if not isinstance(daylight, dict) or not isinstance(daylight["status"], str):
                raise TypeError("A stored daylight summary has an invalid shape.")
            _check_summary(daylight)
        return day_total(summary | {"daylight": daylight})


def _check_summary(summary: Mapping[str, object]) -> None:
    if not isinstance(summary["complete"], bool):
        raise TypeError("A stored summary needs a completeness flag.")
    energy = stored_figure(summary.get("energy_mwh"))
    if energy is not None and energy < 0:
        raise ValueError("Stored forecast energy must be nonnegative.")


def issues_by_id(plant_id: int, ids: Collection[int]) -> dict[int, MethodIssue]:
    if not ids:
        return {}
    return _with_capacity(
        MethodIssue.objects.customer_visible()
        .filter(plant_id=plant_id)
        .select_related("configuration")
    ).in_bulk(ids)


def versions_by_id(plant_id: int, ids: Collection[int]) -> dict[int, MethodIssueVersion]:
    if not ids:
        return {}
    return cast(
        dict[int, MethodIssueVersion],
        MethodIssueVersion.objects.filter(plant_id=plant_id)
        .select_related("capacity")
        .annotate(pinned_rows=capacity_rows_subquery(OuterRef("capacity_id")))
        .in_bulk(ids),
    )


def comparison_issues_by_id(
    plant_id: int, ids: Collection[int], *, with_overlay_fields: bool = False
) -> dict[int, MethodIssue]:
    if not ids:
        return {}
    qs = MethodIssue.objects.customer_visible().filter(plant_id=plant_id)
    if with_overlay_fields:
        return cast(
            dict[int, MethodIssue],
            qs.select_related("configuration", "capacity")
            .annotate(pinned_rows=capacity_rows_subquery(OuterRef("capacity_id")))
            .only(
                *_COMPARISON_FIGURE_FIELDS,
                "steps",
                "configuration",
                "capacity",
            )
            .in_bulk(ids),
        )
    return qs.only(*_COMPARISON_FIGURE_FIELDS).in_bulk(ids)


def day_ahead_issues(
    plant_id: int,
    cutoffs: Mapping[date, datetime],
    *,
    current_basis_only: bool = True,
) -> dict[date, MethodIssue]:
    if not cutoffs:
        return {}
    made_by_cutoff = reduce(
        or_, (Q(target_date=day, issued_at__lte=cutoff) for day, cutoff in cutoffs.items())
    )
    issues = (
        _eligible_issues(plant_id, max(cutoffs.values()), current_basis_only=current_basis_only)
        .filter(made_by_cutoff, version__in=METHOD_SERIES)
        .only(*_COMPARISON_FIGURE_FIELDS)
        .order_by("target_date", "-slot_at", "-issued_at", "-pk")
        .distinct("target_date")
    )
    return {issue.target_date: issue for issue in issues}


def _plan_candidates(known_by: datetime) -> QuerySet[MethodIssue]:
    return MethodIssue.objects.customer_visible().filter(
        status=MethodIssueStatus.ISSUED,
        version__in=METHOD_SERIES,
        mode="paid",
        issued_at__lte=known_by,
    )


def _live_plan_candidates(candidates: QuerySet[MethodIssue]) -> QuerySet[MethodIssue]:
    return candidates.filter(
        origin=MethodIssueOrigin.LIVE,
        issued_at__lt=F("cutoff_at"),
    ).order_by("-issued_at", "-slot_at", "-pk")


def _historical_plan_candidates(candidates: QuerySet[MethodIssue]) -> QuerySet[MethodIssue]:
    return candidates.filter(
        Q(diagnostics__contains={"configuration_assumed": True})
        | Q(diagnostics__contains={"configuration_assumed": False}),
        origin=MethodIssueOrigin.RETROSPECTIVE,
        inputs__has_key="target_runs",
    ).order_by("-slot_at", "-issued_at", "-pk")


def plans_with_issue_ids(
    plant: Plant, first: date, last: date, *, known_by: datetime
) -> tuple[WithAnnotations[PlantProductionPlan, _PlanIssueIds], ...]:
    candidates = _plan_candidates(known_by).filter(
        plant_id=OuterRef("plant_id"),
        target_date=OuterRef("target_date"),
        configuration__measurement_basis=OuterRef("measurement_basis"),
    )
    live = _live_plan_candidates(candidates).filter(issued_at__lte=OuterRef("decision_at"))
    historical = _historical_plan_candidates(candidates).filter(
        slot_at__lte=OuterRef("decision_at")
    )
    rows = (
        PlantProductionPlan.objects.filter(
            plant=plant,
            source=ProductionPlanSource.COMPANY,
            target_date__range=(first, last),
            decision_at__lte=known_by,
            recorded_at__lte=known_by,
        )
        .order_by("target_date", "-decision_at", "-pk")
        .distinct("target_date")
        .annotate(
            live_issue_id=Subquery(live.values("pk")[:1]),
            historical_issue_ids=ArraySubquery(historical.values("pk")),
            current_measurement_basis=F("plant__current_configuration__measurement_basis"),
        )
    )
    return tuple(rows)


def official_plan_issue_ids(
    plant_id: int, cutoffs: Mapping[date, tuple[datetime, str]], *, known_by: datetime
) -> tuple[dict[date, list[int]], dict[date, list[int]]]:
    if not cutoffs:
        return {}, {}
    candidates = _plan_candidates(known_by).filter(
        plant_id=plant_id,
        target_date__in=cutoffs,
        configuration__measurement_basis__in={basis for _, basis in cutoffs.values()},
    )
    live: defaultdict[date, list[int]] = defaultdict(list)
    for day, basis, issued_at, pk in _live_plan_candidates(candidates).values_list(
        "target_date", "configuration__measurement_basis", "issued_at", "pk"
    ):
        cutoff, verified_basis = cutoffs[day]
        if basis == verified_basis and issued_at <= cutoff:
            live[day].append(pk)
    historical: defaultdict[date, list[int]] = defaultdict(list)
    for day, basis, slot_at, pk in _historical_plan_candidates(candidates).values_list(
        "target_date", "configuration__measurement_basis", "slot_at", "pk"
    ):
        cutoff, verified_basis = cutoffs[day]
        if basis == verified_basis and slot_at <= cutoff:
            historical[day].append(pk)
    return dict(live), dict(historical)


def plan_replay_issues(plant_id: int, ids: Collection[int]) -> QuerySet[MethodIssue]:
    return (
        MethodIssue.objects.customer_visible()
        .filter(plant_id=plant_id, pk__in=ids)
        .select_related("facts")
        .only(
            "plant_id",
            "target_date",
            "reference_at",
            "inputs",
            "diagnostics",
            "mode",
            "facts__altitude_m",
        )
    )


def retrospective_days(
    plant_id: int, first: date, last: date, today: date
) -> dict[date, MethodIssue]:
    issues = (
        _with_capacity(_retrospective_issues(plant_id, first, last, today))
        .select_related("configuration")
        .defer("steps", "stages", "outage_scenarios")
        .distinct("target_date")
    )
    return {issue.target_date: issue for issue in issues}


def _retrospective_issues(
    plant_id: int, first: date, last: date, today: date, *, known_by: datetime | None = None
) -> QuerySet[MethodIssue]:
    paid_issues = MethodIssue.objects.customer_visible().filter(
        issue_at_current_basis(),
        plant_id=plant_id,
        status=MethodIssueStatus.ISSUED,
        mode="paid",
        version__in=METHOD_SERIES,
    )
    if known_by is not None:
        paid_issues = paid_issues.filter(issued_at__lte=known_by)
    first_live_day = (
        paid_issues.filter(origin=MethodIssueOrigin.LIVE, issued_at__lt=F("cutoff_at"))
        .order_by("target_date")
        .values("target_date")[:1]
    )
    return paid_issues.filter(
        origin=MethodIssueOrigin.RETROSPECTIVE,
        target_date__range=(first, min(last, today - timedelta(days=1))),
        target_date__lt=Coalesce(Subquery(first_live_day), Value(today)),
    ).order_by("target_date", "-slot_at", "-issued_at", "-pk")


def issue_is_stale(issue: MethodIssue, now: datetime) -> bool:
    return now - issue.issued_at > ISSUE_STALE_AFTER
