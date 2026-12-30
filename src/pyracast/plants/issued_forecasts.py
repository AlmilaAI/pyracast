from collections import defaultdict
from collections.abc import Callable, Collection, Hashable, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from functools import cache, reduce
from operator import or_
from typing import Any, cast
from zoneinfo import ZoneInfo

from django.db.models import (
    Case,
    Exists,
    F,
    JSONField,
    Max,
    Min,
    OuterRef,
    Q,
    QuerySet,
    Subquery,
    Value,
    When,
)
from django.db.models.functions import Coalesce, JSONObject, Least, TruncDate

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
    day_total,
    is_day_ahead,
)
from pyracast.plants.forecasting import stored_figure
from pyracast.plants.incident_forecasts import (
    FalseZeros,
    decode_false_zeros,
    every_false_zeros_subquery,
    has_incident_revisions,
)
from pyracast.plants.present_version import (
    at_the_morning,
    holding,
    issued_the_morning_before,
    of_another_version,
    reserve,
)
from pyracast.plants.present_version import of_the_morning as of_the_morning
from pyracast.stored_data import DamagedStoredDataError, decoding, log_fault

from .models import (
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
    plant_is_update_eligible,
)

ISSUE_STALE_AFTER = timedelta(days=1, minutes=15)
_COMPARISON_FIGURE_FIELDS = (
    "plant_id",
    "version",
    "target_date",
    "origin",
    "reference_at",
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


@dataclass(frozen=True, slots=True)
class IssueOptions:
    """The forecasts offered for each day, and what their read found beside them."""

    by_day: Mapping[date, tuple[ForecastOption, ...]] = field(default_factory=dict)
    # Of each past plan day: the forecasts as the plan's deadline found them, and what the same
    # forecasts said before.
    before_deadline: Mapping[date, tuple[ForecastOption, ...]] = field(default_factory=dict)
    replaced: Mapping[date, tuple[ForecastOption, ...]] = field(default_factory=dict)
    has_incidents: bool = False
    false_zeros: tuple[FalseZeros, ...] = ()
    loss_days: frozenset[date] = frozenset()
    versions: Mapping[int, MethodIssueVersion] = field(default_factory=dict)
    morning: Mapping[date, ForecastOption] = field(default_factory=dict)

    def day_ahead(self, day: date) -> tuple[ForecastOption, ...]:
        """The forecasts a past day can be judged by: on a plan day those its deadline found."""
        eligible = self.before_deadline.get(day)
        ids = None if eligible is None else {option.forecast_id for option in eligible}
        return tuple(
            option
            for option in self.by_day.get(day, ())
            if option.day_ahead and (ids is None or option.forecast_id in ids)
        )


def issue_at_current_basis() -> Q:
    return Q(
        plant__current_configuration__isnull=False,
        configuration__measurement_basis=F("plant__current_configuration__measurement_basis"),
    )


def issued_date_bounds(plant_id: int, known_by: datetime) -> tuple[date, date] | None:
    """First and last target dates of customer-visible issued forecasts at the current basis."""
    bounds = (
        MethodIssue.objects.customer_visible()
        .filter(
            issue_at_current_basis(),
            plant_id=plant_id,
            status=MethodIssueStatus.ISSUED,
            mode="paid",
            issued_at__lte=known_by,
        )
        .aggregate(first=Min("target_date"), last=Max("target_date"))
    )
    first, last = bounds["first"], bounds["last"]
    return (first, last) if first is not None and last is not None else None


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


@dataclass(frozen=True, slots=True)
class CallUpdate:
    failed: bool = False
    retry_at: datetime | None = None
    waiting_since: datetime | None = None


def call_updates(
    plant: Plant,
    issues: Sequence[MethodIssue],
    extra_pending: Collection[tuple[datetime, datetime, str]],
) -> dict[int, CallUpdate]:
    stored = {
        (row.reference_at, row.slot_at, row.call_scope): row
        for row in ForecastUpdateState.objects.filter(
            plant_id=plant.pk, slot_at__in={issue.slot_at for issue in issues}
        ).only("reference_at", "slot_at", "call_scope", "status", "available_at", "due_since")
    }
    suspended = not plant_is_update_eligible(plant)
    updates = {}
    active = (ForecastUpdateStatus.PENDING, ForecastUpdateStatus.RUNNING)
    for issue in issues:
        key = call_key_tuple(issue, cast(PlantConfiguration, issue.configuration).timezone)
        row = stored.get(key)
        status = row.status if row else None
        if isinstance(extra_pending, Mapping) and not suspended:
            status = extra_pending.get(key)
        if suspended and (status is not None or plant.forecast_updates_dirty_since is not None):
            update = CallUpdate(failed=True)
        elif status in active:
            since = max(
                t
                for t in (
                    row.due_since if row and row.status in active else None,
                    plant.forecast_updates_dirty_since,
                )
                if t is not None
            )
            update = CallUpdate(waiting_since=since)
        elif status == ForecastUpdateStatus.RETRY and row:
            update = CallUpdate(failed=True, retry_at=row.available_at)
        else:
            update = CallUpdate(
                failed=status
                in (ForecastUpdateStatus.FAILED, ForecastUpdateStatus.REFUSED, "unassessable")
            )
        updates[issue.pk] = update
    return updates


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
            origin=MethodIssueOrigin.LIVE,
            status=MethodIssueStatus.ISSUED,
            mode="paid",
        )
        .order_by("-issued_at", "-pk")
    )
    return Subquery(issues.values("issued_at")[:1])


