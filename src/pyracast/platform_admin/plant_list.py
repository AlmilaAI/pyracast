from __future__ import annotations

from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import TYPE_CHECKING, Any, TypedDict

from django.core.paginator import Paginator
from django.db.models import F, OuterRef, Q, QuerySet, Subquery
from django.db.models.functions import Coalesce, JSONObject, Least, TruncDate
from django.urls import reverse
from django.utils import timezone
from django.utils.formats import date_format
from django.utils.translation import gettext as _
from django.utils.translation import gettext_lazy, ngettext

from pyracast.db import read_snapshot
from pyracast.epias import TIMEZONE
from pyracast.metering.code_state import reviewed_market_code
from pyracast.metering.models import EpiasConnectionRevision, PlantCodeProposal
from pyracast.method_forecasts import provisional_clock
from pyracast.method_forecasts.scheduler import missing_tomorrow_reference
from pyracast.orchestration.delivery_health import DISPATCH_LAG, Scope, Window, listed
from pyracast.orchestration.waiting_steps import (
    CHECK_KEY,
    WaitingStep,
    approvals_waiting,
    waiting_steps,
)
from pyracast.plants.capacity import plant_capacity, with_latest_capacity
from pyracast.plants.issued_forecasts import (
    issue_at_current_basis,
    issue_at_current_location,
    latest_current_issue_at,
)
from pyracast.plants.known_plants.review import compare_public_record
from pyracast.plants.models import (
    MethodIssue,
    MethodIssueOrigin,
    MethodIssueStatus,
    MethodIssueVersion,
    Plant,
)
from pyracast.plants.parameters import declaration
from pyracast.plants.regime import plant_regime, with_latest_regime
from pyracast.platform_admin.health import PRESENTATION, own_check
from pyracast.platform_admin.plan_steps import PLAN_STEPS, IssueAction, plan_page, plan_step_actions
from pyracast.platform_admin.plant_reasons import REASONS, missing_tomorrow, moment
from pyracast.platform_admin.silent_record import other_workspace_tenants_by_eic
from pyracast.regions.customer_order import CustomerRank, region_rank
from pyracast.regions.models import LocationChangeStatus, Region, RegionStatus

if TYPE_CHECKING:
    from django_stubs_ext import StrOrPromise, StrPromise, WithAnnotations


@dataclass(frozen=True)
class PlantSummary:
    id: int
    name: str
    company: str
    plant_name: str
    status: str
    status_label: StrOrPromise
    created_at: datetime
    latest_issue_at: datetime | None
    review_url: str
    seen_by: StrOrPromise
    issue_reasons: tuple[str, ...] = ()
    issue_actions: tuple[IssueAction, ...] = ()
    record_verdict: str = ""
    record_verdict_label: StrOrPromise = ""
    record_other_workspace: bool = False


PLANT_SCOPES: frozenset[Scope] = frozenset({"plants", "sites"})
LISTED_BECAUSE = {
    "meter_identity_contradictions": gettext_lazy(
        "Settlement ID changed in EPİAŞ; settlement collection is paused until both identities "
        "are verified."
    ),
    "invalid_reminder_recipients": gettext_lazy(
        "A saved forecast email recipient is not a valid address."
    ),
    "market_response_changed": gettext_lazy(
        "The latest market answer did not match what the collection reads."
    ),
    "overdue_method_jobs": gettext_lazy("The morning update is waiting past its time."),
    "interrupted_method_jobs": gettext_lazy("The morning update was interrupted."),
}

# The query value of each rank on the plant list, and its words there.
SEEN_BY: Mapping[CustomerRank, tuple[str, StrPromise]] = {
    CustomerRank.MAILED: ("mailed", gettext_lazy("Daily email goes out")),
    CustomerRank.VISIBLE: ("visible", gettext_lazy("Customer can open it")),
    CustomerRank.SILENT: ("silent", gettext_lazy("Only Pyracast")),
}
PRODUCTION_DATA_ISSUES = frozenset({"meter_identity_contradictions", "meter_days_missing"})


class WorkspaceAnnotations(TypedDict):
    workspace_plant_name: str | None
    workspace_latest_issue_at: datetime | None
    customer_rank: int


