import hashlib
import itertools
import logging
from collections import defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from typing import cast
from zoneinfo import ZoneInfo

from django.db.models import Q, QuerySet

from pyracast.forecasts.faults import DamagedStoredDataError
from pyracast.incidents.evidence import IncidentEvidence, pinned_incidents, select_incidents
from pyracast.incidents.models import PARTIAL_EFFECTS
from pyracast.irradiance import local_day_bounds
from pyracast.plants.capacity import (
    Row,
    capacity_rows,
    covering,
    details,
    latest_capacity,
)
from pyracast.plants.incident_policy import excludes_meter_hours
from pyracast.plants.models import (
    ForecastUpdateCallScope,
    ForecastUpdateLane,
    ForecastUpdateRefusalReason,
    IssueVersionReason,
    MethodIssue,
    MethodIssueOrigin,
    MethodIssueRefusal,
    MethodIssueStatus,
    MethodIssueVersion,
    Plant,
    PlantCapacity,
)

from .assemble import canonical_json, horizons, slot_day
from .inputs import RecordedCall, meter_window, pinned_ids, pins_reads, recorded_call

logger = logging.getLogger(__name__)
PAST_TRAINING_TAIL_DAYS = 31
_MALFORMED_EVIDENCE_ERRORS = (KeyError, TypeError, ValueError, LookupError, DamagedStoredDataError)


@dataclass(frozen=True, slots=True)
class CallKey:
    reference_at: datetime
    slot_at: datetime
    call_scope: str


@dataclass(frozen=True, slots=True)
class DueCall:
    call_key: CallKey
    lane: str
    priority_band: int
    focus_date: date
    automatic_candidate: bool
    target_call_fingerprint: str
    reason: str
    target_days: tuple[date, ...]
    issue_ids: tuple[int, ...]
    day_fingerprints: Mapping[date, str]
    incident_revision_ids: tuple[int, ...]
    capacity: PlantCapacity


@dataclass(frozen=True, slots=True)
class RefusedCall:
    call_key: CallKey
    lane: str
    priority_band: int
    focus_date: date
    automatic_candidate: bool
    target_call_fingerprint: str
    day_fingerprints: Mapping[date, str]
    issue_dates: tuple[tuple[int, date], ...]
    reason: ForecastUpdateRefusalReason
    detail: str


@dataclass(frozen=True, slots=True)
class PlantAssessment:
    due: tuple[DueCall, ...]
    refused: tuple[RefusedCall, ...]
    retained_refused: Mapping[CallKey, str] = field(default_factory=dict)


def call_scope_for_issue(issue: MethodIssue, zone: str) -> str:
    if issue.target_date == slot_day(issue.reference_at, zone):
        return ForecastUpdateCallScope.TODAY
    return ForecastUpdateCallScope.AHEAD


def call_key_for_issue(issue: MethodIssue, zone: str) -> CallKey:
    return CallKey(
        reference_at=issue.reference_at,
        slot_at=issue.slot_at,
        call_scope=call_scope_for_issue(issue, zone),
    )


def eligible_live_issues(plant: Plant) -> QuerySet[MethodIssue]:
    rows = MethodIssue.objects.filter(
        plant=plant,
        origin=MethodIssueOrigin.LIVE,
        status=MethodIssueStatus.ISSUED,
        mode="paid",
        configuration__isnull=False,
    )
    if plant.current_configuration is not None:
        rows = rows.filter(
            configuration__measurement_basis=plant.current_configuration.measurement_basis
        )
    return rows


def eligible_call_issues(plant: Plant, call_key: CallKey) -> list[MethodIssue]:
    zone = plant.region.timezone
    candidates = list(
        eligible_live_issues(plant)
        .filter(reference_at=call_key.reference_at, slot_at=call_key.slot_at)
        .select_related("configuration", "facts", "capacity")
        .prefetch_related("capacity__rows__arrays", "capacity__rows__stations")
        .order_by("target_date", "pk")
    )
    return [row for row in candidates if call_scope_for_issue(row, zone) == call_key.call_scope]


