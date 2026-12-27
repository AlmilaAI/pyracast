import hashlib
import itertools
import logging
from collections import defaultdict
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime, timedelta
from typing import cast
from zoneinfo import ZoneInfo

from django.db.models import (
    BooleanField,
    Case,
    F,
    Max,
    OuterRef,
    Q,
    QuerySet,
    Subquery,
    Value,
    When,
)

from pyracast.epias import TIMEZONE as EPIAS_TIMEZONE
from pyracast.forecast_method.levels import METER_LAG_DAYS
from pyracast.incidents.capacity_in_service import dated_facts_in_service, partial_outages
from pyracast.incidents.capacity_timeline import CapacityTimeline, capacity_timeline
from pyracast.incidents.evidence import (
    IncidentEvidence,
    false_zeros,
    incident_evidence,
    plant_incident_revisions,
    select_incidents_from_revisions,
)
from pyracast.incidents.models import PARTIAL_EFFECTS, IncidentRevision
from pyracast.json_transforms import KT
from pyracast.local_time import local_day_bounds
from pyracast.metering.models import EpiasSnapshot
from pyracast.outage_engine.stops import Span
from pyracast.plants.capacity import (
    Row,
    capacity_rows,
    details,
    latest_capacity,
)
from pyracast.plants.incident_policy import excludes_meter_hours
from pyracast.plants.issued_forecasts import issue_at_current_location
from pyracast.plants.models import (
    ForecastUpdateCallScope,
    ForecastUpdateLane,
    ForecastUpdateRefusalReason,
    ForecastUpdateState,
    ForecastUpdateStatus,
    IssueVersionReason,
    MeasurementBasis,
    MethodIssue,
    MethodIssueOrigin,
    MethodIssueRefusal,
    MethodIssueStatus,
    MethodIssueVersion,
    Plant,
    PlantCapacity,
    ProductionObservation,
    plant_is_update_eligible,
)
from pyracast.provider_readings import decode_provider_hour
from pyracast.stored_data import DamagedStoredDataError

from .assemble import canonical_json, slot_day
from .inputs import (
    RecordedCall,
    meter_window,
    pinned_ids,
    pins_reads,
    recorded_call,
    recorded_left_out,
)

logger = logging.getLogger(__name__)
PAST_TRAINING_TAIL_DAYS = 31
FORECAST_UPDATE_MAX_ATTEMPTS = 5
_MALFORMED_EVIDENCE_ERRORS = (KeyError, TypeError, ValueError, LookupError, DamagedStoredDataError)
_ISSUE_DEFERRED_BLOBS = ("payloads", "outage_scenarios", "steps", "stages", "diagnostics")
_VERSION_DEFERRED_BLOBS = ("payloads", "steps", "stages", "diagnostics")
_FORECAST_SNAPSHOT_FIELDS = (
    "starts_at",
    "ends_at",
    "cancelled_at",
    "effect",
    "stations_out",
    "available_dc_mw",
)

type EffectiveValue = tuple[object, ...]
type EffectiveSeries = tuple[tuple[date, EffectiveValue], ...]
type LayoutSeries = tuple[tuple[date, dict[str, object]], ...]


@dataclass(frozen=True, slots=True)
class CallKey:
    reference_at: datetime
    slot_at: datetime
    call_scope: str


@dataclass(frozen=True, slots=True)
class CallOrder:
    lane: ForecastUpdateLane
    priority_band: int
    focus_date: date


@dataclass(frozen=True, slots=True)
class DueCall:
    call_key: CallKey
    lane: str
    priority_band: int
    focus_date: date
    directly_covered: bool
    automatic_candidate: bool
    target_call_fingerprint: str
    reason: str
    target_days: tuple[date, ...]
    issue_ids: tuple[int, ...]
    day_fingerprints: Mapping[date, str]
    incident_revision_ids: tuple[int, ...]
    capacity: PlantCapacity
    due_since: datetime | None = None

    @property
    def target_issues(self) -> list[list[int | str]]:
        return [
            [key, fp]
            for key, fp in zip(self.issue_ids, self.day_fingerprints.values(), strict=True)
        ]


@dataclass(frozen=True, slots=True)
class RefusedCall:
    call_key: CallKey
    lane: str
    priority_band: int
    focus_date: date
    directly_covered: bool
    automatic_candidate: bool
    target_call_fingerprint: str
    day_fingerprints: Mapping[date, str]
    issue_dates: tuple[tuple[int, date], ...]
    reason: ForecastUpdateRefusalReason
    detail: str
    due_since: datetime | None = None


@dataclass(frozen=True, slots=True)
class PlantAssessment:
    due: tuple[DueCall, ...]
    refused: tuple[RefusedCall, ...]
    retained_refused: Mapping[CallKey, str] = field(default_factory=dict)
    unassessable: frozenset[CallKey] = frozenset()


class UnassessableCallError(ValueError):
    pass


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


def eligible_live_issues(plant: Plant, *, today: date) -> QuerySet[MethodIssue]:
    if not plant_is_update_eligible(plant) or (config := plant.current_configuration) is None:
        return MethodIssue.objects.none()
    rows = MethodIssue.objects.customer_visible().filter(
        plant=plant,
        origin=MethodIssueOrigin.LIVE,
        status=MethodIssueStatus.ISSUED,
        mode="paid",
        configuration__isnull=False,
        configuration__measurement_basis=config.measurement_basis,
    )
    newest_forward = Subquery(
        rows.filter(target_date=OuterRef("target_date"))
        .filter(issue_at_current_location())
        .order_by("-reference_at", "-slot_at", "-issued_at", "-pk")
        .values("pk")[:1]
    )
    return cast(
        QuerySet[MethodIssue],
        rows.filter(
            (
                Q(target_date__gte=today)
                & issue_at_current_location()
                & (Q(pk=newest_forward) | Q(issued_at__lt=F("cutoff_at")))
            )
            | Q(target_date__lt=today, issued_at__lt=F("cutoff_at"))
        ).annotate(
            is_newest_forward=Case(
                When(Q(target_date__gte=today) & Q(pk=newest_forward), then=Value(True)),
                default=Value(False),
                output_field=BooleanField(),
            )
        ),
    )


def eligible_call_issues(plant: Plant, call_key: CallKey, *, today: date) -> list[MethodIssue]:
    if not plant_is_update_eligible(plant):
        return []
    zone = plant.region.timezone
    candidates = list(
        eligible_live_issues(plant, today=today)
        .filter(reference_at=call_key.reference_at, slot_at=call_key.slot_at)
        .annotate(correction_withheld=KT("diagnostics__correction_withheld"))
        .defer(*_ISSUE_DEFERRED_BLOBS)
        .select_related("configuration", "facts", "capacity")
        .prefetch_related("capacity__rows__arrays", "capacity__rows__stations")
        .order_by("target_date", "pk")
    )
    return [row for row in candidates if call_scope_for_issue(row, zone) == call_key.call_scope]


def merge_time_spans(spans: Sequence[Span]) -> tuple[Span, ...]:
    if not spans:
        return ()
    ordered = sorted(spans)
    merged: list[Span] = [ordered[0]]
    for start, end in ordered[1:]:
        prev_start, prev_end = merged[-1]
        if start <= prev_end:
            merged[-1] = (prev_start, max(prev_end, end))
        else:
            merged.append((start, end))
    return tuple(merged)


