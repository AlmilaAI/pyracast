from collections.abc import Collection
from dataclasses import dataclass
from datetime import date

from django.db.models import Q
from django.urls import reverse

from pyracast.metering.market_priority import connected_plants
from pyracast.metering.models import EpiasConnection, PlantCodeProposal
from pyracast.method_forecasts.retrospective import first_live_issue_day
from pyracast.plants.models import Plant, active_plant
from pyracast.regions.customer_order import silent_by, workspace_ids
from pyracast.regions.models import RegionStatus


@dataclass(frozen=True, slots=True)
class SilentRecord:
    workspace: str
    url: str
    first_day: date | None
    tenant_id: int = 0


@dataclass(frozen=True, slots=True)
class OtherCodeWorkspace:
    tenant_id: int
    workspace: str
    workspace_url: str
    plant_url: str
    status_label: str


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
        tenant_id=tenant.pk,
    )


def other_workspaces_with_code(
    eic: str,
    *,
    tenant_id: int,
    exclude_tenant_id: int | None = None,
) -> tuple[OtherCodeWorkspace, ...]:
    """Other active non-internal workspaces holding `eic` via connection or open proposal."""
    if not eic:
        return ()
    excluded = {tenant_id} | ({exclude_tenant_id} if exclude_tenant_id else set())
    found: dict[int, OtherCodeWorkspace] = {}
    conns = (
        EpiasConnection.objects.filter(
            active_plant("plant__"),
            Q(enabled=True) | Q(reconnect_required=True),
            eic=eic,
            plant__region__tenant__is_internal=False,
        )
        .exclude(plant__region__tenant_id__in=excluded)
        .select_related("plant__region__tenant")
        .order_by("pk")
    )
    for conn in conns:
        region = conn.plant.region
        found.setdefault(
            region.tenant_id,
            OtherCodeWorkspace(
                tenant_id=region.tenant_id,
                workspace=region.tenant.name,
                workspace_url=reverse("admin:workspace_tenant", args=(region.tenant_id,)),
                plant_url=reverse("admin:workspace_plant", args=(region.pk,)),
                status_label=str(RegionStatus(region.status).label),
            ),
        )
    proposals = (
        PlantCodeProposal.objects.open()
        .filter(
            active_plant("plant__"),
            eic=eic,
            plant__region__tenant__is_internal=False,
        )
        .exclude(plant__region__tenant_id__in=excluded)
        .select_related("plant__region__tenant")
        .order_by("pk")
    )
    for proposal in proposals:
        region = proposal.plant.region
        found.setdefault(
            region.tenant_id,
            OtherCodeWorkspace(
                tenant_id=region.tenant_id,
                workspace=region.tenant.name,
                workspace_url=reverse("admin:workspace_tenant", args=(region.tenant_id,)),
                plant_url=reverse("admin:workspace_plant", args=(region.pk,)),
                status_label=str(RegionStatus(region.status).label),
            ),
        )
    return tuple(found.values())


def other_workspace_tenants_by_eic(eics: Collection[str]) -> dict[str, set[int]]:
    """Map each EIC to the set of active non-internal tenant IDs holding it."""
    codes = {code for code in eics if code}
    if not codes:
        return {}
    by_eic: dict[str, set[int]] = {}
    for code, tid in EpiasConnection.objects.filter(
        active_plant("plant__"),
        Q(enabled=True) | Q(reconnect_required=True),
        eic__in=codes,
        plant__region__tenant__is_internal=False,
    ).values_list("eic", "plant__region__tenant_id"):
        by_eic.setdefault(code, set()).add(tid)
    for code, tid in (
        PlantCodeProposal.objects.open()
        .filter(
            active_plant("plant__"),
            eic__in=codes,
            plant__region__tenant__is_internal=False,
        )
        .values_list("eic", "plant__region__tenant_id")
    ):
        by_eic.setdefault(code, set()).add(tid)
    return by_eic
