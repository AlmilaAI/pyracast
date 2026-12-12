import logging

from django.db.models import F
from django.utils import timezone

from pyracast.background.deadlines import PUBLISH_BATCH
from pyracast.background.failures import BACK_OFF, isolate
from pyracast.metering.plant_code_models import PlantCodeProposal
from pyracast.metering.plant_codes import connect_accepted_proposal
from pyracast.plants.models import active_plant
from pyracast.regions.models import approved_at_current_revision

logger = logging.getLogger(__name__)


def reconcile_eic_lookup(lookup_id: int) -> bool:
    return connect_accepted_proposal(lookup_id)


def reconcile_production() -> list[int]:
    now = timezone.now()
    identifiers = list(
        PlantCodeProposal.objects.open()
        .filter(
            active_plant("plant__"),
            approved_at_current_revision("plant__region__"),
            accepted_at__isnull=False,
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