@dataclass(frozen=True, slots=True)
class MeterExclusions:
    """A recorded outage leaves out all its hours, a planned one only those without production,
    and an answered question the zeros from its hours until production."""

    recorded: tuple[Span, ...]
    planned: tuple[Span, ...]
    false_zeros: tuple[Span, ...] = ()

    def as_json(self) -> dict[str, list[list[str]]]:
        kinds = {"exclusions": self.recorded}
        if self.planned:
            kinds["planned_exclusions"] = self.planned
        if self.false_zeros:
            kinds["false_zeros"] = self.false_zeros
        return {
            name: [[start.isoformat(), end.isoformat()] for start, end in spans]
            for name, spans in kinds.items()
        }


def clipped_meter_exclusions(
    incidents: Sequence[IncidentEvidence],
    start_at: datetime,
    end_at: datetime,
    answered: Sequence[Span] = (),
) -> MeterExclusions:
    return MeterExclusions(
        recorded=_clipped_stops(incidents, start_at, end_at, planned=False),
        planned=_clipped_stops(incidents, start_at, end_at, planned=True),
        false_zeros=_clipped(answered, start_at, end_at),
    )


def _clipped(
    spans: Iterable[tuple[datetime, datetime | None]], start_at: datetime, end_at: datetime
) -> tuple[Span, ...]:
    first, last = start_at.astimezone(UTC), end_at.astimezone(UTC)
    clipped = (
        (max(start.astimezone(UTC), first), last if end is None else min(end.astimezone(UTC), last))
        for start, end in spans
    )
    return merge_time_spans([(start, end) for start, end in clipped if start < end])


def _clipped_stops(
    incidents: Sequence[IncidentEvidence], start_at: datetime, end_at: datetime, *, planned: bool
) -> tuple[Span, ...]:
    return _clipped(
        (
            (row.starts_at, row.ends_at)
            for row in incidents
            if row.planned == planned and excludes_meter_hours(row)
        ),
        start_at,
        end_at,
    )


def _layout_value(row: Row) -> dict[str, object]:
    full = details(row)
    return {
        "arrays": full["arrays"],
        "storage": full["storage"],
        "other_generation": full["other_generation"],
    }


def effective_layouts_series(rows: Sequence[Row]) -> LayoutSeries:
    built: list[tuple[date, dict[str, object]]] = []
    for row in rows:
        value = _layout_value(row)
        if not built or built[-1][1] != value:
            built.append((row.first_day, value))
    return tuple(built)


def effective_facts_series(
    rows: Sequence[Row],
    incidents: Sequence[IncidentEvidence],
    zone: str,
    measurement_basis: str,
) -> EffectiveSeries:
    if not rows:
        raise UnassessableCallError("Capacity revision has no rows")
    outages = partial_outages(incidents)
    facts = tuple(
        (entry.first_day, (entry.dc_mw, entry.export_limit_mw))
        for entry in dated_facts_in_service(rows, outages, zone, measurement_basis)
    )
    timeline = capacity_timeline(rows, outages, zone)
    return tuple(
        (day, (*(value_on_day(facts, day) or ()), _inverter_ac_on(timeline, day)))
        for day in timeline.change_days()
    )


def _inverter_ac_on(timeline: CapacityTimeline, day: date) -> EffectiveValue:
    """What the day starts with and each change within it: a station can stop at any hour."""
    start, end = local_day_bounds(day, timeline.zone)
    changes = [
        (period.starts_at.astimezone(UTC).isoformat(), period.capacity.inverter_ac_mw)
        for period in timeline.periods
        if start < period.starts_at < end
    ]
    return (timeline.at(start).capacity.inverter_ac_mw, *changes)


def call_facts(
    rows: Sequence[Row],
    incidents: Sequence[IncidentEvidence],
    zone: str,
    basis: str,
    history_from: date,
    last: date,
) -> EffectiveSeries:
    first = _history_start(history_from, rows)
    if first > last:
        return ()
    start, _ = local_day_bounds(first, zone)
    _, end = local_day_bounds(last, zone)
    anchor = next(row for row in reversed(rows) if row.first_day <= first)
    bounded = (
        replace(anchor, first_day=first),
        *(row for row in rows if first < row.first_day <= last),
    )
    active = tuple(row for row in incidents if _overlaps(row, start, end))
    return effective_facts_series(bounded, active, zone, basis)


def value_on_day[T](series: Sequence[tuple[date, T]], day: date) -> T | None:
    chosen: T | None = None
    for start_day, value in series:
        if start_day <= day:
            chosen = value
        else:
            break
    return chosen


def clipped_series[T](
    series: Sequence[tuple[date, T]], first_day: date, last_day: date
) -> list[dict[str, object]]:
    if first_day > last_day or not series:
        return []
    initial = value_on_day(series, first_day)
    if initial is None:
        return []
    clipped: list[tuple[date, T]] = [(first_day, initial)]
    for step_day, value in series:
        if first_day < step_day <= last_day and value != clipped[-1][1]:
            clipped.append((step_day, value))
    return [{"first_day": d.isoformat(), "value": val} for d, val in clipped]


def _series_changed_spans[T](
    before: Sequence[tuple[date, T]],
    after: Sequence[tuple[date, T]],
    *,
    first_day: date,
    last_day: date,
) -> list[tuple[date, date]]:
    if first_day > last_day:
        return []
    points = sorted(
        {
            first_day,
            last_day + timedelta(days=1),
            *(d for d, _ in before if first_day < d <= last_day),
            *(d for d, _ in after if first_day < d <= last_day),
        }
    )
    spans: list[tuple[date, date]] = []
    for left, right in itertools.pairwise(points):
        if value_on_day(before, left) != value_on_day(after, left):
            spans.append((left, right - timedelta(days=1)))
    return spans


def _point_in_spans(moment: datetime, spans: Sequence[Span]) -> bool:
    return any(start <= moment < end for start, end in spans)


def exclusion_changed_spans(
    before: Sequence[Span], after: Sequence[Span], *, zone: str
) -> list[tuple[date, date]]:
    if before == after:
        return []
    edges = sorted({edge for start, end in (*before, *after) for edge in (start, end)})
    tz = ZoneInfo(zone)
    spans: list[tuple[date, date]] = []
    for left, right in itertools.pairwise(edges):
        if _point_in_spans(left, before) != _point_in_spans(left, after):
            s_day = left.astimezone(tz).date()
            e_day = (right - timedelta(microseconds=1)).astimezone(tz).date()
            spans.append((s_day, e_day))
    return spans


def effective_changed_spans(
    *,
    before_layouts: LayoutSeries,
    after_layouts: LayoutSeries,
    before_facts: EffectiveSeries,
    after_facts: EffectiveSeries,
    before_exclusions: MeterExclusions,
    after_exclusions: MeterExclusions,
    first_day: date,
    last_day: date,
    zone: str,
) -> tuple[list[tuple[date, date]], list[tuple[date, date]], list[tuple[date, date]]]:
    layout_spans = _series_changed_spans(
        before_layouts, after_layouts, first_day=first_day, last_day=last_day
    )
    fact_spans = _series_changed_spans(
        before_facts, after_facts, first_day=first_day, last_day=last_day
    )
    excl_spans = [
        *exclusion_changed_spans(before_exclusions.recorded, after_exclusions.recorded, zone=zone),
        *exclusion_changed_spans(before_exclusions.planned, after_exclusions.planned, zone=zone),
        *exclusion_changed_spans(
            before_exclusions.false_zeros, after_exclusions.false_zeros, zone=zone
        ),
    ]
    return layout_spans, fact_spans, excl_spans


