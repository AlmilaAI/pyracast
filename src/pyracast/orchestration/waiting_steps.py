from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime
from enum import StrEnum
from typing import TYPE_CHECKING, TypedDict

from django.db.models import Exists, OuterRef, Q, QuerySet

from pyracast.incidents.detection_state import (
    ACTIONABLE_UNRESOLVED_REASONS,
    OutageReferenceUnresolvedReason,
)
from pyracast.incidents.stop_decisions import plants_with_readings_missing
from pyracast.metering.models import (
    OfficialScheduleMapping,
    PlantCodeProposal,
    ScheduleDiscoveryJob,
)
from pyracast.metering.official_schedule_scheduler import schedule_plants
from pyracast.metering.official_schedule_status import schedule_steps
from pyracast.method_forecasts.outage_reference_runtime import current_unresolved_references
from pyracast.plants.models import Plant
from pyracast.regions.models import (
    LocationChangeStatus,
    Region,
    RegionLocationChangeRequest,
    RegionStatus,
    active_region,
)
from pyracast.regions.review import with_review_started_at

if TYPE_CHECKING:
    from django_stubs_ext import WithAnnotations

CHECK_KEY = "steps_waiting_for_platform_admin"


class WaitingStep(StrEnum):
    PLANT_REVIEW = "plant_review"
    LOCATION_CHANGE_REVIEW = "location_change_review"
    PLAN_LINK_REVIEW = "plan_link_review"
    PLAN_BASIS_UNCONFIRMED = "plan_basis_unconfirmed"
    OUTAGE_REFERENCE_MISSING = "outage_reference_missing"
    PLANT_CODE_UNRESOLVED = "plant_code_unresolved"
    READINGS_MISSING = "readings_missing"


class _Candidate(TypedDict):
    in_plan_scope: bool
    code_unresolved: bool
    readings_missing: bool


def plan_linked_plants() -> QuerySet[Plant]:
    mapped = OfficialScheduleMapping.objects.filter(
        plant_id=OuterRef("pk"), revoked_at__isnull=True
    )
    discovery = ScheduleDiscoveryJob.objects.filter(
        connection_revision__connection__plant_id=OuterRef("pk")
    )
    return schedule_plants().filter(Exists(mapped) | Exists(discovery))


def _candidates() -> QuerySet[WithAnnotations[Plant, _Candidate]]:
    unresolved = PlantCodeProposal.objects.open().needs_review().filter(plant_id=OuterRef("pk"))
    return (
        Plant.objects.active()
        .filter(region__status=RegionStatus.APPROVED)
        .annotate(
            in_plan_scope=Exists(plan_linked_plants().filter(pk=OuterRef("pk"))),
            code_unresolved=Exists(unresolved),
            readings_missing=Q(pk__in=plants_with_readings_missing()),
        )
        .filter(Q(in_plan_scope=True) | Q(code_unresolved=True) | Q(readings_missing=True))
        .order_by("pk")
    )


def _plant_steps(plant: WithAnnotations[Plant, _Candidate], now: datetime) -> set[WaitingStep]:
    found: set[WaitingStep] = set()
    if plant.in_plan_scope:
        steps = schedule_steps(plant, now)
        if steps.review:
            found.add(WaitingStep.PLAN_LINK_REVIEW)
        if steps.basis:
            found.add(WaitingStep.PLAN_BASIS_UNCONFIRMED)
    if plant.code_unresolved:
        found.add(WaitingStep.PLANT_CODE_UNRESOLVED)
    if plant.readings_missing:
        found.add(WaitingStep.READINGS_MISSING)
    return found


def approvals_waiting() -> dict[int, dict[WaitingStep, datetime]]:
    """When each registered plant and location change that still needs our decision was sent."""
    found: dict[int, dict[WaitingStep, datetime]] = {}
    plants = with_review_started_at(
        Region.objects.active().filter(
            Exists(Plant.objects.active().filter(region_id=OuterRef("pk"))),
            status=RegionStatus.PENDING,
        )
    )
    for region_id, sent_at in plants.values_list("pk", "review_started_at"):
        found[region_id] = {WaitingStep.PLANT_REVIEW: sent_at}
    changes = RegionLocationChangeRequest.objects.filter(
        active_region("region__"), status=LocationChangeStatus.PENDING
    )
    for region_id, sent_at in changes.values_list("region_id", "created_at"):
        found.setdefault(region_id, {})[WaitingStep.LOCATION_CHANGE_REVIEW] = sent_at
    return found


def waiting_steps(
    now: datetime,
    *,
    unresolved: Mapping[int, OutageReferenceUnresolvedReason] | None = None,
    approvals: Mapping[int, Mapping[WaitingStep, datetime]] | None = None,
) -> dict[int, tuple[WaitingStep, ...]]:
    """The steps waiting at each region, in WaitingStep order; the health count, its plant list
    and the console's action links all read this one decision."""
    reasons = current_unresolved_references() if unresolved is None else unresolved
    found_by_region: dict[int, set[WaitingStep]] = {
        plant.region_id: _plant_steps(plant, now) for plant in _candidates()
    }
    for region_id, reason in reasons.items():
        if reason in ACTIONABLE_UNRESOLVED_REASONS:
            found_by_region.setdefault(region_id, set()).add(WaitingStep.OUTAGE_REFERENCE_MISSING)
    sent = approvals_waiting() if approvals is None else approvals
    for region_id, steps in sent.items():
        found_by_region.setdefault(region_id, set()).update(steps)
    return {
        region_id: tuple(step for step in WaitingStep if step in found)
        for region_id, found in sorted(found_by_region.items())
        if found
    }
