import logging

from django.db.models import Exists, F, OuterRef, Q
from django.utils import timezone

from pyracast.background.deadlines import PUBLISH_BATCH
from pyracast.background.failures import BACK_OFF, isolate
from pyracast.metering.meter_periods import unresolved_contradictions
from pyracast.metering.models import EpiasConnection
from pyracast.metering.plant_code_models import LookupOutcome, PlantCodeProposal
from pyracast.metering.plant_codes import connect_accepted_proposal
from pyracast.plants.models import active_plant
from pyracast.regions.models import approved_at_current_revision

logger = logging.getLogger(__name__)


def reconcile_eic_lookup(lookup_id: int) -> bool:
    return connect_accepted_proposal(lookup_id)


def reconcile_production() -> list[int]:
    now = timezone.now()
    other_holder = EpiasConnection.objects.filter(
        Q(enabled=True) | Q(reconnect_required=True), eic=OuterRef("eic")
    ).exclude(plant_id=OuterRef("plant_id"))
    held = unresolved_contradictions().filter(
        Q(connection__enabled=True) | Q(connection__reconnect_required=True),
        connection__plant_id=OuterRef("plant_id"),
        connection__eic=OuterRef("eic"),
    )
    identifiers = list(
        PlantCodeProposal.objects.open()
        .filter(
            ~Exists(other_holder),
            ~Exists(held),
            active_plant("plant__"),
            approved_at_current_revision("plant__region__"),
            accepted_at__isnull=False,
            outcome=LookupOutcome.MATCHED,
            manual_only=False,
            operator_verified=False,
            manual_error="",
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
        back_off=lambda pk: PlantCodeProposal.objects.filter(pk=pk).update(
            available_at=now + BACK_OFF
        ),
    )
    return [pk for pk, changed in zip(identifiers, reconciled, strict=True) if changed]
