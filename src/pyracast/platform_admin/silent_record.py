from dataclasses import dataclass
from datetime import date

from django.db.models import Q
from django.urls import reverse

from pyracast.metering.market_priority import connected_plants
from pyracast.metering.models import EpiasConnection, PlantCodeProposal
from pyracast.method_forecasts.retrospective import first_live_issue_day
from pyracast.plants.models import Plant
from pyracast.regions.customer_order import silent_by, workspace_ids
from pyracast.regions.models import RegionStatus


@dataclass(frozen=True, slots=True)
class SilentRecord:
    workspace: str
    url: str
    first_day: date | None


def silent_record_of(plant: Plant) -> SilentRecord | None:
    """A plant of the same code that already runs in a workspace nobody outside Pyracast sees."""
    proposed = PlantCodeProposal.objects.open().filter(plant=plant)
    held = EpiasConnection.objects.filter(plant=plant)
    running = (
        connected_plants()
        .filter(
            Q(eic__in=proposed.values("eic")) | Q(eic__in=held.values("eic")),
            silent_by("plant__region__tenant", workspace_ids),
            plant__region__status=RegionStatus.APPROVED,
            plant__region__tenant__is_internal=False,
        )
        .exclude(plant__region__tenant=plant.region.tenant_id)
        .select_related("plant__region__tenant")
        .order_by("pk")
        .first()
    )
    if running is None:
        return None
    tenant = running.plant.region.tenant
    return SilentRecord(
        tenant.name,
        reverse("admin:workspace_tenant", args=(tenant.pk,)),
        first_live_issue_day(running.plant),
    )
