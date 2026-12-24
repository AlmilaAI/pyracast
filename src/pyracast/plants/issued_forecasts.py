from collections import defaultdict
from collections.abc import Callable, Collection, Hashable, Iterator, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta
from decimal import Decimal
from functools import reduce
from operator import or_
from typing import Any, cast
from zoneinfo import ZoneInfo

from django.db.models import (
    Case,
    Exists,
    F,
    JSONField,
    Min,
    OuterRef,
    Q,
    QuerySet,
    Subquery,
    Value,
    When,
)
from django.db.models.functions import Coalesce

from pyracast.epias import TIMEZONE as MARKET_ZONE
from pyracast.json_transforms import KeyTransform
from pyracast.plants.capacity import (
    Row,
    capacity_rows,
    capacity_rows_subquery,
    covering,
    decode_capacity_rows,
)
from pyracast.plants.compared_hours import decimal_interval_values
from pyracast.plants.forecast_selection import (
    ForecastOption,
    IntervalEnergies,
    day_total,
    is_day_ahead,
)
from pyracast.plants.forecasting import stored_figure
from pyracast.plants.incident_forecasts import (
    FalseZeros,
    decode_false_zeros,
    every_false_zeros_subquery,
)
from pyracast.stored_data import DamagedStoredDataError, decoding, log_fault
from pyracast.update_clock import MORNING_UTC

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
    PlantConfiguration,
)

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
    "diagnostics",
)

_FIGURE_COLUMNS = ("payloads", "outage_scenarios", "steps", "stages", "diagnostics")


@dataclass(frozen=True, slots=True)
class Issued:
    issue: MethodIssue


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


def _forward_eligible_issues(
    plant_id: int,
    first: date,
    last: date,
    *,
    known_by: datetime,
    slot_until: datetime | None = None,
) -> QuerySet[MethodIssue]:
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
    return issues.order_by("target_date", "-slot_at", "-issued_at", "-pk").distinct("target_date")


def issued_days(
    plant_id: int,
    first: date,
    last: date,
    *,
    known_by: datetime,
    slot_until: datetime | None = None,
) -> dict[date, Issued]:
    issues = _forward_eligible_issues(
        plant_id,
        first,
        last,
        known_by=known_by,
        slot_until=slot_until,
    )
    return {issue.target_date: Issued(issue) for issue in _with_capacity(issues)}


def _version_summary_rows(
    plant_id: int,
    issue_ids: Collection[int],
    known_by: datetime,
    *,
    include_intervals: bool = False,
    include_quarter_intervals: bool = False,
    versions_out: dict[int, MethodIssueVersion] | None = None,
) -> dict[int, list[Any]]:
    if versions_out is not None:
        full_rows = (
            MethodIssueVersion.objects.filter(
                plant_id=plant_id,
                issue_id__in=issue_ids,
                committed_at__lte=known_by,
            )
            .only(
                "id",
                "issue_id",
                "capacity_id",
                "version_number",
                "day_fingerprint",
                "committed_at",
                "payloads",
                "steps",
                "diagnostics",
            )
            .annotate(pinned_rows=capacity_rows_subquery(OuterRef("capacity_id")))
            .order_by("issue_id", "-version_number")
        )
        by_issue: dict[int, list[Any]] = defaultdict(list)
        for full_row in full_rows:
            versions_out[full_row.pk] = full_row
            by_issue[full_row.issue_id].append(full_row)
        return by_issue
    hourly = KeyTransform("60", "payloads")
    annotations: dict[str, Any] = {
        "daylight": KeyTransform("daylight", hourly),
        "complete": KeyTransform("complete", hourly),
        "energy_mwh": KeyTransform("energy_mwh", hourly),
    }
    if include_intervals:
        annotations["hourly_intervals"] = KeyTransform("intervals", hourly)
        if include_quarter_intervals:
            quarter = KeyTransform("15", "payloads")
            annotations["quarter_intervals"] = KeyTransform("intervals", quarter)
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
    by_issue = defaultdict(list)
    for row in rows:
        by_issue[row.issue_id].append(row)
    return by_issue


def _parse_option_intervals(
    source: Any,
    *,
    resolution_minutes: int,
    attr: str,
) -> dict[tuple[datetime, datetime], Decimal] | None:
    if hasattr(source, attr):
        raw = getattr(source, attr)
    else:
        payloads = getattr(source, "payloads", None)
        block = payloads.get(str(resolution_minutes)) if isinstance(payloads, Mapping) else None
        raw = block.get("intervals") if isinstance(block, Mapping) else None
    if raw is None:
        return None
    return decimal_interval_values(raw, resolution_minutes=resolution_minutes)