def _history_start(history_from: date, rows: Sequence[Row]) -> date:
    if not rows:
        raise UnassessableCallError("Capacity revision has no rows")
    return max(history_from, rows[0].first_day)


def _overlaps(row: IncidentEvidence, start: datetime, end: datetime) -> bool:
    if start >= end:
        return False
    return row.starts_at < end and (row.ends_at is None or row.ends_at > start)


def _parsed_meter_cutoff(reference_at: datetime, inputs: Mapping[str, object]) -> datetime:
    raw_known = inputs.get("meter_known_by")
    if isinstance(raw_known, str):
        try:
            known = datetime.fromisoformat(raw_known)
            if known.utcoffset() is not None:
                return known
        except ValueError:
            pass
    return reference_at


def recorded_meter_window_end(
    reference_at: datetime,
    inputs: Mapping[str, object],
    target_days: tuple[date, ...],
    zone: str,
) -> datetime:
    max_meter_end, _ = local_day_bounds(min(target_days), zone)
    lag_meter_end, _ = local_day_bounds(max(target_days) - timedelta(days=METER_LAG_DAYS - 1), zone)
    slot_start, slot_end = local_day_bounds(slot_day(reference_at, zone), zone)
    raw_known = inputs.get("meter_known_by")
    window_end = slot_start if isinstance(raw_known, str) else slot_end
    cutoff = _parsed_meter_cutoff(reference_at, inputs)
    return min(max_meter_end, lag_meter_end, window_end, cutoff)


def _latest_slot_day_meter_end(
    plant_id: int,
    measurement_basis: str,
    slot_start: datetime,
    bound: datetime,
    cutoff: datetime,
    snapshot_ids: Sequence[int] | None,
) -> datetime | None:
    """Latest end of any reading on the slot day that the call could have read before `cutoff`."""
    latest: datetime | None = ProductionObservation.objects.filter(
        plant_id=plant_id,
        measurement_basis=measurement_basis,
        is_reverted=False,
        created_at__lte=cutoff,
        ends_at__gt=slot_start,
        ends_at__lte=bound,
    ).aggregate(latest=Max("ends_at"))["latest"]
    if measurement_basis == MeasurementBasis.NET_EXPORT and snapshot_ids:
        first_market_day = slot_start.astimezone(EPIAS_TIMEZONE).date()
        for target_date, readings in EpiasSnapshot.objects.filter(
            pk__in=snapshot_ids,
            target_date__gte=first_market_day,
            available_at__lte=cutoff,
            collected_at__lte=cutoff,
        ).values_list("target_date", "readings"):
            for value in readings:
                hour = decode_provider_hour(value, target_date, EPIAS_TIMEZONE)
                if hour is None:
                    continue
                if (
                    hour.end > slot_start
                    and hour.end <= bound
                    and hour.end <= cutoff
                    and (latest is None or hour.end > latest)
                ):
                    latest = hour.end
    return latest


def effective_meter_window_end(
    plant_id: int,
    measurement_basis: str,
    reference_at: datetime,
    inputs: Mapping[str, object],
    target_days: tuple[date, ...],
    zone: str,
    *,
    snapshot_ids: Sequence[int] | None = None,
    slot_day_cache: dict[tuple[datetime, datetime, datetime, tuple[int, ...]], datetime]
    | None = None,
) -> datetime:
    """Tightest immutable bound on meter hours that this call can actually read and learn from.

    Every forecast model masks meter days past ``D - METER_LAG_DAYS``, and the meter reader never
    loads intervals ending after the call's cutoff. When a morning ahead call still spans part of
    its own slot day (for ``D + 2``), check whether any pinned reading exists on that day before
    the cutoff; if none does, stops starting on the slot day cannot change any figure.
    """
    bound = recorded_meter_window_end(reference_at, inputs, target_days, zone)
    slot_start, _ = local_day_bounds(slot_day(reference_at, zone), zone)
    if bound <= slot_start:
        return bound
    cutoff = _parsed_meter_cutoff(reference_at, inputs)
    pins = tuple(sorted(snapshot_ids)) if snapshot_ids else ()
    cache_key = (slot_start, bound, cutoff, pins)
    if slot_day_cache is not None and cache_key in slot_day_cache:
        return slot_day_cache[cache_key]
    latest = _latest_slot_day_meter_end(
        plant_id, measurement_basis, slot_start, bound, cutoff, pins
    )
    resolved = slot_start if latest is None else min(bound, latest)
    if slot_day_cache is not None:
        slot_day_cache[cache_key] = resolved
    return resolved


def day_fingerprint(
    target_date: date,
    *,
    capacity_rows_list: Sequence[Row],
    history_from: date,
    incidents: Sequence[IncidentEvidence],
    zone: str,
    answered: Sequence[Span],
    layouts: LayoutSeries,
    facts: EffectiveSeries,
) -> str:
    first = _history_start(history_from, capacity_rows_list)
    history_start_at, _ = local_day_bounds(first, zone)
    day_start, _ = local_day_bounds(target_date, zone)
    exclusions = clipped_meter_exclusions(incidents, history_start_at, day_start, answered)
    payload = {
        "v": 2,
        "day": target_date.isoformat(),
        "history_start": first.isoformat(),
        "layouts": clipped_series(layouts, first, target_date),
        "facts": clipped_series(facts, first, target_date),
        **exclusions.as_json(),
    }
    return hashlib.sha256(canonical_json(payload).encode("utf-8")).hexdigest()


def _day_fingerprints(
    call_issues: Sequence[MethodIssue],
    *,
    capacity_rows_list: Sequence[Row],
    history_from: date,
    incidents: Sequence[IncidentEvidence],
    answered: Sequence[Span],
    zone: str,
    layouts: LayoutSeries,
    facts: EffectiveSeries,
) -> dict[date, str]:
    return {
        row.target_date: day_fingerprint(
            row.target_date,
            capacity_rows_list=capacity_rows_list,
            history_from=history_from,
            incidents=incidents,
            answered=answered,
            zone=zone,
            layouts=layouts,
            facts=facts,
        )
        for row in call_issues
    }


def call_fingerprint(
    call_key: CallKey,
    target_days: tuple[date, ...],
    *,
    capacity_rows_list: Sequence[Row],
    history_from: date,
    incidents: Sequence[IncidentEvidence],
    effective_meter_end: datetime,
    zone: str,
    answered: Sequence[Span] = (),
    layouts: LayoutSeries,
    facts: EffectiveSeries,
) -> str:
    first = _history_start(history_from, capacity_rows_list)
    history_start_at, _ = local_day_bounds(first, zone)
    last_day = max(target_days)
    exclusions = clipped_meter_exclusions(
        incidents, history_start_at, effective_meter_end, answered
    )
    payload = {
        "v": 2,
        "scope": call_key.call_scope,
        "reference_at": call_key.reference_at.astimezone(UTC).isoformat(),
        "slot_at": call_key.slot_at.astimezone(UTC).isoformat(),
        "target_days": [day.isoformat() for day in target_days],
        "history_start": first.isoformat(),
        "layouts": clipped_series(layouts, first, last_day),
        "facts": clipped_series(facts, first, last_day),
        **exclusions.as_json(),
    }
    return hashlib.sha256(canonical_json(payload).encode("utf-8")).hexdigest()