def _incident_sig(row: IncidentEvidence) -> dict[str, object]:
    return {
        "id": row.incident_id,
        "starts_at": row.starts_at.astimezone(UTC).isoformat(),
        "ends_at": None if row.ends_at is None else row.ends_at.astimezone(UTC).isoformat(),
        "effect": row.effect,
        "stations_out": list(row.stations_out),
        "available_dc_mw": row.available_dc_mw,
    }


def _row_sig(row: Row, effective_start: date) -> dict[str, object]:
    payload: dict[str, object] = dict(details(row))
    payload.pop("provenance", None)
    payload["first_day"] = effective_start.isoformat()
    return payload


def _history_start(history_from: date, rows: Sequence[Row]) -> date:
    return max(history_from, rows[0].first_day)


def _capacity_sig(rows: Sequence[Row], last_day: date, history_from: date) -> dict[str, object]:
    first = _history_start(history_from, rows)
    active: list[dict[str, object]] = []
    initial = covering(rows, first)
    active.append(_row_sig(initial, first))
    for row in rows:
        if first < row.first_day <= last_day:
            active.append(_row_sig(row, row.first_day))
    return {"history_start": first.isoformat(), "rows": active}


def _overlaps(row: IncidentEvidence, start: datetime, end: datetime) -> bool:
    if start >= end:
        return False
    return row.starts_at < end and (row.ends_at is None or row.ends_at > start)


def _relevant_incidents(
    incidents: Sequence[IncidentEvidence],
    *,
    history_start_at: datetime,
    meter_end_at: datetime,
    target_end_at: datetime,
) -> list[IncidentEvidence]:
    selected: list[IncidentEvidence] = []
    for row in incidents:
        if row.effect in PARTIAL_EFFECTS:
            if _overlaps(row, history_start_at, target_end_at):
                selected.append(row)
        elif excludes_meter_hours(row) and _overlaps(row, history_start_at, meter_end_at):
            selected.append(row)
    selected.sort(key=lambda row: row.incident_id)
    return selected


def day_fingerprint(
    target_date: date,
    *,
    capacity_rows_list: Sequence[Row],
    history_from: date,
    incidents: Sequence[IncidentEvidence],
    zone: str,
) -> str:
    first = _history_start(history_from, capacity_rows_list)
    history_start_at, _ = local_day_bounds(first, zone)
    day_start, day_end = local_day_bounds(target_date, zone)
    relevant = _relevant_incidents(
        incidents,
        history_start_at=history_start_at,
        meter_end_at=day_start,
        target_end_at=day_end,
    )
    payload = {
        "v": 1,
        "day": target_date.isoformat(),
        "capacity": _capacity_sig(capacity_rows_list, target_date, history_from),
        "incidents": [_incident_sig(row) for row in relevant],
    }
    return hashlib.sha256(canonical_json(payload).encode("utf-8")).hexdigest()


def call_fingerprint(
    call_key: CallKey,
    target_days: tuple[date, ...],
    *,
    capacity_rows_list: Sequence[Row],
    history_from: date,
    incidents: Sequence[IncidentEvidence],
    effective_meter_end: datetime,
    zone: str,
) -> str:
    first = _history_start(history_from, capacity_rows_list)
    history_start_at, _ = local_day_bounds(first, zone)
    _, target_end_at = local_day_bounds(max(target_days), zone)
    relevant = _relevant_incidents(
        incidents,
        history_start_at=history_start_at,
        meter_end_at=effective_meter_end,
        target_end_at=target_end_at,
    )
    payload = {
        "v": 1,
        "scope": call_key.call_scope,
        "reference_at": call_key.reference_at.astimezone(UTC).isoformat(),
        "slot_at": call_key.slot_at.astimezone(UTC).isoformat(),
        "target_days": [day.isoformat() for day in target_days],
        "capacity": _capacity_sig(capacity_rows_list, max(target_days), history_from),
        "incidents": [_incident_sig(row) for row in relevant],
    }
    return hashlib.sha256(canonical_json(payload).encode("utf-8")).hexdigest()


