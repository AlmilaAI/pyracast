from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from itertools import chain
from typing import TYPE_CHECKING, Any, Literal, cast

from django.db import transaction
from django.db.models import CharField, F, Q, QuerySet, Value
from django.db.models.functions import Cast, Coalesce
from django.utils import timezone

from pyracast.accounts.authorization import WorkspaceAccess, authorize_change
from pyracast.accounts.models import WorkspaceRole
from pyracast.errors import ConflictError, DomainError, ErrorCode
from pyracast.incidents.detection_state import DetectionDataStatus, detection_status
from pyracast.incidents.models import (
    PARTIAL_EFFECTS,
    UNPROVEN_VERDICTS,
    OutageCandidate,
    OutageCandidateEvidence,
    OutageCandidateKind,
    OutagePriority,
    OutageReviewStatus,
    PlantIncident,
    StopDecision,
)
from pyracast.incidents.operations import create_incident, lock_incident_plant
from pyracast.incidents.stop_decisions import stop_refused
from pyracast.json_transforms import KeyTextTransform
from pyracast.plants.models import Plant
from pyracast.plants.stop_checks import on_seen_evidence, request_stop_judgement

if TYPE_CHECKING:
    from pyracast.plants.outage_signals import OutageSignal

type Interval = tuple[datetime, datetime]

RED_DEFICIT = 0.50
_UNPINNED_PROVIDER_METER = object()


class StaleCandidateError(ConflictError):
    def __init__(self, current: OutageCandidate) -> None:
        super().__init__(ErrorCode.OUTAGE_CANDIDATE_CHANGED)
        self.current = current


def _merge(intervals: Iterable[Interval]) -> tuple[Interval, ...]:
    merged: list[Interval] = []
    for first, last in sorted(intervals):
        if merged and merged[-1][1] >= first:
            merged[-1] = merged[-1][0], max(merged[-1][1], last)
        else:
            merged.append((first, last))
    return tuple(merged)


def _intervals(payload: Iterable[Sequence[str]]) -> tuple[Interval, ...]:
    bounds: list[Interval] = []
    for start, end in payload:
        first, last = datetime.fromisoformat(start), datetime.fromisoformat(end)
        if first.utcoffset() is None or last.utcoffset() is None:
            raise ValueError("Outage support must carry a UTC offset")
        bounds.append((first.astimezone(UTC), last.astimezone(UTC)))
    return tuple(bounds)


def _encode(support: Iterable[Interval]) -> list[list[str]]:
    return [[start.isoformat(), end.isoformat()] for start, end in support]


def _packet(signal: OutageSignal) -> tuple[Interval, ...]:
    support = _intervals(cast(list[list[str]], signal.evidence.get("comparison_intervals", [])))
    if any(
        not signal.starts_at <= start < end <= signal.observed_through for start, end in support
    ):
        raise ValueError("Outage support must be within the observed signal interval")
    return _merge(support)


def _current_support(row: OutageCandidate) -> tuple[Interval, ...]:
    support = OutageCandidateEvidence.objects.filter(candidate=row).latest("revision").support
    return _intervals(support)


def _scope(evidence: dict[str, object]) -> tuple[object, ...]:
    identity = evidence.get("meter_identity_revision_id")
    meter_sources = evidence.get("meter_sources")
    if (
        identity is None
        and isinstance(meter_sources, list)
        and any(
            source in ("realtime_generation", "settlement_injection") for source in meter_sources
        )
    ):
        identity = _UNPINNED_PROVIDER_METER
    return evidence.get("configuration_id"), evidence.get("measurement_basis"), identity


def _reference_scope(evidence: dict[str, object]) -> tuple[object, object]:
    return evidence.get("reference_source"), evidence.get("reference_model")


def _overlaps(first: Iterable[Interval], second: tuple[Interval, ...]) -> bool:
    return any(start < upper and end > lower for start, end in first for lower, upper in second)


def _under_partial_record(row: OutageCandidate, packet: tuple[Interval, ...]) -> bool:
    """A signal where the card's partial record is in force was judged against the capacity
    that record leaves, so it is a further loss, not the card's event."""
    incident = row.incident
    return (
        incident is not None
        and incident.cancelled_at is None
        and incident.effect in PARTIAL_EFFECTS
        and any(
            end > incident.starts_at and (incident.ends_at is None or start < incident.ends_at)
            for start, end in packet
        )
    )


