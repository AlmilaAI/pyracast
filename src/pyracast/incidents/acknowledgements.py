import operator
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import date, datetime
from functools import reduce

from django.db import models, transaction
from django.db.models import Exists, OuterRef, Q, QuerySet
from django.utils import timezone
from django.utils.translation import gettext_lazy as _

from pyracast.accounts.authorization import Member, authorize, authorize_change, own_membership
from pyracast.errors import DomainError, ErrorCode
from pyracast.incidents.evidence import IncidentEvidence, incident_evidence
from pyracast.incidents.models import IncidentAcknowledgement, IncidentRevision, PlantIncident
from pyracast.incidents.operations import StaleIncidentError, lock_incident_plant
from pyracast.plants.models import Plant
from pyracast.regions.models import active_region


class AcknowledgementStatus(models.TextChoices):
    PENDING = "pending", _("No one has marked this seen yet")
    ACKNOWLEDGED = "acknowledged", _("Seen")
    STALE = "stale", _("Changed since seen")


@dataclass(frozen=True, slots=True)
class ImpactInputs:
    """Revision-pinned inputs behind an outage's estimated MWh impact."""

    target_revision_id: int
    configuration_id: int | None
    capacity_id: int | None
    shown_through: date | None
    issue_versions: tuple[tuple[int, int | None], ...]
    overlapping_revision_ids: tuple[int, ...]
    answered_spans: tuple[tuple[int, datetime, datetime | None], ...] = ()


@dataclass(frozen=True, slots=True)
class ImpactEstimate:
    impact_mwh: float | None
    inputs: ImpactInputs
    as_of: datetime


type ImpactEstimator = Callable[[Plant, PlantIncident, datetime], ImpactEstimate]
type ImpactInputReader = Callable[[Plant, PlantIncident, datetime], ImpactInputs]


@dataclass(frozen=True, slots=True)
class OutageAcknowledgementSummary:
    incident: PlantIncident
    status: AcknowledgementStatus
    acknowledgement: IncidentAcknowledgement | None
    last_acknowledged_revision: int | None


@dataclass(frozen=True, slots=True)
class AcknowledgementHistoryEntry:
    acknowledgement: IncidentAcknowledgement
    evidence: IncidentEvidence


def is_revision_author(ack: IncidentAcknowledgement) -> bool:
    return ack.revision.actor_id is not None and ack.revision.actor_id == ack.acknowledged_by_id


def acknowledgement_status_for(
    incident: PlantIncident,
    latest_ack: IncidentAcknowledgement | None,
) -> tuple[AcknowledgementStatus, IncidentAcknowledgement | None, int | None]:
    if latest_ack is None:
        return AcknowledgementStatus.PENDING, None, None
    if latest_ack.revision.revision == incident.revision:
        return AcknowledgementStatus.ACKNOWLEDGED, latest_ack, latest_ack.revision.revision
    return AcknowledgementStatus.STALE, None, latest_ack.revision.revision


def _preview_estimate(
    member: Member,
    tenant_id: int,
    region_id: int,
    plant_id: int,
    incident_id: int,
    expected_revision: int,
    estimate_impact: ImpactEstimator | None,
) -> ImpactEstimate | None:
    own_membership(authorize(member, tenant_id))
    plant = lock_incident_plant(tenant_id, region_id, plant_id, lock=False)
    row = PlantIncident.objects.get(pk=incident_id, plant=plant)
    if estimate_impact is None or row.revision != expected_revision:
        return None
    if IncidentAcknowledgement.objects.filter(
        revision__incident=row, revision__revision=expected_revision
    ).exists():
        return None
    now = timezone.now()
    if row.cancelled_at is not None or (row.ends_at is not None and row.ends_at <= now):
        return None
    return estimate_impact(plant, row, now)


