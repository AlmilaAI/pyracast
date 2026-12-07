import logging

from django.db.models import Exists, F, OuterRef, Q, Subquery
from django.utils import timezone

from pyracast.background.deadlines import PUBLISH_BATCH
from pyracast.background.failures import BACK_OFF, isolate
from pyracast.metering.lookup import seed_eic_lookups
from pyracast.metering.lookup_models import EicLookup, LookupOutcome
from pyracast.metering.models import EpiasConnection, EpiasConnectionRevision
from pyracast.metering.operations import connect_matched_eic
from pyracast.plants.models import active_plant
from pyracast.regions.models import approved_at_current_revision

logger = logging.getLogger(__name__)


def reconcile_eic_lookup(lookup_id: int) -> bool:
    return connect_matched_eic(lookup_id)


def reconcile_production() -> list[int]:
    seed_eic_lookups()
    now = timezone.now()
    current = EicLookup.objects.filter(
        active_plant("plant__"),
        outcome=LookupOutcome.MATCHED,
        manual_only=False,
        retired_at__isnull=True,
        parameters_revision=F("plant__parameters_revision"),
    )
    owner = EpiasConnection.objects.filter(
        active_plant("plant__"),
        eic=OuterRef("eic"),
        enabled=True,
    ).exclude(plant_id=OuterRef("plant_id"))
    competing = current.filter(eic=OuterRef("eic")).exclude(plant_id=OuterRef("plant_id"))
    recent = (
        EpiasConnectionRevision.objects.filter(eic=OuterRef("eic"))
        .order_by(
            "-connected_at",
            "-pk",
        )
        .values("connection__plant__region__tenant_id")[:1]
    )
    opens = (
        (
            Q(plant__epiasconnection__isnull=True)
            | Q(
                plant__epiasconnection__enabled=False,
                plant__epiasconnection__reconnect_required=False,
            )
        )
        & ~Exists(competing)
        & (Q(last_workspace__isnull=True) | Q(last_workspace=F("plant__region__tenant_id")))
    )
    enriches = Q(
        plant__epiasconnection__enabled=True,
        plant__epiasconnection__eic=F("eic"),
        plant__epiasconnection__provider_plant_id=F("provider_plant_id"),
        plant__epiasconnection__settlement_plant_id__isnull=True,
        settlement_plant_id__isnull=False,
    )
    identifiers = list(
        current.annotate(last_workspace=Subquery(recent))
        .filter(
            opens | enriches,
            ~Exists(owner),
            approved_at_current_revision("plant__region__"),
            plant__current_configuration__region_revision=F("plant__region__approved_revision"),
            verification__isnull=True,
            available_at__lte=now,
        )
        .order_by("available_at", "pk")
        .values_list("pk", flat=True)[:PUBLISH_BATCH]
    )
    reconciled = isolate(
        identifiers,
        reconcile_eic_lookup,
        logger=logger,
        event="meter_identity_reconciliation_failed",
        name=str,
        back_off=lambda pk: EicLookup.objects.filter(pk=pk).update(available_at=now + BACK_OFF),
    )
    return [pk for pk, changed in zip(identifiers, reconciled, strict=True) if changed]