def _same_event(
    plant_id: int, signal: OutageSignal, packet: tuple[Interval, ...]
) -> OutageCandidate | None:
    rows = (
        OutageCandidate.objects.filter(plant_id=plant_id, kind=signal.kind, retired_at__isnull=True)
        .select_related("incident")
        .order_by("pk")
    )
    scope = _scope(signal.evidence)
    reference = _reference_scope(signal.evidence)
    same_start = Q(tracked_from=signal.starts_at) | Q(starts_at=signal.starts_at)
    overlaps = rows.filter(
        tracked_through__gt=signal.starts_at, tracked_from__lt=signal.observed_through
    ).exclude(same_start)
    matches = [
        row
        for row in chain(
            rows.filter(same_start),
            (row for row in overlaps if _overlaps(_intervals(row.tracked_support), packet)),
        )
        if _scope(row.evidence) == scope and not _under_partial_record(row, packet)
    ]
    same_series = [row for row in matches if _reference_scope(row.evidence) == reference]
    # A pending card of the event keeps its figures current even where a reviewed one matches.
    return next(
        chain(
            (row for row in same_series if row.review_status == OutageReviewStatus.PENDING),
            same_series,
            (row for row in matches if row.review_status != OutageReviewStatus.PENDING),
        ),
        None,
    )


def _handled_as_full_stop(plant_id: int, packet: tuple[Interval, ...]) -> bool:
    """Whether the rule for full stops already asked about these hours or knows what they are."""
    decided = tuple(
        StopDecision.objects.filter(
            plant_id=plant_id,
            withdrawn_at__isnull=True,
            starts_at__lt=packet[-1][1],
            ends_at__gt=packet[0][0],
        )
        .exclude(verdict__in=UNPROVEN_VERDICTS)
        .values_list("starts_at", "ends_at")
    )
    return all(_overlaps((interval,), decided) for interval in packet)


def _record_signal(
    plant_id: int,
    signal: OutageSignal,
    evaluated_at: datetime,
    evidence_start: datetime,
    evidence_end: datetime,
) -> None:
    packet = _packet(signal)
    row = _same_event(plant_id, signal, packet)
    if row is None and _handled_as_full_stop(plant_id, packet):
        return
    tracked_from = signal.starts_at if row is None else min(row.tracked_from, signal.starts_at)
    tracked_through = (
        signal.observed_through
        if row is None
        else max(row.tracked_through, signal.observed_through)
    )
    if row is not None and row.review_status != OutageReviewStatus.PENDING:
        if _reference_scope(row.evidence) != _reference_scope(signal.evidence):
            return
        tracked = _encode(_merge((*_intervals(row.tracked_support), *packet)))
        if tracked != row.tracked_support:
            row.tracked_from = tracked_from
            row.tracked_through = tracked_through
            row.tracked_support = tracked
            row.save(update_fields=("tracked_from", "tracked_through", "tracked_support"))
        return

    values: dict[str, object] = {
        "status": signal.status,
        "priority": OutagePriority.RED if signal.severity >= RED_DEFICIT else OutagePriority.YELLOW,
        "starts_at": tracked_from,
        "ends_at": signal.ends_at,
        "observed_through": signal.observed_through,
        "actual_mwh": signal.actual_mwh,
        "expected_mwh": signal.expected_mwh,
        "severity": signal.severity,
        "evidence": signal.evidence,
        "algorithm_version": signal.algorithm_version,
    }
    if row is None:
        row = OutageCandidate.objects.create(
            plant_id=plant_id,
            kind=signal.kind,
            evidence_start=evidence_start,
            evidence_end=evidence_end,
            evaluated_at=evaluated_at,
            tracked_from=tracked_from,
            tracked_through=tracked_through,
            tracked_support=_encode(packet),
            **values,
        )
        support = packet
    else:
        previous = _current_support(row)
        newer = (
            evaluated_at >= row.evaluated_at
            and evidence_end >= row.evidence_end
            and signal.observed_through >= row.observed_through
        )
        if newer:
            support = _merge((*previous, *packet))
        else:
            # An older replay can supply the previously unobserved prefix of the same event.
            prefix = (
                (start, min(end, row.tracked_from))
                for start, end in packet
                if start < row.tracked_from
            )
            support = _merge((*previous, *prefix))
        preserves_recovery = (
            row.ends_at is None
            or signal.status == "recovered"
            or signal.observed_through > row.ends_at
        )
        if (
            newer
            and preserves_recovery
            and (
                support != previous
                or any(getattr(row, key) != value for key, value in values.items())
            )
        ):
            values.update(
                evidence_start=evidence_start, evidence_end=evidence_end, evaluated_at=evaluated_at
            )
        else:
            values = {}
        if support and support[0][0] < row.starts_at:
            values["starts_at"] = support[0][0]
        values.update(
            tracked_from=tracked_from,
            tracked_through=tracked_through,
            tracked_support=_encode(support),
        )
        changed = {key: value for key, value in values.items() if getattr(row, key) != value}
        if not changed and support == previous:
            return
        for key, value in changed.items():
            setattr(row, key, value)
        row.revision += 1
        row.save(update_fields=(*changed, "revision"))
    OutageCandidateEvidence.objects.create(
        candidate=row, revision=row.revision, support=_encode(support)
    )