def _recorded_target_days(issues: Sequence[MethodIssue], zone: str) -> tuple[date, ...]:
    first = issues[0]
    raw = first.inputs.get("target_days")
    if isinstance(raw, list) and raw:
        parsed = tuple(date.fromisoformat(str(day)) for day in raw)
        if all(row.target_date in parsed for row in issues):
            return parsed
    inferred = tuple(sorted({row.target_date for row in issues}))
    if inferred:
        return inferred
    return horizons(first.reference_at, zone)


def _call_effective_meter_end(
    representative: MethodIssue,
    target_days: tuple[date, ...],
    zone: str,
) -> datetime:
    max_meter_end, _ = local_day_bounds(min(target_days), zone)
    raw_known = representative.inputs.get("meter_known_by")
    cutoff = (
        datetime.fromisoformat(raw_known)
        if isinstance(raw_known, str)
        else representative.reference_at
    )
    return min(max_meter_end, cutoff)


def _is_automatic_candidate(issue: MethodIssue, zone: str) -> bool:
    return (
        slot_day(issue.reference_at, zone) < issue.target_date and issue.issued_at < issue.cutoff_at
    )


def _incident_span_days(
    row: IncidentEvidence, *, floor_day: date, ceil_day: date, zone: str
) -> tuple[date, date] | None:
    tz = ZoneInfo(zone)
    start_day = max(floor_day, row.starts_at.astimezone(tz).date())
    if row.ends_at is None:
        end_day = ceil_day
    else:
        end_day = min(ceil_day, (row.ends_at - timedelta(microseconds=1)).astimezone(tz).date())
    if end_day < start_day:
        return None
    return start_day, end_day


def _capacity_changed_spans(
    before_rows: Sequence[Row],
    after_rows: Sequence[Row],
    *,
    first_day: date,
    last_day: date,
) -> tuple[bool, list[tuple[date, date]]]:
    points = sorted(
        {
            first_day,
            last_day + timedelta(days=1),
            *(r.first_day for r in before_rows if first_day < r.first_day <= last_day),
            *(r.first_day for r in after_rows if first_day < r.first_day <= last_day),
        }
    )
    spans: list[tuple[date, date]] = []
    for left, right in itertools.pairwise(points):
        if _row_sig(covering(before_rows, left), left) != _row_sig(
            covering(after_rows, left), left
        ):
            spans.append((left, right - timedelta(days=1)))
    return bool(spans), spans


def _incident_changed_spans(
    before: Sequence[IncidentEvidence],
    after: Sequence[IncidentEvidence],
    *,
    floor_day: date,
    ceil_day: date,
    zone: str,
) -> tuple[bool, list[tuple[date, date]]]:
    before_map = {row.incident_id: row for row in before}
    after_map = {row.incident_id: row for row in after}
    spans: list[tuple[date, date]] = []
    for inc_id in sorted(set(before_map) | set(after_map)):
        old = before_map.get(inc_id)
        new = after_map.get(inc_id)
        if old is not None and new is not None and _incident_sig(old) == _incident_sig(new):
            continue
        for candidate in (old, new):
            if candidate is not None:
                span = _incident_span_days(
                    candidate, floor_day=floor_day, ceil_day=ceil_day, zone=zone
                )
                if span is not None:
                    spans.append(span)
    return bool(spans), spans


