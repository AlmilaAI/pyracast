import logging

from django.db.models import Exists, OuterRef, Q
from django.utils import timezone

from pyracast.background.deadlines import PUBLISH_BATCH
from pyracast.background.failures import BACK_OFF, isolate
from pyracast.metering.directory_reconcile import activation_candidates
from pyracast.metering.meter_periods import unresolved_contradictions
from pyracast.metering.plant_code_models import PlantCodeProposal
from pyracast.metering.plant_codes import connect_accepted_proposal

logger = logging.getLogger(__name__)


def reconcile_eic_lookup(lookup_id: int) -> bool:
    return connect_accepted_proposal(lookup_id)


def reconcile_production() -> list[int]:
    now = timezone.now()
    held = unresolved_contradictions().filter(
        Q(connection__enabled=True) | Q(connection__reconnect_required=True),
        connection__plant_id=OuterRef("plant_id"),
        connection__eic=OuterRef("eic"),
    )
    identifiers = list(
        activation_candidates(now)
        .filter(~Exists(held))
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