def current_clock_pin(plant_id: OuterRef, now: datetime) -> Subquery:
    version = MethodIssueVersion.objects.filter(
        issue_id=OuterRef("pk"), plant_id=OuterRef("plant_id"), committed_at__lte=now
    ).order_by("-version_number")
    # A newer version without a pin clears the exclusion. Only a missing version falls back.
    stamp = JSONObject(clock="inputs__provisional_clock")
    issues = (
        MethodIssue.objects.customer_visible()
        .filter(
            issue_at_current_location(),
            issue_at_current_basis(),
            plant_id=plant_id,
            origin=MethodIssueOrigin.LIVE,
            mode="paid",
            status=MethodIssueStatus.ISSUED,
            issued_at__lte=now,
            target_date__gte=now.astimezone(MARKET_ZONE).date(),
        )
        # Match last_meter_day even on an issue with no exclusion pin.
        .alias(
            readable=Least(
                F("target_date") - timedelta(days=2),
                TruncDate("reference_at", tzinfo=MARKET_ZONE) - timedelta(days=1),
            )
        )
        .order_by("-readable", "-slot_at", "-issued_at", "target_date", "-pk")
    )
    pin = Coalesce(Subquery(version.values(pin=stamp)[:1]), stamp)
    return Subquery(issues.values(pin=pin)[:1])


def _forward_eligible_issues(
    plant_id: int,
    first: date,
    last: date,
    *,
    known_by: datetime,
    reference_until: datetime | None = None,
) -> QuerySet[MethodIssue]:
    issues = (
        _eligible_issues(plant_id, known_by)
        .select_related("configuration")
        .filter(
            issue_at_current_location(),
            target_date__range=(first, last),
        )
    )
    if reference_until is not None:
        issues = issues.filter(reference_at__lte=reference_until)
    return issues.order_by(
        "target_date", "-reference_at", "-slot_at", "-issued_at", "-pk"
    ).distinct("target_date")


def issued_days(
    plant_id: int,
    first: date,
    last: date,
    *,
    known_by: datetime,
    reference_until: datetime | None = None,
) -> dict[date, Issued]:
    issues = _forward_eligible_issues(
        plant_id,
        first,
        last,
        known_by=known_by,
        reference_until=reference_until,
    )
    return {issue.target_date: Issued(issue) for issue in _with_capacity(issues)}


def _hourly_summary() -> dict[str, Any]:
    hourly = KeyTransform("60", "payloads")
    return {name: KeyTransform(name, hourly) for name in ("daylight", "complete", "energy_mwh")}


def _intervals(minutes: int) -> KeyTransform:
    return KeyTransform("intervals", KeyTransform(str(minutes), "payloads"))