def workspace_regions() -> QuerySet[WithAnnotations[Region, WorkspaceAnnotations]]:
    return (
        Region.objects.active()
        .select_related("tenant")
        .annotate(
            workspace_plant_name=Subquery(
                Plant.objects.filter(region_id=OuterRef("pk")).order_by("pk").values("name")[:1]
            ),
            workspace_latest_issue_at=latest_current_issue_at(OuterRef("pk")),
            customer_rank=region_rank(),
        )
        .order_by("customer_rank", "tenant__name", "workspace_plant_name", "pk")
    )


def production_review_url(region_id: int) -> str:
    return reverse("admin:workspace_plant", args=(region_id,), fragment="production-data-title")


STEP_ACTIONS: Mapping[WaitingStep, tuple[StrPromise, Callable[[int], str]]] = {
    WaitingStep.PLANT_REVIEW: (
        gettext_lazy("Review the plant"),
        lambda region_id: reverse("admin:workspace_plant", args=(region_id,)),
    ),
    WaitingStep.LOCATION_CHANGE_REVIEW: (
        gettext_lazy("Review the location change"),
        lambda region_id: reverse(
            "admin:workspace_plant", args=(region_id,), fragment="location-title"
        ),
    ),
    WaitingStep.PLAN_LINK_REVIEW: (
        gettext_lazy("Review the plant and units"),
        lambda region_id: plan_page(region_id, "?advanced=1#catalog-title"),
    ),
    WaitingStep.PLAN_BASIS_UNCONFIRMED: (
        gettext_lazy("Confirm what the plan measures"),
        lambda region_id: plan_page(region_id, "#basis-title"),
    ),
    WaitingStep.PLANT_CODE_UNRESOLVED: (
        gettext_lazy("Check the plant code"),
        production_review_url,
    ),
    WaitingStep.READINGS_MISSING: (
        gettext_lazy("Find the missing production readings"),
        production_review_url,
    ),
}


def waiting_step_action(step: WaitingStep, region_id: int, since: datetime | None) -> IssueAction:
    label, make_url = STEP_ACTIONS[step]
    return IssueAction(str(label), make_url(region_id), since)


def waiting_step_actions(now: datetime) -> dict[int, tuple[IssueAction, ...]]:
    sent = approvals_waiting()
    return {
        region_id: tuple(
            waiting_step_action(step, region_id, sent.get(region_id, {}).get(step))
            for step in steps
        )
        for region_id, steps in waiting_steps(now, approvals=sent).items()
    }


def listed_because(
    issue: str,
    region: WithAnnotations[Region, WorkspaceAnnotations],
    now: datetime,
    details: tuple[str, ...],
) -> tuple[str, ...]:
    if issue == "tomorrow_missing":
        return (
            _("No new forecast for %(day)s. Morning update: %(update)s")
            % {
                "day": date_format(missing_tomorrow(now, region.timezone), "j M"),
                "update": moment(missing_tomorrow_reference(now)),
            },
            *details,
        )
    return details or (str(LISTED_BECAUSE.get(issue, PRESENTATION[issue].help)),)


