import hashlib
import json
from dataclasses import astuple, dataclass, replace
from datetime import date, datetime
from zoneinfo import ZoneInfo

from django.db.models import OuterRef, Subquery, Sum

from pyracast.incidents.models import IncidentRevision, OutageCandidate, OutageCandidateKind
from pyracast.plants.models import (
    MethodIssue,
    MethodIssueOrigin,
    MethodIssueRefusal,
    MethodIssueStatus,
    MethodIssueVersion,
    Plant,
    PlantCapacity,
)


@dataclass(frozen=True, slots=True)
class Observation:
    dirty: datetime | None
    configuration: int | None
    basis: str | None
    revision: int
    approved: int | None
    status: str
    deleted: datetime | None
    latitude: float
    longitude: float
    zone: str
    today: date
    capacity: int | None
    capacity_at: datetime | None
    incident: int | None
    incident_at: datetime | None
    issue: int | None
    issued_at: datetime | None
    reference_at: datetime | None
    slot_at: datetime | None
    version: int | None
    refusal: int | None
    # Grows with every answer about a stop and with every answer taken back.
    stop_answers: int | None

    @property
    def identity(self) -> str:
        # The updates a sweep finds write versions and refusals; they must not start it again.
        source = replace(self, version=None, refusal=None)
        return hashlib.sha256(json.dumps(astuple(source), default=str).encode()).hexdigest()

    def cutoff(self, now: datetime) -> datetime:
        return max(
            t
            for t in (now, self.dirty, self.capacity_at, self.incident_at, self.issued_at)
            if t is not None
        )


def observe(plant: Plant, now: datetime) -> Observation:
    capacity = PlantCapacity.objects.filter(plant=plant).order_by("-revision")
    incident = IncidentRevision.objects.filter(pk=OuterRef("forecast_incident_revision_id"))
    issue = MethodIssue.objects.filter(
        plant=plant,
        origin=MethodIssueOrigin.LIVE,
        status=MethodIssueStatus.ISSUED,
        mode="paid",
    ).order_by("-pk")
    version = MethodIssueVersion.objects.filter(plant=plant).order_by("-pk")
    refusal = MethodIssueRefusal.objects.filter(plant=plant).order_by("-pk")
    stops = OutageCandidate.objects.filter(
        plant=OuterRef("pk"), kind=OutageCandidateKind.FULL_STOP
    ).order_by()
    sources = (
        Plant.objects.filter(pk=plant.pk)
        .values_list(
            Subquery(capacity.values("pk")[:1]),
            Subquery(capacity.values("recorded_at")[:1]),
            "forecast_incident_revision_id",
            Subquery(incident.values("created_at")[:1]),
            Subquery(issue.values("pk")[:1]),
            Subquery(issue.values("issued_at")[:1]),
            Subquery(issue.values("reference_at")[:1]),
            Subquery(issue.values("slot_at")[:1]),
            Subquery(version.values("pk")[:1]),
            Subquery(refusal.values("pk")[:1]),
            Subquery(stops.values("plant").annotate(total=Sum("revision")).values("total")),
        )
        .get()
    )
    region = plant.region
    config = plant.current_configuration
    return Observation(
        plant.forecast_updates_dirty_since,
        plant.current_configuration_id,
        config.measurement_basis if config else None,
        region.revision,
        region.approved_revision,
        region.status,
        region.deleted_at,
        region.latitude,
        region.longitude,
        region.timezone,
        now.astimezone(ZoneInfo(region.timezone)).date(),
        *sources,
    )