def _option_for_candidate(
    plant_id: int,
    issue: Any,
    version: Any | None,
    zones: dict[str, ZoneInfo],
    *,
    load_intervals: bool = False,
    include_quarter_intervals: bool = False,
    quarter_intervals_out: dict[tuple[int, int | None], IntervalEnergies] | None = None,
) -> ForecastOption | None:
    day = issue.target_date
    source = version if version is not None else issue
    intervals: dict[tuple[datetime, datetime], Decimal] | None = (
        _parse_option_intervals(source, resolution_minutes=60, attr="hourly_intervals")
        if load_intervals
        else None
    )
    if issue.origin == MethodIssueOrigin.RETROSPECTIVE:
        opt = ForecastOption(
            issue.pk,
            issue.issued_at,
            day_ahead=True,
            intervals=intervals,
            slot_at=issue.slot_at,
            version_id=None,
            committed_at=issue.issued_at,
        )
    else:
        try:
            _option_total(source, issue_id=issue.pk)
        except DamagedStoredDataError as damage:
            log_fault("plant", plant_id, day, "options", damage)
            return None
        configuration = cast(PlantConfiguration, issue.configuration)
        tz_name = configuration.timezone
        zone = zones.get(tz_name)
        if zone is None:
            zone = ZoneInfo(tz_name)
            zones[tz_name] = zone
        day_ahead = is_day_ahead(issue.slot_at, day, zone)
        opt = ForecastOption(
            issue.pk,
            issue.issued_at,
            day_ahead,
            intervals,
            slot_at=issue.slot_at,
            version_id=None if version is None else version.pk,
            committed_at=issue.issued_at if version is None else version.committed_at,
        )
    if (
        load_intervals
        and include_quarter_intervals
        and quarter_intervals_out is not None
        and (opt.forecast_id, opt.version_id) not in quarter_intervals_out
    ):
        quarter = _parse_option_intervals(source, resolution_minutes=15, attr="quarter_intervals")
        if quarter is not None:
            quarter_intervals_out[(opt.forecast_id, opt.version_id)] = quarter
    return opt


def _resolve_plan_day_candidates(
    day: date,
    day_issues: Sequence[Any],
    versions_by_issue: Mapping[int, list[Any]],
    limit: datetime,
) -> list[tuple[Any, Any | None]]:
    previous_day = day - timedelta(days=1)
    resolved: list[tuple[Any, Any | None]] = []
    for row in day_issues:
        if row.slot_at is None or row.slot_at.astimezone(MARKET_ZONE).date() != previous_day:
            continue
        pair = _resolve_version_at_limit(row, versions_by_issue.get(row.pk, ()), limit)
        if pair is not None:
            resolved.append(pair)
    return resolved


def _replaced_before_limit(used: Any | None, versions: Sequence[Any]) -> Iterator[Any | None]:
    """What the forecast said before the version that is used, newest first; None is the issue."""
    if used is not None:
        yield from versions[versions.index(used) + 1 :]
        yield None


def _version_before_limit(versions: Sequence[Any], limit: datetime) -> Any | None:
    for version in versions:
        if version.committed_at < limit:
            return version
    return None