def _recorded_target_days(issues: Sequence[MethodIssue]) -> tuple[date, ...]:
    first = issues[0]
    raw = first.inputs.get("target_days")
    if isinstance(raw, list) and raw:
        parsed = tuple(date.fromisoformat(str(day)) for day in raw)
        if all(row.target_date in parsed for row in issues):
            return parsed
    return tuple(sorted({row.target_date for row in issues}))


def _is_automatic_candidate(issue: MethodIssue, zone: str) -> bool:
    return (
        slot_day(issue.reference_at, zone) < issue.target_date and issue.issued_at < issue.cutoff_at
    )


def _resolve_pinned_incidents(
    ids: list[int],
    *,
    revision_cache: dict[int, IncidentEvidence],
    revisions_by_pk: Mapping[int, IncidentRevision],
) -> tuple[IncidentEvidence, ...]:
    for rev_id in ids:
        if rev_id in revision_cache:
            continue
        if (preloaded := revisions_by_pk.get(rev_id)) is None:
            raise ValueError("Incident revision evidence is missing or belongs to another plant.")
        revision_cache[rev_id] = incident_evidence(preloaded)
    return tuple(revision_cache[rev_id] for rev_id in ids)


def _baseline_incidents_for_call(
    representative: MethodIssue,
    latest_version: MethodIssueVersion | None,
    *,
    history_start_at: datetime,
    target_end_at: datetime,
    effective_meter_end: datetime,
    revision_cache: dict[int, IncidentEvidence],
    revisions_by_incident: Mapping[int, Sequence[IncidentRevision]],
    revisions_by_pk: Mapping[int, IncidentRevision],
) -> tuple[IncidentEvidence, ...]:
    if latest_version is not None:
        return _resolve_pinned_incidents(
            pinned_ids(latest_version.incident_revision_ids),
            revision_cache=revision_cache,
            revisions_by_pk=revisions_by_pk,
        )
    if pins_reads(representative.inputs):
        return _resolve_pinned_incidents(
            pinned_ids(representative.inputs["incident_revision_ids"]),
            revision_cache=revision_cache,
            revisions_by_pk=revisions_by_pk,
        )
    call = recorded_call(representative)
    window = meter_window(call.site, call.meter_known_by)
    return select_incidents_from_revisions(
        revisions_by_incident,
        history_start_at,
        max(effective_meter_end, target_end_at),
        window.cutoff,
    )


def _direct_day_changed(
    day: date,
    *,
    before_layouts: LayoutSeries,
    after_layouts: LayoutSeries,
    before_facts: EffectiveSeries,
    after_facts: EffectiveSeries,
) -> bool:
    return value_on_day(before_layouts, day) != value_on_day(after_layouts, day) or value_on_day(
        before_facts, day
    ) != value_on_day(after_facts, day)


def power_in_service(
    capacity: PlantCapacity,
    incidents: Sequence[IncidentEvidence],
    day: date,
    zone: str,
    measurement_basis: str,
) -> tuple[object, ...]:
    """What the plant can produce with on the day: its layout, its power and its inverters."""
    rows = capacity_rows(capacity)
    facts = call_facts(rows, incidents, zone, measurement_basis, day, day)
    return value_on_day(effective_layouts_series(rows), day), value_on_day(facts, day)


def _snapshot_forecast_fields(snapshot: object) -> tuple[object, ...] | None:
    if not isinstance(snapshot, dict):
        return None
    return tuple(snapshot.get(field) for field in _FORECAST_SNAPSHOT_FIELDS)


def _evidence_forecast_fields(row: IncidentEvidence) -> tuple[object, ...]:
    return (
        row.starts_at.astimezone(UTC),
        None if row.ends_at is None else row.ends_at.astimezone(UTC),
        None if row.cancelled_at is None else row.cancelled_at.astimezone(UTC),
        row.effect,
        row.stations_out,
        row.available_dc_mw,
    )


def _incident_relevant_to_call(
    row: IncidentEvidence,
    *,
    call_history_start: datetime,
    exclusions_end: datetime,
    call_target_end: datetime,
) -> bool:
    if row.effect in PARTIAL_EFFECTS and _overlaps(row, call_history_start, call_target_end):
        return True
    return excludes_meter_hours(row) and _overlaps(row, call_history_start, exclusions_end)


def _incident_introducing_time(
    incident_id: int,
    cutoff: datetime,
    inc_revs_cache: dict[int, list[tuple[int, datetime, tuple[object, ...] | None]]],
) -> datetime | None:
    if incident_id not in inc_revs_cache:
        inc_revs_cache[incident_id] = [
            (rev.revision, rev.created_at, _snapshot_forecast_fields(rev.snapshot))
            for rev in IncidentRevision.objects.filter(
                incident_id=incident_id, created_at__lte=cutoff
            )
            .only("revision", "created_at", "snapshot")
            .order_by("revision")
        ]
    revs = inc_revs_cache[incident_id]
    if not revs:
        return None
    latest_fields = revs[-1][2]
    chosen_at = revs[-1][1]
    for _rev_num, created_at, fields in reversed(revs[:-1]):
        if fields == latest_fields:
            chosen_at = created_at
        else:
            break
    return chosen_at


def _capacity_introducing_time(
    plant_id: int,
    *,
    baseline_cap_rev: int,
    current_cap_rev: int,
    current_incidents: Sequence[IncidentEvidence],
    call_first: date,
    last_target_day: date,
    zone: str,
    measurement_basis: str,
    cutoff: datetime,
    cap_history_cache: dict[int, list[PlantCapacity]],
    cap_rows_cache: dict[int, tuple[Row, ...]],
    layouts_cache: dict[int, LayoutSeries],
) -> datetime | None:
    if current_cap_rev <= baseline_cap_rev:
        return None
    if plant_id not in cap_history_cache:
        cap_history_cache[plant_id] = list(
            PlantCapacity.objects.filter(plant_id=plant_id, recorded_at__lte=cutoff)
            .prefetch_related("rows__arrays", "rows__stations")
            .order_by("revision")
        )
    history = [
        c for c in cap_history_cache[plant_id] if baseline_cap_rev <= c.revision <= current_cap_rev
    ]
    if len(history) < 2:
        return None

    def _facts_under_outages(rows: tuple[Row, ...]) -> object:
        try:
            facts = call_facts(
                rows,
                current_incidents,
                zone,
                measurement_basis,
                call_first,
                last_target_day,
            )
        except ValueError:
            # An earlier list may not hold the stations or panels of an outage recorded after it.
            return None
        return clipped_series(facts, call_first, last_target_day)

    def _cap_signature(cap: PlantCapacity) -> tuple[date, object, object]:
        if cap.pk not in cap_rows_cache:
            cap_rows_cache[cap.pk] = capacity_rows(cap)
            layouts_cache[cap.pk] = effective_layouts_series(cap_rows_cache[cap.pk])
        rows = cap_rows_cache[cap.pk]
        layouts = layouts_cache[cap.pk]
        if not rows:
            return date.min, (), ()
        return (
            rows[0].first_day,
            clipped_series(layouts, call_first, last_target_day),
            _facts_under_outages(rows),
        )

    latest_sig = _cap_signature(history[-1])
    if latest_sig == _cap_signature(history[0]):
        return None
    chosen_at = history[-1].recorded_at
    for cap in reversed(history[1:-1]):
        if _cap_signature(cap) != latest_sig:
            break
        chosen_at = cap.recorded_at
    return chosen_at