@transaction.atomic
def sync_signals(
    plant_id: int,
    *,
    signals: Iterable[OutageSignal],
    evaluated_at: datetime,
    evidence_start: datetime,
    evidence_end: datetime,
) -> None:
    Plant.objects.active().select_for_update(of=("self",)).get(pk=plant_id)
    for signal in sorted(
        signals, key=lambda candidate: (candidate.starts_at, candidate.observed_through)
    ):
        _record_signal(plant_id, signal, evaluated_at, evidence_start, evidence_end)


def with_evidence_meter(
    versions: QuerySet[OutageCandidateEvidence], meter_identity: int | F | None
) -> QuerySet[OutageCandidateEvidence]:
    expected = (
        Coalesce(Cast(meter_identity, CharField()), Value(""))
        if isinstance(meter_identity, F)
        else ""
        if meter_identity is None
        else str(meter_identity)
    )
    return (
        versions.alias(
            evidence_meter=Coalesce(
                KeyTextTransform("meter_identity_revision_id", "candidate__evidence"),
                Value(""),
                output_field=CharField(),
            )
        )
        .filter(evidence_meter=expected)
        .exclude(
            Q(evidence_meter="")
            & Q(candidate__evidence__meter_sources__isnull=False)
            & (
                Q(candidate__evidence__meter_sources__contains=["settlement_injection"])
                | Q(candidate__evidence__meter_sources__contains=["realtime_generation"])
            )
        )
    )


def scan_scope_candidates(
    plant_id: int, *, configuration_id: int | F, meter_identity_id: int | F | None
) -> QuerySet[OutageCandidate]:
    """The unretired candidates a scan of this configuration and meter found; the scope may
    be read from the plant's scan row by an expression over the candidate's evidence."""
    in_scope = with_evidence_meter(
        OutageCandidateEvidence.objects.alias(
            evidence_configuration=KeyTextTransform("configuration_id", "candidate__evidence")
        ).filter(
            candidate__plant_id=plant_id,
            evidence_configuration=Cast(
                configuration_id if isinstance(configuration_id, F) else Value(configuration_id),
                CharField(),
            ),
        ),
        meter_identity_id,
    ).values("candidate_id")
    return OutageCandidate.objects.filter(pk__in=in_scope, retired_at__isnull=True)


_OWED = "candidate__plant__outagedetectionscan__restart_owed_"


def owed_restart_candidates(plant_id: int) -> QuerySet[OutageCandidate]:
    """The pending cards the restart the plant's scan owes will replace, read in the same
    statement as the debt: hidden from the write's commit until the restart retires them."""
    return scan_scope_candidates(
        plant_id,
        configuration_id=F(f"{_OWED}configuration_id"),
        meter_identity_id=F(f"{_OWED}meter_id"),
    ).filter(review_status=OutageReviewStatus.PENDING)


def available_candidates(plant: Plant) -> QuerySet[OutageCandidate]:
    return (
        OutageCandidate.objects.filter(plant=plant, retired_at__isnull=True)
        .filter(~Q(kind=OutageCandidateKind.FULL_STOP) | on_seen_evidence("observed_through"))
        .exclude(pk__in=owed_restart_candidates(plant.pk).values("pk"))
    )


def pending_intervals_as_of(
    plant_id: int,
    *,
    known_by: datetime,
    first: datetime,
    last: datetime,
    configuration_id: int | None = None,
    meter_identity_revision_id: int | Literal["any"] | None = "any",
    reference_source: str | None = None,
) -> tuple[Interval, ...]:
    if first >= last:
        return ()
    versions = (
        OutageCandidateEvidence.objects.filter(
            candidate__plant_id=plant_id,
            candidate__tracked_from__lt=last,
            candidate__tracked_through__gt=first,
            recorded_at__lte=known_by,
        )
        .filter(Q(candidate__reviewed_at__isnull=True) | Q(candidate__reviewed_at__gt=known_by))
        .filter(Q(candidate__retired_at__isnull=True) | Q(candidate__retired_at__gt=known_by))
        .order_by("candidate_id", "-revision")
        .distinct("candidate_id")
    )
    if configuration_id is not None:
        versions = versions.filter(candidate__evidence__configuration_id=configuration_id)
    if meter_identity_revision_id != "any":
        versions = with_evidence_meter(versions, meter_identity_revision_id)
    if reference_source is not None:
        versions = versions.filter(candidate__evidence__reference_source=reference_source)
    supports = versions.values_list("support", flat=True)
    return _merge(
        (max(start, first), min(end, last))
        for support in supports
        for start, end in _intervals(support)
        if start < last and end > first
    )