def overlay_annotations() -> dict[str, Any]:
    return {
        "pinned_rows": capacity_rows_subquery(OuterRef("capacity_id")),
        "loss_ids": KeyTransform("incident_revision_ids", "inputs"),
        "whole_plant": KeyTransform("whole_plant", "stages"),
        "equipment_slices": KeyTransform("equipment_slices", "stages"),
    }


def equipment_slices_for_source(source: MethodIssue | MethodIssueVersion) -> object:
    # A projected null is a complete answer for issues without split equipment.
    if hasattr(source, "equipment_slices"):
        return source.equipment_slices
    stages = source.stages
    return stages.get("equipment_slices") if isinstance(stages, dict) else None


def _version_rows(
    plant_id: int,
    issue_ids: Collection[int],
    known_by: datetime,
    *,
    include_intervals: bool = False,
    include_quarter_intervals: bool = False,
    whole: bool = False,
) -> dict[int, list[Any]]:
    """Each forecast's versions, newest first: whole ones, or only what an option needs."""
    rows = (
        MethodIssueVersion.objects.filter(
            plant_id=plant_id, issue_id__in=issue_ids, committed_at__lte=known_by
        )
        .only("id", "issue_id", "version_number", "day_fingerprint", "committed_at")
        .order_by("issue_id", "-version_number")
    )
    if whole:
        rows = rows.only(
            "id",
            "issue_id",
            "capacity_id",
            "version_number",
            "day_fingerprint",
            "committed_at",
            "payloads",
            "steps",
            "diagnostics",
            "incident_revision_ids",
        ).annotate(**overlay_annotations())
    else:
        annotations = _hourly_summary()
        if include_intervals:
            annotations["hourly_intervals"] = _intervals(60)
            if include_quarter_intervals:
                annotations["quarter_intervals"] = _intervals(15)
        rows = rows.annotate(**annotations)
    by_issue: dict[int, list[Any]] = defaultdict(list)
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
    *,
    load_intervals: bool = False,
    include_quarter_intervals: bool = False,
) -> ForecastOption | None:
    day = issue.target_date
    source = version if version is not None else issue
    intervals: dict[tuple[datetime, datetime], Decimal] | None = (
        _parse_option_intervals(source, resolution_minutes=60, attr="hourly_intervals")
        if load_intervals
        else None
    )
    quarter_intervals = (
        _parse_option_intervals(source, resolution_minutes=15, attr="quarter_intervals")
        if load_intervals and include_quarter_intervals
        else None
    )
    if issue.origin == MethodIssueOrigin.RETROSPECTIVE:
        return ForecastOption(
            issue.pk,
            issue.issued_at,
            day_ahead=True,
            intervals=intervals,
            slot_at=issue.slot_at,
            version_id=None,
            committed_at=issue.issued_at,
            quarter_intervals=quarter_intervals,
        )
    try:
        _option_total(source, issue_id=issue.pk)
    except DamagedStoredDataError as damage:
        log_fault("plant", plant_id, day, "options", damage)
        return None
    zone = ZoneInfo(cast(PlantConfiguration, issue.configuration).timezone)
    return ForecastOption(
        issue.pk,
        issue.issued_at,
        is_day_ahead(issue.slot_at, day, zone),
        intervals,
        slot_at=issue.slot_at,
        version_id=None if version is None else version.pk,
        committed_at=issue.issued_at if version is None else version.committed_at,
        quarter_intervals=quarter_intervals,
        of_the_morning=issue.of_the_morning,
    )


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
            remaining = live_issues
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


def _resolve_past_day_rounds(day_issues: list[Any], *evidence: Any) -> list[tuple[Any, Any | None]]:
    """The morning's forecasts agree among themselves: an unfinished update of a later round never
    takes theirs away."""
    resolved = [
        pair
        for morning in (True, False)
        for pair in _resolve_past_day_versions(
            [row for row in day_issues if row.of_the_morning is morning], *evidence
        )
    ]
    return sorted(resolved, key=lambda pair: day_issues.index(pair[0]))


def _of_past_days(value: KeyTransform, today: date) -> Case:
    return Case(
        When(Q(target_date__lt=today), then=value), default=Value(None), output_field=JSONField()
    )