def _target_due_since(
    plant_id: int,
    *,
    cutoff: datetime,
    baseline_cap_rev: int,
    current_cap_rev: int,
    baseline_incidents: Sequence[IncidentEvidence],
    current_incidents: Sequence[IncidentEvidence],
    call_first: date,
    last_target_day: date,
    call_history_start: datetime,
    exclusions_end: datetime,
    call_target_end: datetime,
    zone: str,
    measurement_basis: str,
    cap_history_cache: dict[int, list[PlantCapacity]],
    cap_rows_cache: dict[int, tuple[Row, ...]],
    layouts_cache: dict[int, LayoutSeries],
    inc_revs_cache: dict[int, list[tuple[int, datetime, tuple[object, ...] | None]]],
) -> datetime | None:
    candidates: list[datetime] = []
    cap_at = _capacity_introducing_time(
        plant_id,
        baseline_cap_rev=baseline_cap_rev,
        current_cap_rev=current_cap_rev,
        current_incidents=current_incidents,
        call_first=call_first,
        last_target_day=last_target_day,
        zone=zone,
        measurement_basis=measurement_basis,
        cutoff=cutoff,
        cap_history_cache=cap_history_cache,
        cap_rows_cache=cap_rows_cache,
        layouts_cache=layouts_cache,
    )
    if cap_at is not None:
        candidates.append(cap_at)

    base_rel = {
        row.incident_id: row
        for row in baseline_incidents
        if _incident_relevant_to_call(
            row,
            call_history_start=call_history_start,
            exclusions_end=exclusions_end,
            call_target_end=call_target_end,
        )
    }
    curr_rel = {
        row.incident_id: row
        for row in current_incidents
        if _incident_relevant_to_call(
            row,
            call_history_start=call_history_start,
            exclusions_end=exclusions_end,
            call_target_end=call_target_end,
        )
    }
    changed_ids: set[int] = set()
    for inc_id in base_rel.keys() | curr_rel.keys():
        b_row = base_rel.get(inc_id)
        c_row = curr_rel.get(inc_id)
        if (
            b_row is None
            or c_row is None
            or (
                b_row.revision_id != c_row.revision_id
                and _evidence_forecast_fields(b_row) != _evidence_forecast_fields(c_row)
            )
        ):
            changed_ids.add(inc_id)

    for inc_id in changed_ids:
        inc_at = _incident_introducing_time(inc_id, cutoff, inc_revs_cache)
        if inc_at is not None:
            candidates.append(inc_at)

    return max(candidates) if candidates else None


def change_introducing_time(
    issue: MethodIssue,
    baseline: MethodIssueVersion | None,
    version: MethodIssueVersion,
    *,
    cutoff: datetime,
) -> datetime | None:
    configuration = issue.configuration
    if configuration is None or not pins_reads(issue.inputs):
        return None
    zone = configuration.timezone
    days = _recorded_target_days((issue,))
    first = _history_start(issue.facts.history_from, capacity_rows(version.capacity))
    history_start, _ = local_day_bounds(first, zone)
    last_start, target_end = local_day_bounds(max(days), zone)
    meter_end = recorded_meter_window_end(issue.reference_at, issue.inputs, days, zone)
    effective_cutoff = min(cutoff, version.committed_at)
    all_revisions = plant_incident_revisions(issue.plant_id, version.committed_at)
    revisions_by_pk = {rev.pk: rev for revs in all_revisions.values() for rev in revs}
    revisions: dict[int, IncidentEvidence] = {}
    inc_revs_cache: dict[int, list[tuple[int, datetime, tuple[object, ...] | None]]] = {
        inc_id: [
            (rev.revision, rev.created_at, _snapshot_forecast_fields(rev.snapshot))
            for rev in revs
            if rev.created_at <= effective_cutoff
        ]
        for inc_id, revs in all_revisions.items()
    }

    def incidents(source: MethodIssueVersion | None) -> tuple[IncidentEvidence, ...]:
        return _baseline_incidents_for_call(
            issue,
            source,
            history_start_at=history_start,
            target_end_at=target_end,
            effective_meter_end=meter_end,
            revision_cache=revisions,
            revisions_by_incident=all_revisions,
            revisions_by_pk=revisions_by_pk,
        )

    return _target_due_since(
        issue.plant_id,
        cutoff=effective_cutoff,
        baseline_cap_rev=(baseline or issue).capacity.revision,
        current_cap_rev=version.capacity.revision,
        baseline_incidents=incidents(baseline),
        current_incidents=incidents(version),
        call_first=first,
        last_target_day=max(days),
        call_history_start=history_start,
        exclusions_end=last_start,
        call_target_end=target_end,
        zone=zone,
        measurement_basis=configuration.measurement_basis,
        cap_history_cache={},
        cap_rows_cache={},
        layouts_cache={},
        inc_revs_cache=inc_revs_cache,
    )


def target_due_since(
    revision_due_since: datetime | None,
    *,
    activation_at: datetime | None,
    fallback: datetime,
) -> datetime:
    """Return when a newly discovered or retargeted forecast update obligation starts."""
    candidates = [moment for moment in (revision_due_since, activation_at) if moment is not None]
    return max(candidates) if candidates else fallback


def _validate_call_evidence(call_issues: Sequence[MethodIssue]) -> tuple[RecordedCall, ...]:
    validated: list[RecordedCall] = []
    for row in call_issues:
        if not isinstance(row.inputs, dict):
            raise TypeError("Recorded inputs are not an object.")
        call = recorded_call(row)
        if call.target_days is not None:
            reference = slot_day(row.reference_at, call.site.plant.timezone)
            if any(not 0 <= (day - reference).days <= 2 for day in call.target_days):
                raise ValueError("Invalid recorded horizon")
        if call.as_of.utcoffset() is None:
            raise ValueError("Recorded as_of has no UTC offset.")
        if call.meter_known_by is not None and call.meter_known_by.utcoffset() is None:
            raise ValueError("Recorded meter_known_by has no UTC offset.")
        meter_window(call.site, call.meter_known_by)
        validated.append(call)
    return tuple(validated)


def _call_order(call_issues: Sequence[MethodIssue], today: date) -> CallOrder:
    newest_forward_days = {
        row.target_date
        for row in call_issues
        if getattr(row, "is_newest_forward", row.target_date >= today)
    }
    for day in (today + timedelta(days=1), today):
        if day in newest_forward_days:
            return CallOrder(ForecastUpdateLane.FORWARD, 0, day)
    if newest_forward_days:
        return CallOrder(ForecastUpdateLane.FORWARD, 1, max(newest_forward_days))
    return CallOrder(ForecastUpdateLane.BACKGROUND, 2, max(row.target_date for row in call_issues))