def _resolve_version_at_limit(
    issue: Any, versions: Sequence[Any], limit: datetime
) -> tuple[Any, Any | None] | None:
    if issue.origin == MethodIssueOrigin.RETROSPECTIVE:
        return (issue, None) if issue.slot_at < limit else None
    if issue.slot_at >= limit or issue.issued_at >= limit:
        return None
    return (issue, _version_before_limit(versions, limit))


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
    retrospective_only: bool = False,
    include_quarter_intervals: bool = False,
    plan_day_limits: Mapping[date, datetime]
    | Callable[[Collection[date]], Mapping[date, datetime]]
    | None = None,
    pre_deadline_out: dict[date, tuple[ForecastOption, ...]] | None = None,
    replaced_out: dict[date, tuple[ForecastOption, ...]] | None = None,
    quarter_intervals_out: dict[tuple[int, int | None], IntervalEnergies] | None = None,
    extra_pending_calls: Collection[tuple[datetime, datetime, str]]
    | Callable[[], Collection[tuple[datetime, datetime, str]]] = (),
    has_incidents_expr: Any | None = None,
    has_incidents_out: list[bool] | None = None,
    false_zeros_out: list[FalseZeros] | None = None,
    retrospective_rows_out: dict[int, MethodIssue] | None = None,
    versions_out: dict[int, MethodIssueVersion] | None = None,
) -> dict[date, tuple[ForecastOption, ...]]:
    if not target_dates:
        return {}
    if retrospective_only:
        candidates = _retrospective_issues(
            plant_id, min(target_dates), max(target_dates), today, known_by=known_by
        )
    else:
        candidates = _eligible_issues(plant_id, known_by).filter(
            (Q(target_date__gte=today) & issue_at_current_location())
            | _issued_before_past_daylight(today),
            version__in=METHOD_SERIES,
        )
        if include_retrospective:
            candidates |= _retrospective_issues(
                plant_id, min(target_dates), max(target_dates), today, known_by=known_by
            )
    plant_annotations: dict[str, Any] = {}
    if has_incidents_expr is not None:
        plant_annotations["has_incidents"] = has_incidents_expr
    if false_zeros_out is not None:
        plant_annotations["false_zeros"] = every_false_zeros_subquery(plant_id, known_by)
    if retrospective_only and retrospective_rows_out is not None:
        issues = list(
            _with_capacity(candidates)
            .select_related("configuration")
            .filter(target_date__in=target_dates)
            .defer("steps", "stages", "outage_scenarios")
            .annotate(**plant_annotations)
            .order_by("target_date", "-slot_at", "-issued_at", "-pk")
        )
        for row in issues:
            retrospective_rows_out[row.pk] = row
    else:
        hourly = KeyTransform("60", "payloads")
        annotations: dict[str, Any] = {
            "daylight": KeyTransform("daylight", hourly),
            "complete": KeyTransform("complete", hourly),
            "energy_mwh": KeyTransform("energy_mwh", hourly),
        }
        if not retrospective_only:
            annotations["has_versions"] = Exists(
                MethodIssueVersion.objects.filter(
                    plant_id=plant_id,
                    issue_id=OuterRef("pk"),
                    committed_at__lte=known_by,
                )
            )
        has_past_requested = any(day < today for day in target_dates)
        if has_past_requested:
            annotations["hourly_intervals"] = Case(
                When(Q(target_date__lt=today), then=KeyTransform("intervals", hourly)),
                default=Value(None),
                output_field=JSONField(),
            )
            if include_quarter_intervals:
                quarter = KeyTransform("15", "payloads")
                annotations["quarter_intervals"] = Case(
                    When(Q(target_date__lt=today), then=KeyTransform("intervals", quarter)),
                    default=Value(None),
                    output_field=JSONField(),
                )
            if not retrospective_only:
                annotations["has_settled_update"] = Exists(
                    ForecastUpdateState.objects.filter(
                        plant_id=plant_id,
                        status__in=(ForecastUpdateStatus.REFUSED, ForecastUpdateStatus.FAILED),
                        settled_at__lte=known_by,
                    )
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
            )
            .annotate(**annotations, **plant_annotations)
            .order_by("target_date", "-slot_at", "-issued_at", "-pk")
        )
    if not issues:
        return {}
    has_inc = bool(getattr(issues[0], "has_incidents", True))
    if has_incidents_expr is not None and has_incidents_out is not None:
        has_incidents_out.append(has_inc)
    if false_zeros_out is not None:
        false_zeros_out.extend(decode_false_zeros(cast(Any, issues[0]).false_zeros))

    live_ids = [row.pk for row in issues if row.origin == MethodIssueOrigin.LIVE]
    versioned_live_ids = [
        row.pk
        for row in issues
        if row.origin == MethodIssueOrigin.LIVE and getattr(row, "has_versions", False)
    ]
    has_past = any(row.target_date < today for row in issues)
    versions_by_issue = (
        _version_summary_rows(
            plant_id,
            versioned_live_ids,
            known_by,
            include_intervals=has_past,
            include_quarter_intervals=has_past and include_quarter_intervals,
            versions_out=versions_out,
        )
        if versioned_live_ids
        else {}
    )

    refusals_by_issue: dict[int, list[tuple[str, datetime]]] = defaultdict(list)
    pending_calls: set[tuple[datetime, datetime, str]] = set()
    excluded: set[int] = set()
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

    past_days_present = [day for day in grouped_by_day if day < today]
    resolved_limits: Mapping[date, datetime] = {}
    if past_days_present and plan_day_limits is not None:
        resolved_limits = (
            plan_day_limits(past_days_present) if callable(plan_day_limits) else plan_day_limits
        )

    zones: dict[str, ZoneInfo] = {}
    option_cache: dict[tuple[int, int | None], ForecastOption | None] = {}

    def build_option(
        row: Any, version: Any | None, *, load_intervals: bool
    ) -> ForecastOption | None:
        cache_key = (row.pk, None if version is None else version.pk)
        if cache_key in option_cache:
            return option_cache[cache_key]
        opt = _option_for_candidate(
            plant_id,
            row,
            version,
            zones,
            load_intervals=load_intervals,
            include_quarter_intervals=include_quarter_intervals,
            quarter_intervals_out=quarter_intervals_out,
        )
        option_cache[cache_key] = opt
        return opt

    by_day: dict[date, tuple[ForecastOption, ...]] = {}
    for day, day_issues in grouped_by_day.items():
        if day < today:
            if pre_deadline_out is not None and day in resolved_limits:
                pre_pairs = _resolve_plan_day_candidates(
                    day, day_issues, versions_by_issue, resolved_limits[day]
                )
                pre_opts = [
                    replace(opt, day_ahead=True)
                    for row, version in pre_pairs
                    if (opt := build_option(row, version, load_intervals=True)) is not None
                ]
                pre_deadline_out[day] = tuple(pre_opts)
                if replaced_out is not None:
                    replaced_out[day] = tuple(
                        replace(opt, day_ahead=True)
                        for row, used in pre_pairs
                        for version in _replaced_before_limit(
                            used, versions_by_issue.get(row.pk, ())
                        )
                        if (opt := build_option(row, version, load_intervals=True)) is not None
                    )
            pairs = _resolve_past_day_versions(
                day_issues, versions_by_issue, refusals_by_issue, pending_calls, excluded
            )
            options = [
                opt
                for row, version in pairs
                if (opt := build_option(row, version, load_intervals=True)) is not None
            ]
        else:
            pairs = [
                (row, vers[0] if (vers := versions_by_issue.get(row.pk)) else None)
                for row in day_issues
            ]
            options = [
                opt
                for row, version in pairs
                if (opt := build_option(row, version, load_intervals=False)) is not None
            ]
        if options:
            by_day[day] = tuple(options)
    return by_day