def _morning_candidates(
    day: date, rows: Sequence[Any], versions: Mapping[int, list[Any]]
) -> Iterator[tuple[Any, Any | None]]:
    previous = day - timedelta(days=1)
    morning = [
        row
        for row in rows
        if row.of_the_morning and row.reference_at.astimezone(MARKET_ZONE).date() == previous
    ]
    if not morning:
        return
    # The query already excludes future issues and versions. Freeze at 09:00 or, if the
    # morning first arrived in catch-up, when that issue was ready.
    limit = max(
        datetime.combine(previous, time(9), MARKET_ZONE), min(row.issued_at for row in morning)
    )
    for row in morning:
        if row.issued_at <= limit:
            version = next((v for v in versions.get(row.pk, ()) if v.committed_at <= limit), None)
            yield row, version


def issue_options(  # noqa: C901
    plant_id: int,
    target_dates: Collection[date],
    *,
    known_by: datetime,
    today: date,
    include_retrospective: bool = False,
    retrospective_only: bool = False,
    without_estimates: bool = False,
    include_quarter_intervals: bool = False,
    whole_versions: bool = False,
    include_empty_evidence: bool = False,
    include_morning: bool = False,
    plan_deadline: Callable[[date], datetime | None] | None = None,
    extra_pending_calls: Collection[tuple[datetime, datetime, str]]
    | Callable[[], Collection[tuple[datetime, datetime, str]]] = (),
) -> IssueOptions:
    """`plan_deadline` names the deadline of a past plan day and is asked only of days that have a
    forecast. `whole_versions` also gives the versions in full and what they replaced.
    `without_estimates` reads the past as if none were stored."""
    if not target_dates:
        return IssueOptions()
    if retrospective_only:
        candidates = _retrospective_issues(
            plant_id, min(target_dates), max(target_dates), today, known_by=known_by
        )
    else:
        candidates = _eligible_issues(plant_id, known_by).filter(
            (Q(target_date__gte=today) & issue_at_current_location())
            | (
                _issued_before_past_daylight(today)
                & _live_is_shown(plant_id, known_by, without_estimates=without_estimates)
            ),
        )
        if include_retrospective:
            candidates |= _retrospective_issues(
                plant_id, min(target_dates), max(target_dates), today, known_by=known_by
            )
    candidates = (
        candidates.select_related("configuration")
        .filter(target_date__in=target_dates)
        .annotate(
            of_the_morning=of_the_morning(),
            has_incidents=has_incident_revisions(plant_id, known_by),
            false_zeros=every_false_zeros_subquery(plant_id, known_by),
        )
        .order_by("target_date", "-reference_at", "-slot_at", "-issued_at", "-pk")
    )
    if retrospective_only:
        candidates = _with_capacity(candidates).defer("steps", "stages", "outage_scenarios")
    else:
        annotations = _hourly_summary()
        annotations["has_versions"] = Exists(
            MethodIssueVersion.objects.filter(
                plant_id=plant_id, issue_id=OuterRef("pk"), committed_at__lte=known_by
            )
        )
        if any(day < today for day in target_dates):
            annotations["may_count_losses"] = Q(stages__whole_plant__isnull=False) | Q(
                inputs__incident_revision_ids__0__isnull=False
            )
            annotations["hourly_intervals"] = _of_past_days(_intervals(60), today)
            if include_quarter_intervals:
                annotations["quarter_intervals"] = _of_past_days(_intervals(15), today)
            annotations["has_settled_update"] = Exists(
                ForecastUpdateState.objects.filter(
                    plant_id=plant_id,
                    status__in=(ForecastUpdateStatus.REFUSED, ForecastUpdateStatus.FAILED),
                    settled_at__lte=known_by,
                )
            )
        candidates = candidates.only(
            "origin",
            "target_date",
            "reference_at",
            "slot_at",
            "issued_at",
            "configuration__timezone",
        ).annotate(**annotations)
    issues: list[Any] = list(candidates)
    if not issues:
        if not include_empty_evidence:
            return IssueOptions()
        # Preserve plant-level incident and false-zero evidence even when no forecasts exist.
        has_incidents, raw_false_zeros = Plant.objects.filter(pk=plant_id).annotate(
            has_incidents=has_incident_revisions(plant_id, known_by),
            false_zeros=every_false_zeros_subquery(plant_id, known_by),
        ).values_list("has_incidents", "false_zeros").first() or (False, ())
        return IssueOptions(
            has_incidents=bool(has_incidents),
            false_zeros=tuple(decode_false_zeros(raw_false_zeros)),
        )

    live_ids = [row.pk for row in issues if row.origin == MethodIssueOrigin.LIVE]
    versioned_live_ids = [
        row.pk
        for row in issues
        if row.origin == MethodIssueOrigin.LIVE and getattr(row, "has_versions", False)
    ]
    has_past = any(row.target_date < today for row in issues)
    versions_by_issue = (
        _version_rows(
            plant_id,
            versioned_live_ids,
            known_by,
            include_intervals=has_past,
            include_quarter_intervals=include_quarter_intervals,
            whole=whole_versions,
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

    @cache
    def option(row: Any, version: Any | None) -> ForecastOption | None:
        return _option_for_candidate(
            plant_id,
            row,
            version,
            load_intervals=row.target_date < today,
            include_quarter_intervals=include_quarter_intervals,
        )

    def built(candidates: Iterable[tuple[Any, Any | None]]) -> tuple[ForecastOption, ...]:
        options = (option(row, version) for row, version in candidates)
        return tuple(found for found in options if found is not None)

    by_day: dict[date, tuple[ForecastOption, ...]] = {}
    before_deadline: dict[date, tuple[ForecastOption, ...]] = {}
    replaced: dict[date, tuple[ForecastOption, ...]] = {}
    morning: dict[date, ForecastOption] = {}
    for day, day_issues in grouped_by_day.items():
        if day >= today:
            if include_morning:
                early = _morning_candidates(day, day_issues, versions_by_issue)
                if ready_morning := built(early):
                    morning[day] = ready_morning[0]
            current = [
                (row, vers[0] if (vers := versions_by_issue.get(row.pk)) else None)
                for row in day_issues
            ]
        else:
            if plan_deadline is not None and (deadline := plan_deadline(day)) is not None:
                ready = _resolve_plan_day_candidates(day, day_issues, versions_by_issue, deadline)
                earlier = [
                    (row, version)
                    for row, used in (ready if whole_versions else ())
                    for version in _replaced_before_limit(used, versions_by_issue.get(row.pk, ()))
                ]
                before_deadline[day], replaced[day] = (
                    tuple(replace(found, day_ahead=True) for found in built(resolved))
                    for resolved in (ready, earlier)
                )
            current = _resolve_past_day_rounds(
                day_issues, versions_by_issue, refusals_by_issue, pending_calls, excluded
            )
        if options := built(current):
            by_day[day] = options
    return IssueOptions(
        by_day,
        before_deadline,
        replaced,
        morning=morning,
        has_incidents=issues[0].has_incidents,
        false_zeros=tuple(decode_false_zeros(issues[0].false_zeros)),
        loss_days=frozenset(
            row.target_date
            for row in issues
            if row.target_date < today
            and (retrospective_only or row.may_count_losses or row.has_versions)
        ),
        versions={row.pk: row for rows in versions_by_issue.values() for row in rows}
        if whole_versions
        else {},
    )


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
            .annotate(**overlay_annotations())
            .only(
                *_COMPARISON_FIGURE_FIELDS,
                "steps",
                "configuration",
                "capacity",
            )
            .in_bulk(ids),
        )
    return qs.only(*_COMPARISON_FIGURE_FIELDS).in_bulk(ids)


@dataclass(frozen=True, slots=True)
class LiveIssue:
    issue: MethodIssue
    is_morning: bool
    versions: tuple[MethodIssueVersion, ...]


def live_issue_rounds(
    plant_id: int, first: date, last: date, *, known_by: datetime
) -> QuerySet[MethodIssue]:
    return (
        _eligible_issues(plant_id, known_by)
        .filter(issue_at_current_location(), target_date__range=(first, last))
        .order_by("-reference_at", "-slot_at", "-issued_at", "-pk")
    )


def live_issues_with_versions(
    plant_id: int, first: date, last: date, *, known_by: datetime
) -> tuple[LiveIssue, ...]:
    issues = list(
        live_issue_rounds(plant_id, first, last, known_by=known_by)
        .annotate(is_morning=of_the_morning())
        .only(*_COMPARISON_FIGURE_FIELDS)
    )
    versions = _version_rows(plant_id, [issue.pk for issue in issues], known_by, whole=True)
    return tuple(
        LiveIssue(issue, bool(issue.is_morning), tuple(versions.get(issue.pk, ())))
        for issue in issues
    )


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
        .filter(made_by_cutoff, of_the_morning())
        .only(*_COMPARISON_FIGURE_FIELDS)
        .order_by("target_date", "-reference_at", "-slot_at", "-issued_at", "-pk")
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
    return Q(of_the_morning(), origin=MethodIssueOrigin.LIVE, issued_at__lt=F("cutoff_at"))


@dataclass(frozen=True, slots=True)
class RecordStart:
    first_day: date | None
    first_daily_day: date | None


def record_start(plant_id: int, today: date, *, known_by: datetime) -> RecordStart:
    """The first day with any forecast, and the first held by a live one of the present version."""
    past = _paid_issues(plant_id, known_by).filter(target_date__lt=today)
    return RecordStart(
        **past.filter(Q(origin=MethodIssueOrigin.RETROSPECTIVE) | _made_in_advance()).aggregate(
            first_day=Min("target_date"),
            first_daily_day=Min("target_date", filter=Q(pk__in=holding(past).values("pk"))),
        )
    )


def _paid_issues(plant_id: int, known_by: datetime) -> QuerySet[MethodIssue]:
    return MethodIssue.objects.customer_visible().filter(
        issue_at_current_basis(),
        plant_id=plant_id,
        status=MethodIssueStatus.ISSUED,
        mode="paid",
        issued_at__lte=known_by,
    )


def _held(plant_id: int, known_by: datetime) -> Exists:
    issues = holding(_paid_issues(plant_id, known_by))
    return Exists(issues.filter(target_date=OuterRef("target_date")))


def _live_is_shown(plant_id: int, known_by: datetime, *, without_estimates: bool = False) -> Q:
    """A held day offers no reserve and no other version beside the forecast that holds it. On
    any other day the calculated forecast stands before an older live one."""
    calculated = _paid_issues(plant_id, known_by).filter(
        origin=MethodIssueOrigin.RETROSPECTIVE, target_date=OuterRef("target_date")
    )
    held = Q(_held(plant_id, known_by))
    beside_none = ~held if without_estimates else ~held & ~Q(Exists(calculated))
    return (held & ~of_another_version() & ~reserve()) | beside_none


def days_shown_live(plant_id: int, days: Collection[date], known_by: datetime) -> frozenset[date]:
    """The past days for which nothing has to be calculated: what is shown of them is a live
    forecast from the morning before."""
    shown = _paid_issues(plant_id, known_by).filter(
        _live_is_shown(plant_id, known_by),
        origin=MethodIssueOrigin.LIVE,
        target_date__in=days,
    )
    return frozenset(issued_the_morning_before(shown).values_list("target_date", flat=True))


def _retrospective_issues(
    plant_id: int, first: date, last: date, today: date, *, known_by: datetime
) -> QuerySet[MethodIssue]:
    estimates = _paid_issues(plant_id, known_by).filter(
        ~_held(plant_id, known_by),
        origin=MethodIssueOrigin.RETROSPECTIVE,
        target_date__range=(first, min(last, today - timedelta(days=1))),
    )
    return MethodIssue.objects.customer_visible().filter(
        plant_id=plant_id, pk__in=_one_estimate_per_day(estimates).values("pk")
    )


def recalculated_issues(
    plant_id: int, first: date, last: date, today: date, *, known_by: datetime
) -> dict[date, MethodIssue]:
    """The one estimate of each day that no live forecast holds."""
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
        estimates.alias(at_present_morning=at_the_morning("slot_at"))
        .order_by("target_date", "-at_present_morning", "-issued_at", "-slot_at", "-pk")
        .distinct("target_date")
    )


def issue_is_stale(issue: MethodIssue, now: datetime) -> bool:
    return now - issue.issued_at > ISSUE_STALE_AFTER