def _safe_refused_call(
    key: CallKey,
    call_issues: Sequence[MethodIssue],
    *,
    current_cap_rows: Sequence[Row],
    current_incidents: Sequence[IncidentEvidence],
    current_answered: Sequence[Span],
    current_layouts: LayoutSeries,
    current_facts: EffectiveSeries,
    zone: str,
    today: date,
    reason: ForecastUpdateRefusalReason,
    detail: str,
) -> RefusedCall:
    rep = call_issues[0]
    target_days = tuple(sorted({row.target_date for row in call_issues}))
    inputs_map: Mapping[str, object] = rep.inputs if isinstance(rep.inputs, dict) else {}
    effective_meter_end = recorded_meter_window_end(rep.reference_at, inputs_map, target_days, zone)
    target_fp = call_fingerprint(
        key,
        target_days,
        capacity_rows_list=current_cap_rows,
        history_from=rep.facts.history_from,
        incidents=current_incidents,
        answered=current_answered,
        effective_meter_end=effective_meter_end,
        zone=zone,
        layouts=current_layouts,
        facts=current_facts,
    )
    day_fps = _day_fingerprints(
        call_issues,
        capacity_rows_list=current_cap_rows,
        history_from=rep.facts.history_from,
        incidents=current_incidents,
        answered=current_answered,
        zone=zone,
        layouts=current_layouts,
        facts=current_facts,
    )
    order = _call_order(call_issues, today)
    auto_candidate = any(_is_automatic_candidate(row, zone) for row in call_issues)
    return RefusedCall(
        call_key=key,
        lane=order.lane,
        priority_band=order.priority_band,
        focus_date=order.focus_date,
        directly_covered=True,
        automatic_candidate=auto_candidate,
        target_call_fingerprint=target_fp,
        day_fingerprints=day_fps,
        issue_dates=tuple((row.pk, row.target_date) for row in call_issues),
        reason=reason,
        detail=detail[:200],
    )


def _latest_versions_by_issue(
    plant: Plant, issue_ids: Sequence[int]
) -> dict[int, MethodIssueVersion]:
    return {
        version.issue_id: version
        for version in (
            MethodIssueVersion.objects.filter(plant=plant, issue_id__in=issue_ids)
            .defer(*_VERSION_DEFERRED_BLOBS)
            .select_related("capacity")
            .prefetch_related("capacity__rows__arrays", "capacity__rows__stations")
            .order_by("issue_id", "-version_number")
            .distinct("issue_id")
        )
    }