def pending_record_verdicts(
    regions: Sequence[Region],
) -> dict[int, tuple[str, StrOrPromise, bool]]:
    pending = {region.pk: region for region in regions if region.status == RegionStatus.PENDING}
    if not pending:
        return {}
    plants_by_region: dict[int, Plant] = {}
    loaded = with_latest_regime(
        with_latest_capacity(
            Plant.objects.filter(region_id__in=pending)
            .select_related("submission", "current_configuration", "epiasconnection")
            .order_by("pk")
        )
    )
    for plant in loaded:
        plants_by_region.setdefault(plant.region_id, plant)
    plant_ids = [plant.pk for plant in plants_by_region.values()]
    proposals_by_plant: dict[int, PlantCodeProposal] = {
        proposal.plant_id: proposal
        for proposal in PlantCodeProposal.objects.open()
        .filter(plant_id__in=plant_ids)
        .order_by("pk")
    }
    eic_by_region: dict[int, str] = {}
    for region_id, plant in plants_by_region.items():
        connection = getattr(plant, "epiasconnection", None)
        if connection is not None and (connection.enabled or connection.reconnect_required):
            eic_by_region[region_id] = connection.eic
        elif (proposal := proposals_by_plant.get(plant.pk)) is not None:
            eic_by_region[region_id] = proposal.eic
    tenants_by_eic = other_workspace_tenants_by_eic(eic_by_region.values())
    result: dict[int, tuple[str, StrOrPromise, bool]] = {}
    for region_id, region in pending.items():
        pending_plant = plants_by_region.get(region_id)
        eic = eic_by_region.get(region_id, "")
        other_ws = bool(eic and (tenants_by_eic.get(eic, set()) - {region.tenant_id}))
        if pending_plant is None or not eic:
            result[region_id] = ("no_record", _("No record"), other_ws)
            continue
        pending_plant.region = region
        market_code = reviewed_market_code(pending_plant)
        cap = plant_capacity(pending_plant)
        reg = plant_regime(pending_plant)
        comparison = compare_public_record(
            region,
            pending_plant,
            declaration(pending_plant),
            cap[1] if cap is not None else (),
            reg[1] if reg is not None else (),
            eic=market_code.code if market_code is not None else eic,
            verified_eic=market_code is not None,
            registered_name=market_code.registered_name if market_code is not None else "",
        )
        if comparison is None:
            result[region_id] = ("no_record", _("No record"), other_ws)
        elif comparison.verdict == "agrees":
            result[region_id] = ("agrees", _("Agrees with record"), other_ws)
        elif comparison.verdict == "incomplete":
            result[region_id] = ("incomplete", _("Record incomplete"), other_ws)
        else:
            count = len(comparison.differences)
            result[region_id] = (
                "differs",
                ngettext("Differs (%(count)s)", "Differs (%(count)s)", count) % {"count": count},
                other_ws,
            )
    return result


def summarize_plant(
    region: WithAnnotations[Region, WorkspaceAnnotations],
    issue: str = "",
    *,
    now: datetime | None = None,
    details: tuple[str, ...] = (),
    actions: tuple[IssueAction, ...] = (),
    record_verdict: tuple[str, StrOrPromise, bool] = ("", "", False),
) -> PlantSummary:
    now = now if now is not None else timezone.now()
    issue_reasons = listed_because(issue, region, now, details) if issue and not actions else ()
    verdict, verdict_label, other_ws = record_verdict
    return PlantSummary(
        id=region.pk,
        name=region.name,
        company=region.tenant.name,
        plant_name=region.workspace_plant_name or region.name,
        status=region.status,
        status_label=RegionStatus(region.status).label,
        created_at=region.created_at,
        latest_issue_at=region.workspace_latest_issue_at,
        review_url=reverse(
            "admin:workspace_plant",
            args=(region.pk,),
            fragment="production-data-title" if issue in PRODUCTION_DATA_ISSUES else None,
        ),
        seen_by=SEEN_BY[CustomerRank(region.customer_rank)][1],
        issue_reasons=issue_reasons,
        issue_actions=actions,
        record_verdict=verdict,
        record_verdict_label=verdict_label,
        record_other_workspace=other_ws,
    )


@dataclass(frozen=True, slots=True)
class ListedPlants:
    """The plants behind one `issue` of the plant list, by region, and why each is there."""

    key: str
    label: StrOrPromise
    region_ids: Collection[int]
    details: Mapping[int, tuple[str, ...]] = field(default_factory=dict)
    actions: Mapping[int, tuple[IssueAction, ...]] = field(default_factory=dict)