def _option_total(row: Any, *, issue_id: int | None = None) -> float | None:
    with decoding("method_issue", row.pk if issue_id is None else issue_id):
        if hasattr(row, "daylight"):
            summary: dict[str, object] = {
                "complete": row.complete,
                "energy_mwh": row.energy_mwh,
            }
            daylight = row.daylight
        else:
            payloads = getattr(row, "payloads", None)
            hourly = payloads.get("60") if isinstance(payloads, Mapping) else None
            hourly_map = hourly if isinstance(hourly, Mapping) else {}
            summary = {
                "complete": hourly_map.get("complete"),
                "energy_mwh": hourly_map.get("energy_mwh"),
            }
            daylight = hourly_map.get("daylight")
        _check_summary(summary)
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


def recorded_capacity_bases(
    plant_id: int, forecasts: Mapping[int, int | None], losses: Collection[int]
) -> dict[int, tuple[date, Hashable]]:
    """Of forecasts (issue and version) that name one of these losses: the day, and what decides
    the capacity they counted on. Forecasts with an equal basis counted on the same capacity."""
    pins = [
        KeyTransform(name, "inputs")
        for name in ("incident_revision_ids", "facts_sha256", "capacity_until")
    ]
    of_versions: dict[int, tuple[Any, ...]] = {
        issue_id: pinned
        for issue_id, *pinned in MethodIssueVersion.objects.filter(
            plant_id=plant_id, pk__in=[key for key in forecasts.values() if key is not None]
        ).values_list("issue_id", "capacity_id", *pins)
    }
    bases: dict[int, tuple[date, Hashable]] = {}
    for issue_id, day, configuration, facts, *own in (
        MethodIssue.objects.customer_visible()
        .filter(plant_id=plant_id, pk__in=forecasts)
        .values_list("pk", "target_date", "configuration_id", "facts_id", "capacity_id", *pins)
    ):
        capacity, named, digest, until = of_versions.get(issue_id, own)
        pinned = named if isinstance(named, list) else []
        counted = [key for key in pinned if isinstance(key, int) and key in losses]
        if counted:
            bases[issue_id] = (
                day,
                (configuration, facts, capacity, str(digest), str(until), tuple(counted)),
            )
    return bases


