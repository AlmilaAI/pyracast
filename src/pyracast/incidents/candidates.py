from collections.abc import Callable, Sequence
from contextlib import AbstractContextManager, nullcontext
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from django.db import transaction
from django.db.models import QuerySet
from django.db.models.functions import Coalesce
from django.utils import timezone

from pyracast.accounts.authorization import WorkspaceAccess, authorize_change
from pyracast.accounts.models import WorkspaceRole
from pyracast.errors import ConflictError, DomainError, ErrorCode
from pyracast.incidents.models import (
    OutageCandidate,
    OutageCandidateEvidence,
    OutageCandidateKind,
    OutageReviewStatus,
    PlantIncident,
)
from pyracast.incidents.operations import create_incident, lock_incident_plant
from pyracast.incidents.stop_decisions import question_cutoff, stop_refused, visible_candidates
from pyracast.plants.forecast_update_wakes import request_forward_forecast_update
from pyracast.plants.models import Plant
from pyracast.plants.stop_checks import request_stop_judgement

type Interval = tuple[datetime, datetime]


class StaleCandidateError(ConflictError):
    def __init__(self, current: OutageCandidate) -> None:
        super().__init__(ErrorCode.OUTAGE_CANDIDATE_CHANGED)
        self.current = current


def _current_support(row: OutageCandidate) -> tuple[Interval, ...]:
    support = OutageCandidateEvidence.objects.filter(candidate=row).latest("revision").support
    return tuple(
        (datetime.fromisoformat(start), datetime.fromisoformat(end)) for start, end in support
    )


def available_candidates(plant: Plant) -> QuerySet[OutageCandidate]:
    return visible_candidates(timezone.now()).filter(plant=plant)


@dataclass(frozen=True)
class ConfirmCandidate:
    values: dict[str, Any]
    check_impact: Callable[[Plant, Sequence[PlantIncident]], None] | None = None
    saved_within: AbstractContextManager[Any] = field(default_factory=nullcontext)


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
    if row.revision != expected_revision or row.review_status != OutageReviewStatus.PENDING:
        raise StaleCandidateError(row)
    if isinstance(decision, ConfirmCandidate):
        # A new inverter power hides the questions about stops, this one too, until judged again.
        with decision.saved_within:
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
    now = timezone.now()
    if row.observed_through <= question_cutoff(now):
        row.retired_at = now
    row.review_status = OutageReviewStatus.PENDING
    row.decision_reason = ""
    row.reviewed_at = row.reviewed_by = None
    row.revision += 1
    row.save(
        update_fields=(
            "retired_at",
            "decision_reason",
            "review_status",
            "reviewed_at",
            "reviewed_by",
            "revision",
        )
    )
    request_stop_judgement(plant.pk, row.starts_at, now)
    _learn_again(plant.pk, now)
    return row


def _learn_again(plant_id: int, now: datetime) -> None:
    """The forecasts that read the hours of an answered question are computed again."""
    Plant.objects.filter(pk=plant_id).update(
        forecast_updates_dirty_since=Coalesce("forecast_updates_dirty_since", now)
    )
    request_forward_forecast_update(plant_id)