def _baseline_incidents_for_call(
    plant_id: int,
    representative: MethodIssue,
    latest_version: MethodIssueVersion | None,
    *,
    history_start_at: datetime,
    target_end_at: datetime,
    effective_meter_end: datetime,
    revision_cache: dict[int, IncidentEvidence],
) -> tuple[IncidentEvidence, ...]:
    if latest_version is not None:
        ids = pinned_ids(latest_version.incident_revision_ids)
        missing = [rev_id for rev_id in ids if rev_id not in revision_cache]
        if missing:
            for item in pinned_incidents(plant_id, missing):
                revision_cache[item.revision_id] = item
        return tuple(revision_cache[rev_id] for rev_id in ids if rev_id in revision_cache)
    if pins_reads(representative.inputs):
        ids = pinned_ids(representative.inputs["incident_revision_ids"])
        missing = [rev_id for rev_id in ids if rev_id not in revision_cache]
        if missing:
            for item in pinned_incidents(plant_id, missing):
                revision_cache[item.revision_id] = item
        return tuple(revision_cache[rev_id] for rev_id in ids if rev_id in revision_cache)
    call = recorded_call(representative)
    window = meter_window(call.site, call.meter_known_by)
    return select_incidents(
        plant_id,
        history_start_at,
        max(effective_meter_end, target_end_at),
        window.cutoff,
    )


def _direct_day_changed(
    day: date,
    *,
    before_cap: Sequence[Row],
    after_cap: Sequence[Row],
    before_incidents: Sequence[IncidentEvidence],
    after_incidents: Sequence[IncidentEvidence],
    zone: str,
) -> bool:
    if _row_sig(covering(before_cap, day), day) != _row_sig(covering(after_cap, day), day):
        return True
    day_start, day_end = local_day_bounds(day, zone)
    before_partial = sorted(
        (
            _incident_sig(r)
            for r in before_incidents
            if r.effect in PARTIAL_EFFECTS and _overlaps(r, day_start, day_end)
        ),
        key=lambda item: cast(int, item["id"]),
    )
    after_partial = sorted(
        (
            _incident_sig(r)
            for r in after_incidents
            if r.effect in PARTIAL_EFFECTS and _overlaps(r, day_start, day_end)
        ),
        key=lambda item: cast(int, item["id"]),
    )
    return before_partial != after_partial


def _validate_call_evidence(call_issues: Sequence[MethodIssue]) -> tuple[RecordedCall, ...]:
    validated: list[RecordedCall] = []
    for row in call_issues:
        if not isinstance(row.inputs, dict):
            raise TypeError("Recorded inputs are not an object.")
        call = recorded_call(row)
        if call.as_of.utcoffset() is None:
            raise ValueError("Recorded as_of has no UTC offset.")
        if call.meter_known_by is not None and call.meter_known_by.utcoffset() is None:
            raise ValueError("Recorded meter_known_by has no UTC offset.")
        meter_window(call.site, call.meter_known_by)
        validated.append(call)
    return tuple(validated)


def _safe_refused_call(
    key: CallKey,
    call_issues: Sequence[MethodIssue],
    *,
    current_cap_rows: Sequence[Row],
    current_incidents: Sequence[IncidentEvidence],
    zone: str,
    today: date,
    reason: ForecastUpdateRefusalReason,
    detail: str,
) -> RefusedCall:
    rep = call_issues[0]
    target_days = tuple(sorted({row.target_date for row in call_issues}))
    max_meter_end, _ = local_day_bounds(min(target_days), zone)
    effective_meter_end = min(max_meter_end, rep.reference_at)
    target_fp = call_fingerprint(
        key,
        target_days,
        capacity_rows_list=current_cap_rows,
        history_from=rep.facts.history_from,
        incidents=current_incidents,
        effective_meter_end=effective_meter_end,
        zone=zone,
    )
    day_fps = {
        row.target_date: day_fingerprint(
            row.target_date,
            capacity_rows_list=current_cap_rows,
            history_from=rep.facts.history_from,
            incidents=current_incidents,
            zone=zone,
        )
        for row in call_issues
    }
    focus_date = max(target_days)
    is_forward = focus_date >= today
    lane = ForecastUpdateLane.FORWARD if is_forward else ForecastUpdateLane.BACKGROUND
    priority_band = 0 if is_forward else 2
    auto_candidate = any(_is_automatic_candidate(row, zone) for row in call_issues)
    return RefusedCall(
        call_key=key,
        lane=lane,
        priority_band=priority_band,
        focus_date=focus_date,
        automatic_candidate=auto_candidate,
        target_call_fingerprint=target_fp,
        day_fingerprints=day_fps,
        issue_dates=tuple((row.pk, row.target_date) for row in call_issues),
        reason=reason,
        detail=detail[:200],
    )