def acknowledge_incident(
    member: Member,
    tenant_id: int,
    region_id: int,
    plant_id: int,
    *,
    incident_id: int,
    expected_revision: int,
    estimate_impact: ImpactEstimator | None = None,
    read_impact_inputs: ImpactInputReader | None = None,
) -> IncidentAcknowledgement:
    """Record the desk's first receipt confirmation for `expected_revision` of an outage.

    Idempotent for the same revision; refuses stale revisions with `StaleIncidentError`
    and refuses new confirmations on cancelled or already-ended outages with `INCIDENT_CLOSED`.
    """
    estimate = _preview_estimate(
        member,
        tenant_id,
        region_id,
        plant_id,
        incident_id,
        expected_revision,
        estimate_impact if read_impact_inputs is not None else None,
    )
    for attempt in range(2):
        retry: tuple[Plant, PlantIncident] | None = None
        with transaction.atomic():
            actor = own_membership(authorize_change(member, tenant_id)).user
            plant = lock_incident_plant(tenant_id, region_id, plant_id)
            row = PlantIncident.objects.select_for_update().get(pk=incident_id, plant=plant)
            if row.revision != expected_revision:
                raise StaleIncidentError(row)
            revision = IncidentRevision.objects.get(incident=row, revision=row.revision)
            existing = (
                IncidentAcknowledgement.objects.select_related("acknowledged_by", "revision")
                .filter(revision=revision)
                .first()
            )
            if existing is not None:
                return existing
            now = timezone.now()
            if row.cancelled_at is not None or (row.ends_at is not None and row.ends_at <= now):
                raise DomainError(ErrorCode.INCIDENT_CLOSED)
            impact_mwh: float | None = None
            if estimate_impact is not None and read_impact_inputs is not None:
                current_inputs = read_impact_inputs(plant, row, now)
                if estimate is not None and estimate.inputs == current_inputs:
                    impact_mwh = estimate.impact_mwh
                elif attempt == 0:
                    retry = (plant, row)
            if retry is None:
                created = IncidentAcknowledgement.objects.create(
                    revision=revision,
                    acknowledged_at=now,
                    acknowledged_by=actor,
                    estimated_impact_mwh=impact_mwh,
                )
                created.revision = revision
                created.acknowledged_by = actor
                return created
        estimate = estimate_impact(retry[0], retry[1], timezone.now())  # type: ignore[misc]
    raise AssertionError("unreachable")  # pragma: no cover


def workspace_outage_acknowledgements(
    tenant_id: int,
    *,
    scope: str,
    now: datetime,
) -> QuerySet[PlantIncident]:
    """Active and upcoming outages across a workspace's active plants, without the stops that the
    system enters for the price: nobody has to confirm those."""
    rows = (
        PlantIncident.objects.filter(
            Q(ends_at__isnull=True) | Q(ends_at__gt=now),
            active_region("plant__region__"),
            plant__region__tenant_id=tenant_id,
            cancelled_at__isnull=True,
            automatic=False,
        )
        .select_related("plant", "plant__region")
        .order_by("starts_at", "id")
    )
    if scope == "pending":
        current_ack = IncidentAcknowledgement.objects.filter(
            revision__incident_id=OuterRef("pk"),
            revision__revision=OuterRef("revision"),
        )
        rows = rows.filter(~Exists(current_ack))
    return rows


def outage_acknowledgement_summaries(
    incidents: Sequence[PlantIncident],
) -> list[OutageAcknowledgementSummary]:
    if not incidents:
        return []
    incident_ids = [row.pk for row in incidents]
    by_revision: dict[int, list[int]] = {}
    for row in incidents:
        by_revision.setdefault(row.revision, []).append(row.pk)
    revision_bounds = reduce(
        operator.or_,
        (
            Q(revision__incident_id__in=ids, revision__revision__lte=revision)
            for revision, ids in by_revision.items()
        ),
    )
    acks = (
        IncidentAcknowledgement.objects.filter(
            revision_bounds,
            revision__incident_id__in=incident_ids,
        )
        .select_related("revision", "acknowledged_by")
        .defer("revision__snapshot")
        .order_by("revision__incident_id", "-revision__revision")
        .distinct("revision__incident_id")
    )
    latest_by_incident = {ack.revision.incident_id: ack for ack in acks}
    summaries: list[OutageAcknowledgementSummary] = []
    for row in incidents:
        status, current_ack, last_rev = acknowledgement_status_for(
            row, latest_by_incident.get(row.pk)
        )
        summaries.append(OutageAcknowledgementSummary(row, status, current_ack, last_rev))
    return summaries


def incident_acknowledgement_history(
    tenant_id: int,
    region_id: int,
    plant_id: int,
    incident_id: int,
) -> tuple[PlantIncident, QuerySet[IncidentAcknowledgement]]:
    plant = lock_incident_plant(tenant_id, region_id, plant_id, lock=False)
    incident = PlantIncident.objects.get(pk=incident_id, plant=plant)
    history = (
        IncidentAcknowledgement.objects.filter(
            revision__incident=incident, revision__revision__lte=incident.revision
        )
        .select_related("revision", "acknowledged_by")
        .order_by("-revision__revision")
    )
    return incident, history


def history_entries(
    acknowledgements: Sequence[IncidentAcknowledgement],
) -> list[AcknowledgementHistoryEntry]:
    return [
        AcknowledgementHistoryEntry(ack, incident_evidence(ack.revision))
        for ack in acknowledgements
    ]