def _evaluate_call(
    plant: Plant,
    key: CallKey,
    call_issues: Sequence[MethodIssue],
    *,
    now: datetime,
    today: date,
    zone: str,
    measurement_basis: str,
    current_cap: PlantCapacity,
    current_cap_rows: tuple[Row, ...],
    current_incidents: tuple[IncidentEvidence, ...],
    current_answered: tuple[Span, ...],
    current_layouts: LayoutSeries,
    latest_version_by_issue: Mapping[int, MethodIssueVersion],
    refusals_by_issue: Mapping[int, set[tuple[str, str]]],
    cap_rows_cache: dict[int, tuple[Row, ...]],
    layouts_cache: dict[int, LayoutSeries],
    cap_history_cache: dict[int, list[PlantCapacity]],
    inc_revs_cache: dict[int, list[tuple[int, datetime, tuple[object, ...] | None]]],
    revision_cache: dict[int, IncidentEvidence],
    revisions_by_incident: Mapping[int, Sequence[IncidentRevision]],
    revisions_by_pk: Mapping[int, IncidentRevision],
    slot_day_cache: dict[tuple[datetime, datetime, datetime, tuple[int, ...]], datetime],
) -> tuple[DueCall | None, RefusedCall | None, str | None]:
    rep = call_issues[0]
    try:
        validated_calls = _validate_call_evidence(call_issues)
        target_days = _recorded_target_days(call_issues)
        rep_call = validated_calls[0]
        effective_meter_end = effective_meter_window_end(
            plant.pk,
            measurement_basis,
            rep.reference_at,
            rep.inputs,
            target_days,
            zone,
            snapshot_ids=rep_call.snapshot_ids,
            slot_day_cache=slot_day_cache,
        )
    except _MALFORMED_EVIDENCE_ERRORS as exc:
        logger.warning(
            "forecast_update_malformed_evidence plant_id=%s call_scope=%s slot_at=%s error_type=%s",
            plant.pk,
            key.call_scope,
            key.slot_at.isoformat(),
            type(exc).__name__,
        )
        malformed_facts = call_facts(
            current_cap_rows,
            current_incidents,
            zone,
            measurement_basis,
            rep.facts.history_from,
            max(row.target_date for row in call_issues),
        )
        malformed_ref = _safe_refused_call(
            key,
            call_issues,
            current_cap_rows=current_cap_rows,
            current_incidents=current_incidents,
            current_answered=current_answered,
            current_layouts=current_layouts,
            current_facts=malformed_facts,
            zone=zone,
            today=today,
            reason=ForecastUpdateRefusalReason.INPUTS_MISMATCHED,
            detail=f"malformed_recorded_inputs:{type(exc).__name__}",
        )
        if all(
            (
                malformed_ref.target_call_fingerprint,
                malformed_ref.day_fingerprints[r.target_date],
            )
            in refusals_by_issue.get(r.pk, ())
            for r in call_issues
        ):
            return None, None, malformed_ref.target_call_fingerprint
        return None, malformed_ref, None

    current_facts = call_facts(
        current_cap_rows,
        current_incidents,
        zone,
        measurement_basis,
        rep.facts.history_from,
        max(target_days),
    )

    if rep.capacity_id not in cap_rows_cache:
        cap_rows_cache[rep.capacity_id] = capacity_rows(rep.capacity)
        layouts_cache[rep.capacity_id] = effective_layouts_series(cap_rows_cache[rep.capacity_id])
    issue_cap_rows = cap_rows_cache[rep.capacity_id]
    issue_layouts = layouts_cache[rep.capacity_id]

    latest_versions = [latest_version_by_issue.get(row.pk) for row in call_issues]
    rep_version = latest_versions[0]

    target_fp = call_fingerprint(
        key,
        target_days,
        capacity_rows_list=current_cap_rows,
        history_from=rep.facts.history_from,
        incidents=current_incidents,
        answered=current_answered,
        effective_meter_end=effective_meter_end,
        zone=zone,
        layouts=current_layouts,
        facts=current_facts,
    )
    day_fps = _day_fingerprints(
        call_issues,
        capacity_rows_list=current_cap_rows,
        history_from=rep.facts.history_from,
        incidents=current_incidents,
        answered=current_answered,
        zone=zone,
        layouts=current_layouts,
        facts=current_facts,
    )

    # Already committed at target_fp for every target issue in the call.
    if all(ver is not None and ver.call_fingerprint == target_fp for ver in latest_versions):
        return None, None, None

    # Already permanently refused at (target_fp, day_fp) for every target issue in the call.
    if all(
        (target_fp, day_fps[row.target_date]) in refusals_by_issue.get(row.pk, ())
        for row in call_issues
    ):
        return None, None, target_fp

    # Detect incompatible history bounds before any covering lookup outside either history.
    current_start = _history_start(rep.facts.history_from, current_cap_rows)
    issue_start = _history_start(rep.facts.history_from, issue_cap_rows)
    if (
        current_start != issue_start
        or current_cap_rows[0].first_day > min(target_days)
        or issue_cap_rows[0].first_day > min(target_days)
    ):
        return (
            None,
            _safe_refused_call(
                key,
                call_issues,
                current_cap_rows=current_cap_rows,
                current_incidents=current_incidents,
                current_answered=current_answered,
                current_layouts=current_layouts,
                current_facts=current_facts,
                zone=zone,
                today=today,
                reason=ForecastUpdateRefusalReason.HISTORY_START_CHANGED,
                detail="history_start_changed",
            ),
            None,
        )

    call_first = current_start
    call_history_start, _ = local_day_bounds(call_first, zone)
    _, call_target_end = local_day_bounds(max(target_days), zone)

    try:
        as_issued_answered = rep_call.left_out.asked
        as_issued_incidents = _baseline_incidents_for_call(
            rep,
            None,
            history_start_at=call_history_start,
            target_end_at=call_target_end,
            effective_meter_end=effective_meter_end,
            revision_cache=revision_cache,
            revisions_by_incident=revisions_by_incident,
            revisions_by_pk=revisions_by_pk,
        )
        if rep_version is not None:
            if rep_version.capacity_id not in cap_rows_cache:
                cap_rows_cache[rep_version.capacity_id] = capacity_rows(rep_version.capacity)
                layouts_cache[rep_version.capacity_id] = effective_layouts_series(
                    cap_rows_cache[rep_version.capacity_id]
                )
            baseline_cap_rows = cap_rows_cache[rep_version.capacity_id]
            baseline_layouts = layouts_cache[rep_version.capacity_id]
            baseline_incidents = _baseline_incidents_for_call(
                rep,
                rep_version,
                history_start_at=call_history_start,
                target_end_at=call_target_end,
                effective_meter_end=effective_meter_end,
                revision_cache=revision_cache,
                revisions_by_incident=revisions_by_incident,
                revisions_by_pk=revisions_by_pk,
            )
            baseline_answered = recorded_left_out(rep_version.inputs).asked
        else:
            baseline_answered = as_issued_answered
            baseline_cap_rows = issue_cap_rows
            baseline_layouts = issue_layouts
            baseline_incidents = as_issued_incidents
    except _MALFORMED_EVIDENCE_ERRORS as exc:
        logger.warning(
            "forecast_update_malformed_evidence plant_id=%s call_scope=%s slot_at=%s error_type=%s",
            plant.pk,
            key.call_scope,
            key.slot_at.isoformat(),
            type(exc).__name__,
        )
        return (
            None,
            _safe_refused_call(
                key,
                call_issues,
                current_cap_rows=current_cap_rows,
                current_incidents=current_incidents,
                current_answered=current_answered,
                current_layouts=current_layouts,
                current_facts=current_facts,
                zone=zone,
                today=today,
                reason=ForecastUpdateRefusalReason.INPUTS_MISMATCHED,
                detail=f"malformed_recorded_inputs:{type(exc).__name__}",
            ),
            None,
        )

    as_issued_facts = call_facts(
        issue_cap_rows,
        as_issued_incidents,
        zone,
        measurement_basis,
        call_first,
        max(target_days),
    )
    as_issued_fp = call_fingerprint(
        key,
        target_days,
        capacity_rows_list=issue_cap_rows,
        history_from=rep.facts.history_from,
        incidents=as_issued_incidents,
        answered=as_issued_answered,
        effective_meter_end=effective_meter_end,
        zone=zone,
        layouts=issue_layouts,
        facts=as_issued_facts,
    )
    if all(ver is None for ver in latest_versions) and target_fp == as_issued_fp:
        return None, None, None

    baseline_facts = (
        as_issued_facts
        if rep_version is None
        else call_facts(
            baseline_cap_rows,
            baseline_incidents,
            zone,
            measurement_basis,
            call_first,
            max(target_days),
        )
    )

    direct_changed_days = [
        day
        for day in target_days
        if _direct_day_changed(
            day,
            before_layouts=baseline_layouts,
            after_layouts=current_layouts,
            before_facts=baseline_facts,
            after_facts=current_facts,
        )
    ]

    before_exclusions = clipped_meter_exclusions(
        baseline_incidents, call_history_start, effective_meter_end, baseline_answered
    )
    after_exclusions = clipped_meter_exclusions(
        current_incidents, call_history_start, effective_meter_end, current_answered
    )
    layout_spans, fact_spans, excl_spans = effective_changed_spans(
        before_layouts=baseline_layouts,
        after_layouts=current_layouts,
        before_facts=baseline_facts,
        after_facts=current_facts,
        before_exclusions=before_exclusions,
        after_exclusions=after_exclusions,
        first_day=call_first,
        last_day=max(target_days),
        zone=zone,
    )
    changed_spans = [*layout_spans, *fact_spans, *excl_spans]

    active_days = tuple(sorted({row.target_date for row in call_issues}))
    order = _call_order(call_issues, today)
    is_direct = any(day in direct_changed_days for day in active_days)
    if order.lane == ForecastUpdateLane.BACKGROUND and max(active_days) < today and not is_direct:
        is_tail = any(
            span_start < day <= span_end + timedelta(days=PAST_TRAINING_TAIL_DAYS)
            for day in active_days
            for span_start, span_end in changed_spans
        )
        if not is_tail:
            return None, None, None

    cap_only_facts = bool(
        _series_changed_spans(
            call_facts(
                baseline_cap_rows, (), zone, measurement_basis, call_first, max(target_days)
            ),
            call_facts(current_cap_rows, (), zone, measurement_basis, call_first, max(target_days)),
            first_day=call_first,
            last_day=max(target_days),
        )
    )
    cap_changed = bool(layout_spans or fact_spans) or cap_only_facts
    outage_changed = bool(excl_spans) or bool(
        _series_changed_spans(
            call_facts(
                current_cap_rows,
                baseline_incidents,
                zone,
                measurement_basis,
                call_first,
                max(target_days),
            ),
            current_facts,
            first_day=call_first,
            last_day=max(target_days),
        )
    )
    reason = (
        IssueVersionReason.CAPACITY_RECORD
        if cap_changed and not outage_changed
        else IssueVersionReason.OUTAGE_RECORD
    )

    call_incidents = [
        row
        for row in current_incidents
        if _overlaps(row, call_history_start, max(effective_meter_end, call_target_end))
    ]
    baseline_cap_rev = (
        rep_version.capacity.revision if rep_version is not None else rep.capacity.revision
    )
    derived_due_since = _target_due_since(
        plant.pk,
        cutoff=now,
        baseline_cap_rev=baseline_cap_rev,
        current_cap_rev=current_cap.revision,
        baseline_incidents=baseline_incidents,
        current_incidents=current_incidents,
        call_first=call_first,
        last_target_day=max(target_days),
        call_history_start=call_history_start,
        # A stop after the meter cutoff can still change a later sibling's day fingerprint.
        exclusions_end=local_day_bounds(max(active_days), zone)[0],
        call_target_end=call_target_end,
        zone=zone,
        measurement_basis=measurement_basis,
        cap_history_cache=cap_history_cache,
        cap_rows_cache=cap_rows_cache,
        layouts_cache=layouts_cache,
        inc_revs_cache=inc_revs_cache,
    )
    if derived_due_since is not None:
        derived_due_since = max(derived_due_since, max(row.issued_at for row in call_issues))
    return (
        DueCall(
            call_key=key,
            lane=order.lane,
            priority_band=order.priority_band,
            focus_date=order.focus_date,
            directly_covered=is_direct,
            automatic_candidate=any(_is_automatic_candidate(row, zone) for row in call_issues),
            target_call_fingerprint=target_fp,
            reason=reason,
            target_days=target_days,
            issue_ids=tuple(row.pk for row in call_issues),
            day_fingerprints=day_fps,
            incident_revision_ids=tuple(sorted(row.revision_id for row in call_incidents)),
            capacity=current_cap,
            due_since=derived_due_since,
        ),
        None,
        None,
    )


def assess_single_call(plant: Plant, key: CallKey, now: datetime) -> DueCall | None:
    assessment = assess_plant_calls(plant, now, call_keys=(key,))
    if assessment.unassessable:
        raise UnassessableCallError("Cannot establish effective facts")
    return next(iter(assessment.due), None)