def recorded_inputs(plant_id: int, issue_ids: Collection[int]) -> dict[int, MethodIssue]:
    """Forecasts with what they were calculated from, without their figures."""
    return cast(
        dict[int, MethodIssue],
        _with_capacity(
            MethodIssue.objects.customer_visible()
            .filter(plant_id=plant_id)
            .select_related("configuration")
        )
        .defer(*_FIGURE_COLUMNS)
        .in_bulk(issue_ids),
    )


def recorded_version_inputs(
    plant_id: int, version_ids: Collection[int]
) -> dict[int, MethodIssueVersion]:
    """The versions by the issue they update."""
    return {
        version.issue_id: version
        for version in MethodIssueVersion.objects.filter(plant_id=plant_id, pk__in=version_ids)
        .select_related("capacity")
        .annotate(pinned_rows=capacity_rows_subquery(OuterRef("capacity_id")))
        .defer("payloads", "steps", "stages", "diagnostics")
    }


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


def _issued_before_past_daylight(today: date) -> Q:
    return Q(target_date__lt=today, issued_at__lt=F("cutoff_at"))


def _made_in_advance() -> Q:
    return Q(origin=MethodIssueOrigin.LIVE, issued_at__lt=F("cutoff_at"))


@dataclass(frozen=True, slots=True)
class RecordStart:
    first_day: date | None
    first_daily_day: date | None


def record_start(plant_id: int, today: date, *, known_by: datetime) -> RecordStart:
    """The first day with any forecast, and the first with one made before that day."""
    # An estimate from the first live day on is not shown, but it cannot be the earliest day either.
    return RecordStart(
        **_paid_issues(plant_id, known_by)
        .filter(
            Q(origin=MethodIssueOrigin.RETROSPECTIVE) | _made_in_advance(),
            target_date__lt=today,
        )
        .aggregate(
            first_day=Min("target_date"),
            first_daily_day=Min("target_date", filter=_made_in_advance()),
        )
    )


def _paid_issues(plant_id: int, known_by: datetime) -> QuerySet[MethodIssue]:
    return MethodIssue.objects.customer_visible().filter(
        issue_at_current_basis(),
        plant_id=plant_id,
        status=MethodIssueStatus.ISSUED,
        mode="paid",
        version__in=METHOD_SERIES,
        issued_at__lte=known_by,
    )


def _retrospective_issues(
    plant_id: int, first: date, last: date, today: date, *, known_by: datetime
) -> QuerySet[MethodIssue]:
    paid_issues = _paid_issues(plant_id, known_by)
    first_live_day = (
        paid_issues.filter(_made_in_advance()).order_by("target_date").values("target_date")[:1]
    )
    estimates = paid_issues.filter(
        origin=MethodIssueOrigin.RETROSPECTIVE,
        target_date__range=(first, min(last, today - timedelta(days=1))),
        target_date__lt=Coalesce(Subquery(first_live_day), Value(today)),
    )
    return MethodIssue.objects.customer_visible().filter(
        plant_id=plant_id, pk__in=_one_estimate_per_day(estimates).values("pk")
    )


def recalculated_issues(
    plant_id: int, first: date, last: date, today: date, *, known_by: datetime
) -> dict[date, MethodIssue]:
    """The one estimate of each day before the first live forecast."""
    estimates = _retrospective_issues(plant_id, first, last, today, known_by=known_by)
    return {issue.target_date: issue for issue in estimates.only(*_COMPARISON_FIGURE_FIELDS)}


def counted_outage_ids(estimates: Collection[MethodIssue]) -> dict[date, list[int]]:
    """The outage revisions each estimate read; one that names none knew only that morning's."""
    pinned = (
        MethodIssue.objects.customer_visible()
        .filter(pk__in=[row.pk for row in estimates], inputs__has_key="incident_revision_ids")
        .values_list("target_date", KeyTransform("incident_revision_ids", "inputs"))
    )
    return dict(pinned)


def _one_estimate_per_day(estimates: QuerySet[MethodIssue]) -> QuerySet[MethodIssue]:
    # Never the one closest to the production: that would improve the past by hindsight.
    return (
        estimates.alias(at_present_morning=Q(slot_at__time=MORNING_UTC.replace(tzinfo=None)))
        .order_by("target_date", "-at_present_morning", "-issued_at", "-slot_at", "-pk")
        .distinct("target_date")
    )


def issue_is_stale(issue: MethodIssue, now: datetime) -> bool:
    return now - issue.issued_at > ISSUE_STALE_AFTER
