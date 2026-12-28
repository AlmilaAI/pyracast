"""Collection, outage scope and settlement evidence follow contiguous revisions of one
connection with the same code and realtime ID and an unchanged or newly learned settlement ID."""

from collections.abc import Collection
from dataclasses import dataclass
from datetime import datetime

from django.db.models import Exists, F, OuterRef, Q, QuerySet, Subquery
from django.db.models.fields.json import KT

from pyracast.metering.models import (
    EpiasConnection,
    EpiasConnectionRevision,
    EpiasMeterEvidence,
    SettlementEvidenceOutcome,
)
from pyracast.plants.events import DisconnectCause
from pyracast.plants.models import PlantEvent, PlantEventAction

HOLD_CAUSES = (DisconnectCause.OPERATOR, DisconnectCause.BIN)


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


def settlement_connections() -> QuerySet[EpiasConnection]:
    latest = current_evidence()
    return (
        EpiasConnection.objects.filter(
            ~Exists(unresolved_contradictions().filter(connection_id=OuterRef("pk"))),
            enabled=True,
        )
        .alias(settlement_outcome=Subquery(latest.values("outcome")[:1]))
        .filter(
            settlement_outcome=SettlementEvidenceOutcome.ESTABLISHED,
            settlement_plant_id=Subquery(latest.values("settlement_plant_id")[:1]),
        )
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
    established: bool


def meter_identity_at(
    plant_id: int,
    *,
    effective_at: datetime,
    known_at: datetime,
    evidence_id_cutoff: int | None = None,
    through_hold: bool = False,
) -> MeterIdentity | None:
    return meter_identities_at(
        [plant_id],
        effective_at=effective_at,
        known_at=known_at,
        evidence_id_cutoff=evidence_id_cutoff,
        through_hold=through_hold,
    ).get(plant_id)


def meter_identities_at(
    plant_ids: Collection[int],
    *,
    effective_at: datetime,
    known_at: datetime,
    evidence_id_cutoff: int | None = None,
    through_hold: bool = False,
) -> dict[int, MeterIdentity]:
    events = PlantEvent.objects.filter(
        plant_id=OuterRef("plant_id"),
        action__in=(PlantEventAction.EPIAS_CONNECTED, PlantEventAction.EPIAS_DISCONNECTED),
    )
    activations = EpiasConnection.objects.filter(
        plant_id__in=plant_ids,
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
    last_event = events.filter(created_at__lte=effective_at).order_by("-created_at", "-pk")
    rows = (
        activations.annotate(
            last_event=Subquery(last_event.values("action")[:1]),
            last_cause=Subquery(last_event.values(cause=KT("details__cause"))[:1]),
            later_disconnect=Exists(
                events.filter(
                    action=PlantEventAction.EPIAS_DISCONNECTED, created_at__gt=effective_at
                )
            ),
            outcome=Subquery(facts.values("outcome")[:1]),
            settlement=Subquery(facts.values("settlement_plant_id")[:1]),
        )
        .order_by("plant_id", "-epiasconnectionrevision__connected_at", "-number", "-activation_id")
        .distinct("plant_id")
        .values(
            "pk",
            "plant_id",
            "revision",
            "eic",
            "provider_plant_id",
            "enabled",
            "reconnect_required",
            "number",
            "period",
            "code",
            "realtime",
            "last_event",
            "last_cause",
            "later_disconnect",
            "outcome",
            "settlement",
        )
    )
    identities = {}
    for latest in rows:
        disconnected = latest["last_event"] == PlantEventAction.EPIAS_DISCONNECTED
        if disconnected and not (through_hold and latest["last_cause"] in HOLD_CAUSES):
            continue
        if latest["number"] == latest["revision"]:
            if (latest["eic"], latest["provider_plant_id"]) != (latest["code"], latest["realtime"]):
                continue
            held = disconnected and latest["reconnect_required"]
            if not latest["enabled"] and not latest["later_disconnect"] and not held:
                continue
        identities[latest["plant_id"]] = MeterIdentity(
            latest["pk"],
            latest["number"],
            latest["period"],
            latest["code"],
            latest["realtime"],
            latest["settlement"],
            latest["outcome"] in (None, SettlementEvidenceOutcome.UNKNOWN),
            latest["outcome"] == SettlementEvidenceOutcome.ESTABLISHED,
        )
    return identities