def assess_plant_calls(  # noqa: C901
    plant: Plant,
    now: datetime,
    *,
    today_date: date | None = None,
    target_dates: Iterable[date] | None = None,
    call_keys: Sequence[CallKey] | None = None,
    checkpoint: Callable[[], object] | None = None,
) -> PlantAssessment:
    if not plant_is_update_eligible(plant) or (config := plant.current_configuration) is None:
        return PlantAssessment((), (), {})
    measurement_basis = config.measurement_basis
    current_cap = latest_capacity(plant.pk, as_of=now)
    if current_cap is None:
        return PlantAssessment((), ())
    zone = plant.region.timezone
    today = now.astimezone(ZoneInfo(zone)).date() if today_date is None else today_date

    base_qs = eligible_live_issues(plant, today=today)
    pairs: list[tuple[datetime, datetime]] | None
    if call_keys is not None:
        pairs = [(key.reference_at, key.slot_at) for key in call_keys]
    elif target_dates is not None:
        wanted = set(target_dates)
        if not wanted:
            return PlantAssessment((), (), {})
        pairs = list(
            base_qs.filter(target_date__in=wanted).values_list("reference_at", "slot_at").distinct()
        )
    else:
        pairs = None
    if pairs is not None:
        if not pairs:
            return PlantAssessment((), (), {})
        pair_filter = Q()
        for ref_at, slot_at in pairs:
            pair_filter |= Q(reference_at=ref_at, slot_at=slot_at)
        base_qs = base_qs.filter(pair_filter)
    issues = list(
        base_qs.defer(*_ISSUE_DEFERRED_BLOBS)
        .select_related("configuration", "facts", "capacity")
        .prefetch_related("capacity__rows__arrays", "capacity__rows__stations")
        .order_by("reference_at", "slot_at", "target_date", "pk")
    )
    if call_keys is not None:
        issues = [row for row in issues if call_key_for_issue(row, zone) in call_keys]
    if not issues:
        return PlantAssessment((), (), {})

    grouped: dict[CallKey, list[MethodIssue]] = defaultdict(list)
    for row in issues:
        grouped[call_key_for_issue(row, zone)].append(row)
    try:
        current_cap_rows = capacity_rows(current_cap)
        if not current_cap_rows:
            raise UnassessableCallError("Capacity revision has no rows")
        current_layouts = effective_layouts_series(current_cap_rows)
    except _MALFORMED_EVIDENCE_ERRORS:
        return PlantAssessment((), (), unassessable=frozenset(grouped))

    issue_ids = [row.pk for row in issues]
    latest_version_by_issue = _latest_versions_by_issue(plant, issue_ids)

    refusals_by_issue: dict[int, set[tuple[str, str]]] = defaultdict(set)
    for issue_id, call_fp, day_fp in MethodIssueRefusal.objects.filter(
        plant=plant, issue_id__in=issue_ids
    ).values_list("issue_id", "call_fingerprint", "day_fingerprint"):
        refusals_by_issue[issue_id].add((call_fp, day_fp))

    earliest_history = min(
        min(row.facts.history_from, current_cap_rows[0].first_day) for row in issues
    )
    latest_target = max(
        max(row.target_date, slot_day(row.reference_at, zone) + timedelta(days=2)) for row in issues
    )
    global_start, _ = local_day_bounds(earliest_history, zone)
    _, global_end = local_day_bounds(max(latest_target, earliest_history), zone)
    all_revisions = plant_incident_revisions(plant.pk, now)
    current_incidents = select_incidents_from_revisions(
        all_revisions, global_start, global_end, now
    )
    current_answered = tuple(
        zeros.asked for zeros in false_zeros(plant.pk, global_start, global_end, now)
    )
    revisions_by_pk = {rev.pk: rev for revs in all_revisions.values() for rev in revs}
    cap_rows_cache: dict[int, tuple[Row, ...]] = {current_cap.pk: current_cap_rows}
    layouts_cache: dict[int, LayoutSeries] = {current_cap.pk: current_layouts}
    cap_history_cache: dict[int, list[PlantCapacity]] = {}
    inc_revs_cache: dict[int, list[tuple[int, datetime, tuple[object, ...] | None]]] = {
        inc_id: [
            (rev.revision, rev.created_at, _snapshot_forecast_fields(rev.snapshot)) for rev in revs
        ]
        for inc_id, revs in all_revisions.items()
    }
    revision_cache: dict[int, IncidentEvidence] = {
        row.revision_id: row for row in current_incidents
    }
    slot_day_cache: dict[tuple[datetime, datetime, datetime, tuple[int, ...]], datetime] = {}

    unassessable: set[CallKey] = set()
    due: list[DueCall] = []
    refused: list[RefusedCall] = []
    retained_refused: dict[CallKey, str] = {}
    for key, call_issues in grouped.items():
        if checkpoint is not None:
            checkpoint()
        try:
            due_item, refused_item, retained_fp = _evaluate_call(
                plant,
                key,
                call_issues,
                now=now,
                today=today,
                zone=zone,
                measurement_basis=measurement_basis,
                current_cap=current_cap,
                current_cap_rows=current_cap_rows,
                current_incidents=current_incidents,
                current_answered=current_answered,
                current_layouts=current_layouts,
                latest_version_by_issue=latest_version_by_issue,
                refusals_by_issue=refusals_by_issue,
                cap_rows_cache=cap_rows_cache,
                layouts_cache=layouts_cache,
                cap_history_cache=cap_history_cache,
                inc_revs_cache=inc_revs_cache,
                revision_cache=revision_cache,
                revisions_by_incident=all_revisions,
                revisions_by_pk=revisions_by_pk,
                slot_day_cache=slot_day_cache,
            )
        except ValueError, OverflowError:
            unassessable.add(key)
            continue
        if due_item is not None:
            due.append(due_item)
        elif refused_item is not None:
            refused.append(refused_item)
        elif retained_fp is not None:
            retained_refused[key] = retained_fp
    return PlantAssessment(tuple(due), tuple(refused), retained_refused, frozenset(unassessable))


def due_call_keys(
    plant: Plant,
    now: datetime,
    *,
    target_dates: Iterable[date] | None = None,
) -> set[tuple[datetime, datetime, str]] | dict[tuple[datetime, datetime, str], str]:
    if plant.forecast_updates_dirty_since is None:
        return set()
    assessment = assess_plant_calls(plant, now, target_dates=target_dates)
    refused = {*assessment.retained_refused, *(item.call_key for item in assessment.refused)}
    statuses: dict[CallKey, str] = dict.fromkeys(refused, ForecastUpdateStatus.REFUSED)
    statuses.update(dict.fromkeys(assessment.unassessable, "unassessable"))
    if assessment.due:
        targets = {item.call_key: item for item in assessment.due}
        statuses.update(dict.fromkeys(targets, ForecastUpdateStatus.PENDING))
        for row in ForecastUpdateState.objects.filter(
            plant=plant, slot_at__in={k.slot_at for k in targets}
        ):
            key = CallKey(row.reference_at, row.slot_at, row.call_scope)
            due = targets.get(key)
            if (
                due
                and row.target_call_fingerprint == due.target_call_fingerprint
                and row.target_issues == due.target_issues
            ):
                statuses[key] = row.status
    return {
        (key.reference_at, key.slot_at, key.call_scope): status for key, status in statuses.items()
    }
