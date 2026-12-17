"""A meter period is the unbroken run of revisions of one connection that measure the same meter:
the same plant code and realtime id, a settlement id that is unchanged or learnt, and no other
connection holding the code in between. Collection, outage scope and settlement evidence carry
across the revisions of one period; every activation keeps its own fence."""

from dataclasses import dataclass
from datetime import datetime

from django.db.models import Exists, F, OuterRef, Q, QuerySet, Subquery

from pyracast.metering.models import (
    EpiasConnection,
    EpiasConnectionRevision,
    EpiasMeterEvidence,
    SettlementEvidenceOutcome,
)
from pyracast.plants.models import PlantEvent, PlantEventAction


def held_since(previous: EpiasConnectionRevision) -> bool:
    """Whether another connection recorded the code after this revision; read under the code
    lock, which every revision writer holds."""
    return (
        EpiasConnectionRevision.objects.filter(eic=previous.eic, pk__gt=previous.pk)
        .exclude(connection_id=previous.connection_id)
        .exists()
    )


def meter_period_start(connection: EpiasConnection) -> int:
    start = (
        EpiasConnectionRevision.objects.filter(connection=connection, revision=connection.revision)
        .values_list("meter_period_start", flat=True)
        .first()
    )
    return connection.revision if start is None else start


def meter_period_jobs(connection: EpiasConnection, *, prefix: str = "") -> Q:
    """Collection jobs of the connection's current meter period, every activation of it."""
    return Q(
        **{
            f"{prefix}connection": connection,
            f"{prefix}connection_revision__gte": meter_period_start(connection),
            f"{prefix}connection_revision__lte": connection.revision,
        }
    )


def current_meter_period_start() -> Subquery:
    """The meter period start of the outer revision's connection at its current revision."""
    return Subquery(
        EpiasConnectionRevision.objects.filter(
            connection_id=OuterRef("connection_id"), revision=OuterRef("connection__revision")
        ).values("meter_period_start")[:1]
    )


def meter_period_first_revision() -> Subquery:
    """The first revision of the outer revision's meter period: the period's identity."""
    return Subquery(
        EpiasConnectionRevision.objects.filter(
            connection_id=OuterRef("connection_id"), revision=OuterRef("meter_period_start")
        ).values("pk")[:1]
    )


def unresolved_contradictions() -> QuerySet[EpiasMeterEvidence]:
    return EpiasMeterEvidence.objects.filter(
        ~Exists(EpiasMeterEvidence.objects.filter(resolves_id=OuterRef("pk"))),
        outcome=SettlementEvidenceOutcome.CONTRADICTED,
    )


def current_evidence() -> QuerySet[EpiasMeterEvidence]:
    return EpiasMeterEvidence.objects.filter(
        connection_id=OuterRef("pk"),
        connection_revision__revision=OuterRef("revision"),
        connection_revision__eic=OuterRef("eic"),
        connection_revision__provider_plant_id=OuterRef("provider_plant_id"),
    ).order_by("-effective_at", "-known_at", "-pk")


def settlement_connections(*, recheck: bool = False) -> QuerySet[EpiasConnection]:
    latest = current_evidence()
    connections = EpiasConnection.objects.filter(
        ~Exists(unresolved_contradictions().filter(connection_id=OuterRef("pk"))),
        enabled=True,
    ).alias(settlement_outcome=Subquery(latest.values("outcome")[:1]))
    if recheck:
        return connections.filter(
            settlement_outcome__in=(
                SettlementEvidenceOutcome.UNKNOWN,
                SettlementEvidenceOutcome.ABSENT,
                SettlementEvidenceOutcome.AMBIGUOUS,
            )
        )
    return connections.filter(
        settlement_outcome=SettlementEvidenceOutcome.ESTABLISHED,
        settlement_plant_id=Subquery(latest.values("settlement_plant_id")[:1]),
    )


def settlement_collection_eligible(connection: EpiasConnection) -> bool:
    return (
        connection.enabled
        and connection.settlement_plant_id is not None
        and settlement_connections()
        .filter(
            pk=connection.pk,
            revision=connection.revision,
            eic=connection.eic,
            provider_plant_id=connection.provider_plant_id,
            settlement_plant_id=connection.settlement_plant_id,
        )
        .exists()
    )


@dataclass(frozen=True)
class MeterIdentity:
    connection_id: int
    revision: int
    period_start: int
    eic: str
    realtime_id: int
    settlement_id: int | None
    legacy_unknown: bool


def meter_identity_at(
    plant_id: int,
    *,
    effective_at: datetime,
    known_at: datetime,
    evidence_id_cutoff: int | None = None,
) -> MeterIdentity | None:
    events = PlantEvent.objects.filter(
        plant_id=plant_id,
        action__in=(PlantEventAction.EPIAS_CONNECTED, PlantEventAction.EPIAS_DISCONNECTED),
    )
    activations = EpiasConnection.objects.filter(
        plant_id=plant_id,
        epiasconnectionrevision__connected_at__lte=effective_at,
    ).annotate(
        activation_id=F("epiasconnectionrevision__id"),
        number=F("epiasconnectionrevision__revision"),
        period=F("epiasconnectionrevision__meter_period_start"),
        code=F("epiasconnectionrevision__eic"),
        realtime=F("epiasconnectionrevision__provider_plant_id"),
    )
    facts = EpiasMeterEvidence.objects.filter(
        connection_revision_id=OuterRef("activation_id"),
        effective_at__lte=effective_at,
        known_at__lte=known_at,
    ).order_by("-effective_at", "-known_at", "-pk")
    if evidence_id_cutoff is not None:
        facts = facts.filter(pk__lte=evidence_id_cutoff)
        activations = activations.filter(Exists(facts.filter(entry_kind="opening")))
    latest = (
        activations.annotate(
            last_event=Subquery(
                events.filter(created_at__lte=effective_at)
                .order_by("-created_at", "-pk")
                .values("action")[:1]
            ),
            later_disconnect=Exists(
                events.filter(
                    action=PlantEventAction.EPIAS_DISCONNECTED, created_at__gt=effective_at
                )
            ),
            outcome=Subquery(facts.values("outcome")[:1]),
            settlement=Subquery(facts.values("settlement_plant_id")[:1]),
        )
        .order_by("-epiasconnectionrevision__connected_at", "-number", "-activation_id")
        .values(
            "pk",
            "revision",
            "eic",
            "provider_plant_id",
            "enabled",
            "number",
            "period",
            "code",
            "realtime",
            "last_event",
            "later_disconnect",
            "outcome",
            "settlement",
        )
        .first()
    )
    if latest is None or latest["last_event"] == PlantEventAction.EPIAS_DISCONNECTED:
        return None
    if latest["number"] == latest["revision"]:
        if (latest["eic"], latest["provider_plant_id"]) != (latest["code"], latest["realtime"]):
            return None
        if not latest["enabled"] and not latest["later_disconnect"]:
            return None
    return MeterIdentity(
        latest["pk"],
        latest["number"],
        latest["period"],
        latest["code"],
        latest["realtime"],
        latest["settlement"],
        latest["outcome"] in (None, SettlementEvidenceOutcome.UNKNOWN),
    )