@dataclass(frozen=True)
class ConfirmCandidate:
    values: dict[str, Any]
    check_impact: Callable[[Plant, Sequence[PlantIncident]], None] | None = None


@dataclass(frozen=True)
class LinkCandidate:
    incident_id: int


@dataclass(frozen=True)
class RejectCandidate:
    reason: str


def _require_related(
    candidate: OutageCandidate, starts_at: datetime, ends_at: datetime | None, field: str
) -> None:
    if not any(
        end > starts_at and (ends_at is None or start < ends_at)
        for start, end in _current_support(candidate)
    ):
        raise DomainError(ErrorCode.OUTAGE_CANDIDATE_UNRELATED, field=field)


@transaction.atomic
def review_candidate(
    access: WorkspaceAccess,
    tenant_id: int,
    region_id: int,
    plant_id: int,
    *,
    candidate_id: int,
    expected_revision: int,
    decision: ConfirmCandidate | LinkCandidate | RejectCandidate,
) -> OutageCandidate:
    actor = authorize_change(access, tenant_id, role=WorkspaceRole.ADMIN).user
    plant = lock_incident_plant(tenant_id, region_id, plant_id)
    row = available_candidates(plant).select_for_update().get(pk=candidate_id)
    if (
        row.revision != expected_revision
        or row.review_status != OutageReviewStatus.PENDING
        or (
            row.kind != OutageCandidateKind.FULL_STOP
            and detection_status(plant)["data_status"] == DetectionDataStatus.PENDING
        )
    ):
        raise StaleCandidateError(row)
    if isinstance(decision, ConfirmCandidate):
        incident = create_incident(access, tenant_id, region_id, plant_id, **decision.values)
        _require_related(row, incident.starts_at, incident.ends_at, "starts_at")
        if decision.check_impact is not None:
            decision.check_impact(plant, [incident])
        row.incident = incident
        row.review_status = OutageReviewStatus.CONFIRMED
    elif isinstance(decision, LinkCandidate):
        incident = PlantIncident.objects.get(
            pk=decision.incident_id, plant=plant, cancelled_at__isnull=True
        )
        _require_related(row, incident.starts_at, incident.ends_at, "incident_id")
        row.incident = incident
        row.review_status = OutageReviewStatus.LINKED
    else:
        row.decision_reason = decision.reason
        row.review_status = OutageReviewStatus.REJECTED
    row.reviewed_at = timezone.now()
    row.reviewed_by = actor
    row.revision += 1
    row.save(
        update_fields=(
            "incident",
            "decision_reason",
            "review_status",
            "reviewed_at",
            "reviewed_by",
            "revision",
        )
    )
    if row.kind == OutageCandidateKind.FULL_STOP and isinstance(decision, RejectCandidate):
        stop_refused(row)
        request_stop_judgement(plant.pk, row.starts_at, row.reviewed_at)
        _learn_again(plant.pk, row.reviewed_at)
    return row


@transaction.atomic
def take_back_refusal(
    access: WorkspaceAccess,
    tenant_id: int,
    region_id: int,
    plant_id: int,
    *,
    candidate_id: int,
    expected_revision: int,
) -> OutageCandidate:
    """Ask about a full stop again after a person said that the plant was running."""
    authorize_change(access, tenant_id, role=WorkspaceRole.ADMIN)
    plant = lock_incident_plant(tenant_id, region_id, plant_id)
    row = (
        available_candidates(plant)
        .select_for_update()
        .get(pk=candidate_id, kind=OutageCandidateKind.FULL_STOP)
    )
    if row.revision != expected_revision or row.review_status != OutageReviewStatus.REJECTED:
        raise StaleCandidateError(row)
    row.review_status = OutageReviewStatus.PENDING
    row.decision_reason = ""
    row.reviewed_at = row.reviewed_by = None
    row.revision += 1
    row.save(
        update_fields=(
            "decision_reason",
            "review_status",
            "reviewed_at",
            "reviewed_by",
            "revision",
        )
    )
    now = timezone.now()
    request_stop_judgement(plant.pk, row.starts_at, now)
    _learn_again(plant.pk, now)
    return row


def _learn_again(plant_id: int, now: datetime) -> None:
    """The forecasts that read the hours of an answered question are computed again."""
    Plant.objects.filter(pk=plant_id).update(
        forecast_updates_dirty_since=Coalesce("forecast_updates_dirty_since", now)
    )