def assess_plant_calls(
    plant: Plant,
    now: datetime,
    *,
    today_date: date | None = None,
    target_dates: Iterable[date] | None = None,
) -> PlantAssessment:
    if plant.current_configuration is None:
        return PlantAssessment((), (), {})
    current_cap = latest_capacity(plant.pk, as_of=now)
    if current_cap is None:
        return PlantAssessment((), (), {})
    current_cap_rows = capacity_rows(current_cap)
    zone = plant.region.timezone
    today = now.astimezone(ZoneInfo(zone)).date() if today_date is None else today_date

    base_qs = eligible_live_issues(plant)
    if target_dates is not None:
        wanted = set(target_dates)
        if not wanted:
            return PlantAssessment((), (), {})
        pairs = list(
            base_qs.filter(target_date__in=wanted).values_list("reference_at", "slot_at").distinct()
        )
        if not pairs:
            return PlantAssessment((), (), {})
        pair_filter = Q()
        for ref_at, slot_at in pairs:
            pair_filter |= Q(reference_at=ref_at, slot_at=slot_at)
        base_qs = base_qs.filter(pair_filter)
    issues = list(
        base_qs.select_related("configuration", "facts", "capacity")
        .prefetch_related("capacity__rows__arrays", "capacity__rows__stations")
        .order_by("reference_at", "slot_at", "target_date", "pk")
    )
    if not issues:
        return PlantAssessment((), (), {})

    issue_ids = [row.pk for row in issues]
    versions_by_issue: dict[int, list[MethodIssueVersion]] = defaultdict(list)
    for version in (
        MethodIssueVersion.objects.filter(plant=plant, issue_id__in=issue_ids)
        .select_related("capacity")
        .prefetch_related("capacity__rows__arrays", "capacity__rows__stations")
        .order_by("issue_id", "-version_number")
    ):
        versions_by_issue[version.issue_id].append(version)

    refusals_by_issue: dict[int, set[tuple[str, str]]] = defaultdict(set)
    for issue_id, call_fp, day_fp in MethodIssueRefusal.objects.filter(
        plant=plant, issue_id__in=issue_ids
    ).values_list("issue_id", "call_fingerprint", "day_fingerprint"):
        refusals_by_issue[issue_id].add((call_fp, day_fp))

    earliest_history = min(
        _history_start(row.facts.history_from, current_cap_rows) for row in issues
    )
    latest_target = max(row.target_date for row in issues)
    global_start, _ = local_day_bounds(earliest_history, zone)
    _, global_end = local_day_bounds(latest_target, zone)
    current_incidents = select_incidents(plant.pk, global_start, global_end, now)

    cap_rows_cache: dict[int, tuple[Row, ...]] = {current_cap.pk: current_cap_rows}
    revision_cache: dict[int, IncidentEvidence] = {
        row.revision_id: row for row in current_incidents
    }

    grouped: dict[CallKey, list[MethodIssue]] = defaultdict(list)
    for row in issues:
        grouped[call_key_for_issue(row, zone)].append(row)

    due: list[DueCall] = []
    refused: list[RefusedCall] = []
    retained_refused: dict[CallKey, str] = {}
    for key, call_issues in grouped.items():
        rep = call_issues[0]
        try:
            _validate_call_evidence(call_issues)
            target_days = _recorded_target_days(call_issues, zone)
            effective_meter_end = _call_effective_meter_end(rep, target_days, zone)
        except _MALFORMED_EVIDENCE_ERRORS as exc:
            logger.warning(
                "forecast_update_malformed_evidence plant_id=%s call_scope=%s slot_at=%s "
                "error_type=%s",
                plant.pk,
                key.call_scope,
                key.slot_at.isoformat(),
                type(exc).__name__,
            )
            refused.append(
                _safe_refused_call(
                    key,
                    call_issues,
                    current_cap_rows=current_cap_rows,
                    current_incidents=current_incidents,
                    zone=zone,
                    today=today,
                    reason=ForecastUpdateRefusalReason.INPUTS_MISMATCHED,
                    detail=f"malformed_recorded_inputs:{type(exc).__name__}",
                )
            )
            continue

        if rep.capacity_id not in cap_rows_cache:
            cap_rows_cache[rep.capacity_id] = capacity_rows(rep.capacity)
        issue_cap_rows = cap_rows_cache[rep.capacity_id]

        latest_versions = [
            versions_by_issue[row.pk][0] if versions_by_issue[row.pk] else None
            for row in call_issues
        ]
        rep_version = latest_versions[0]

        target_fp = call_fingerprint(
            key,
            target_days,
            capacity_rows_list=current_cap_rows,
            history_from=rep.facts.history_from,
            incidents=current_incidents,
            effective_meter_end=effective_meter_end,
            zone=zone,
        )

        day_fps = {
            row.target_date: day_fingerprint(
                row.target_date,
                capacity_rows_list=current_cap_rows,
                history_from=rep.facts.history_from,
                incidents=current_incidents,
                zone=zone,
            )
            for row in call_issues
        }

        # Already committed at target_fp for every target issue in the call.
        if all(ver is not None and ver.call_fingerprint == target_fp for ver in latest_versions):
            continue

        # Already permanently refused at (target_fp, day_fp) for every target issue in the call.
        if all(
            (target_fp, day_fps[row.target_date]) in refusals_by_issue[row.pk]
            for row in call_issues
        ):
            retained_refused[key] = target_fp
            continue

        call_first = _history_start(rep.facts.history_from, current_cap_rows)
        call_history_start, _ = local_day_bounds(call_first, zone)
        _, call_target_end = local_day_bounds(max(target_days), zone)

        try:
            as_issued_incidents = _baseline_incidents_for_call(
                plant.pk,
                rep,
                None,
                history_start_at=call_history_start,
                target_end_at=call_target_end,
                effective_meter_end=effective_meter_end,
                revision_cache=revision_cache,
            )
            # Baseline for scope/priority/reason is the served state (latest version or as-issued).
            if rep_version is not None:
                if rep_version.capacity_id not in cap_rows_cache:
                    cap_rows_cache[rep_version.capacity_id] = capacity_rows(rep_version.capacity)
                baseline_cap_rows = cap_rows_cache[rep_version.capacity_id]
                baseline_incidents = _baseline_incidents_for_call(
                    plant.pk,
                    rep,
                    rep_version,
                    history_start_at=call_history_start,
                    target_end_at=call_target_end,
                    effective_meter_end=effective_meter_end,
                    revision_cache=revision_cache,
                )
            else:
                baseline_cap_rows = issue_cap_rows
                baseline_incidents = as_issued_incidents
        except _MALFORMED_EVIDENCE_ERRORS as exc:
            logger.warning(
                "forecast_update_malformed_evidence plant_id=%s call_scope=%s slot_at=%s "
                "error_type=%s",
                plant.pk,
                key.call_scope,
                key.slot_at.isoformat(),
                type(exc).__name__,
            )
            refused.append(
                _safe_refused_call(
                    key,
                    call_issues,
                    current_cap_rows=current_cap_rows,
                    current_incidents=current_incidents,
                    zone=zone,
                    today=today,
                    reason=ForecastUpdateRefusalReason.INPUTS_MISMATCHED,
                    detail=f"malformed_recorded_inputs:{type(exc).__name__}",
                )
            )
            continue

        as_issued_fp = call_fingerprint(
            key,
            target_days,
            capacity_rows_list=issue_cap_rows,
            history_from=rep.facts.history_from,
            incidents=as_issued_incidents,
            effective_meter_end=effective_meter_end,
            zone=zone,
        )
        if all(ver is None for ver in latest_versions) and target_fp == as_issued_fp:
            continue

        direct_changed_days = [
            day
            for day in target_days
            if _direct_day_changed(
                day,
                before_cap=baseline_cap_rows,
                after_cap=current_cap_rows,
                before_incidents=baseline_incidents,
                after_incidents=current_incidents,
                zone=zone,
            )
        ]

        baseline_relevant = _relevant_incidents(
            baseline_incidents,
            history_start_at=call_history_start,
            meter_end_at=effective_meter_end,
            target_end_at=call_target_end,
        )
        current_relevant = _relevant_incidents(
            current_incidents,
            history_start_at=call_history_start,
            meter_end_at=effective_meter_end,
            target_end_at=call_target_end,
        )
        meter_ceil_day = (
            (effective_meter_end - timedelta(microseconds=1)).astimezone(ZoneInfo(zone)).date()
        )
        cap_changed, cap_spans = _capacity_changed_spans(
            baseline_cap_rows,
            current_cap_rows,
            first_day=call_first,
            last_day=max(target_days),
        )
        outage_changed, outage_spans = _incident_changed_spans(
            baseline_relevant,
            current_relevant,
            floor_day=call_first,
            ceil_day=max(max(target_days), meter_ceil_day),
            zone=zone,
        )
        changed_spans = [*cap_spans, *outage_spans]

        is_forward = max(target_days) >= today
        auto_candidate = any(_is_automatic_candidate(row, zone) for row in call_issues)
        if is_forward:
            lane = ForecastUpdateLane.FORWARD
            if any(day in (today, today + timedelta(days=1)) for day in direct_changed_days):
                priority_band = 0
            else:
                priority_band = 1
        else:
            lane = ForecastUpdateLane.BACKGROUND
            is_direct = bool(direct_changed_days)
            is_tail = (not is_direct) and any(
                span_start < day <= span_end + timedelta(days=PAST_TRAINING_TAIL_DAYS)
                for day in target_days
                for span_start, span_end in changed_spans
            )
            if not is_direct and not is_tail:
                continue
            if is_direct:
                priority_band = 2 if auto_candidate else 4
            else:
                priority_band = 3 if auto_candidate else 5

        if outage_changed:
            reason = IssueVersionReason.OUTAGE_RECORD
        elif cap_changed:
            reason = IssueVersionReason.CAPACITY_RECORD
        else:
            reason = IssueVersionReason.OUTAGE_RECORD

        call_incidents = [
            row
            for row in current_incidents
            if _overlaps(row, call_history_start, max(effective_meter_end, call_target_end))
        ]
        due.append(
            DueCall(
                call_key=key,
                lane=lane,
                priority_band=priority_band,
                focus_date=max(target_days),
                automatic_candidate=auto_candidate,
                target_call_fingerprint=target_fp,
                reason=reason,
                target_days=target_days,
                issue_ids=tuple(row.pk for row in call_issues),
                day_fingerprints=day_fps,
                incident_revision_ids=tuple(sorted(row.revision_id for row in call_incidents)),
                capacity=current_cap,
            )
        )
    return PlantAssessment(tuple(due), tuple(refused), retained_refused)


def assess_plant_due_calls(
    plant: Plant,
    now: datetime,
    *,
    today_date: date | None = None,
    target_dates: Iterable[date] | None = None,
) -> list[DueCall]:
    return list(
        assess_plant_calls(plant, now, today_date=today_date, target_dates=target_dates).due
    )


def due_call_keys(
    plant: Plant,
    now: datetime,
    *,
    target_dates: Iterable[date] | None = None,
) -> set[tuple[datetime, datetime, str]]:
    if plant.forecast_updates_dirty_since is None:
        return set()
    return {
        (item.call_key.reference_at, item.call_key.slot_at, item.call_key.call_scope)
        for item in assess_plant_due_calls(plant, now, target_dates=target_dates)
    }