def _clock_reasons(now: datetime) -> dict[int, tuple[str, ...]]:
    latest = (
        MethodIssue.objects.customer_visible()
        .filter(
            issue_at_current_location(),
            issue_at_current_basis(),
            plant__region__in=Region.objects.active().filter(
                status=RegionStatus.APPROVED, tenant__is_internal=False
            ),
            plant__epiasconnection__enabled=True,
            origin=MethodIssueOrigin.LIVE,
            mode="paid",
            status=MethodIssueStatus.ISSUED,
            issued_at__lte=now,
            target_date__gte=now.astimezone(TIMEZONE).date(),
        )
        # Match last_meter_day even on an issue with no exclusion pin.
        .alias(
            readable=Least(
                F("target_date") - timedelta(days=2),
                TruncDate("reference_at", tzinfo=TIMEZONE) - timedelta(days=1),
            )
        )
        .order_by("plant_id", "-readable", "-slot_at", "-issued_at", "target_date", "-pk")
        .distinct("plant_id")
    )
    version = MethodIssueVersion.objects.filter(
        issue_id=OuterRef("pk"), plant_id=OuterRef("plant_id"), committed_at__lte=now
    ).order_by("-version_number")
    period = EpiasConnectionRevision.objects.filter(
        connection_id=OuterRef("plant__epiasconnection__pk"),
        revision=OuterRef("plant__epiasconnection__revision"),
    )
    # Keep the envelope even when a newer version has cleared the exclusion.
    stamp = JSONObject(clock="inputs__provisional_clock")
    chosen = (
        MethodIssue.objects.customer_visible()
        .filter(pk__in=latest.values("pk"))
        .values_list(
            "plant__region_id",
            "plant__epiasconnection__pk",
            "plant__epiasconnection__provider_plant_id",
            "plant__epiasconnection__settlement_plant_id",
            Subquery(period.values("meter_period_start")[:1]),
            Coalesce(Subquery(version.values(pin=stamp)[:1]), stamp),
        )
    )
    reasons: dict[int, tuple[str, ...]] = {}
    for region, connection, rt, settlement, start, pins in chosen:
        pin = pins["clock"]
        if not pin or not pin.get("since") or not start or not settlement:
            continue
        if (pin["connection"], pin["period"], pin["rt"], pin["settlement"]) == (
            connection,
            start,
            rt,
            settlement,
        ):
            reasons[region] = (
                _("Provisional readings excluded since %(day)s.")
                % {"day": date_format(date.fromisoformat(pin["since"]), "j M Y")},
            )
    return reasons


def _listed_plants(issue: str, now: datetime) -> ListedPlants | None:
    if issue == "provisional_clock":
        details = _clock_reasons(now)
        return ListedPlants(
            issue, _("Provisional hours out of step"), details.keys(), details=details
        )
    if issue == PLAN_STEPS:
        actions = plan_step_actions(now)
        return ListedPlants(issue, _("Plant schedule (KGÜP)"), actions.keys(), actions=actions)
    selected = own_check(issue, PLANT_SCOPES)
    if selected is None:
        return None
    label = PRESENTATION[issue].label
    window = Window(now, DISPATCH_LAG)
    if issue == CHECK_KEY:
        actions = waiting_step_actions(now)
        return ListedPlants(issue, label, actions.keys(), actions=actions)
    if read_reasons := REASONS.get(issue):
        details = read_reasons(window)
        return ListedPlants(issue, label, details.keys(), details=details)
    return ListedPlants(issue, label, list(listed(selected, window).values_list("pk", flat=True)))


def plant_list_context(
    query: str,
    status: str,
    page: str,
    issue: str = "",
    *,
    location_change: str = "",
    seen_by: str = "",
) -> dict[str, Any]:
    with read_snapshot():
        now = timezone.now()
        regions = workspace_regions()
        if location_change == LocationChangeStatus.PENDING:
            regions = regions.filter(
                regionlocationchangerequest__status=LocationChangeStatus.PENDING
            ).distinct()
        else:
            location_change = ""
        behind = _listed_plants(issue, now)
        if behind is not None:
            regions = regions.filter(pk__in=behind.region_ids)
        if query:
            regions = regions.filter(
                Q(name__icontains=query)
                | Q(tenant__name__icontains=query)
                | Q(plant__name__icontains=query)
            ).distinct()
        if status in RegionStatus.values:
            regions = regions.filter(status=status)
        else:
            status = ""
        ranks = {value: rank for rank, (value, _label) in SEEN_BY.items()}
        if seen_by in ranks:
            regions = regions.filter(customer_rank=ranks[seen_by])
        else:
            seen_by = ""
        page_obj = Paginator(regions, 20).get_page(page)
        page_regions = list(page_obj)
        verdicts = pending_record_verdicts(page_regions)
        plants = [
            summarize_plant(
                region,
                behind.key if behind else "",
                now=now,
                details=behind.details.get(region.pk, ()) if behind else (),
                actions=behind.actions.get(region.pk, ()) if behind else (),
                record_verdict=verdicts.get(region.pk, ("", "", False)),
            )
            for region in page_regions
        ]
        return {
            "plants": plants,
            "page_obj": page_obj,
            "q": query,
            "status": status,
            "status_choices": RegionStatus.choices,
            "seen_by": seen_by,
            "seen_by_choices": tuple(SEEN_BY.values()),
            "health_filter": behind,
            "clock_filter": bool(provisional_clock.PROVEN_OFFSETS),
            "location_change": location_change,
        }
