from __future__ import annotations

from datetime import datetime
from enum import StrEnum
from typing import TYPE_CHECKING, TypedDict

from django.db.models import Exists, OuterRef, Q, QuerySet

from pyracast.metering.lookup import unresolved_plant_codes
from pyracast.metering.models import EicLookup, OfficialScheduleMapping, ScheduleDiscoveryJob
from pyracast.metering.official_schedule_scheduler import schedule_plants
from pyracast.metering.official_schedule_status import schedule_steps
from pyracast.method_forecasts.outage_runtime import awaiting_reference, reference_evidence_exists
from pyracast.plants.models import Plant
from pyracast.regions.models import RegionStatus

if TYPE_CHECKING:
    from django_stubs_ext import WithAnnotations

CHECK_KEY = "steps_waiting_for_platform_admin"


class WaitingStep(StrEnum):
    PLAN_LINK_REVIEW = "plan_link_review"
    PLAN_BASIS_UNCONFIRMED = "plan_basis_unconfirmed"
    OUTAGE_REFERENCE_MISSING = "outage_reference_missing"
    PLANT_CODE_UNRESOLVED = "plant_code_unresolved"


class _Candidate(TypedDict):
    in_plan_scope: bool
    outage_unverified: bool
    code_unresolved: bool


def plan_linked_plants() -> QuerySet[Plant]:
    mapped = OfficialScheduleMapping.objects.filter(
        plant_id=OuterRef("pk"), revoked_at__isnull=True
    )
    discovery = ScheduleDiscoveryJob.objects.filter(
        connection_revision__connection__plant_id=OuterRef("pk")
    )
    return schedule_plants().filter(Exists(mapped) | Exists(discovery))


def _candidates() -> QuerySet[WithAnnotations[Plant, _Candidate]]:
    unresolved = EicLookup.objects.filter(
        plant_id=OuterRef("pk"),
        parameters_revision=OuterRef("parameters_revision"),
        retired_at__isnull=True,
    )
    return (
        Plant.objects.active()
        .filter(region__status=RegionStatus.APPROVED)
        .annotate(
            in_plan_scope=Exists(plan_linked_plants().filter(pk=OuterRef("pk"))),
            outage_unverified=Exists(awaiting_reference().filter(pk=OuterRef("pk"))),
            code_unresolved=Exists(unresolved_plant_codes(unresolved)),
        )
        .filter(Q(in_plan_scope=True) | Q(outage_unverified=True) | Q(code_unresolved=True))
        .select_related("current_configuration__binding")
        .order_by("pk")
    )


def _plant_steps(
    plant: WithAnnotations[Plant, _Candidate], now: datetime
) -> tuple[WaitingStep, ...]:
    found: set[WaitingStep] = set()
    if plant.in_plan_scope:
        steps = schedule_steps(plant, now)
        if steps.review:
            found.add(WaitingStep.PLAN_LINK_REVIEW)
        if steps.basis:
            found.add(WaitingStep.PLAN_BASIS_UNCONFIRMED)
    configuration = plant.current_configuration
    if (
        plant.outage_unverified
        and configuration is not None
        and reference_evidence_exists(configuration, now)
    ):
        found.add(WaitingStep.OUTAGE_REFERENCE_MISSING)
    if plant.code_unresolved:
        found.add(WaitingStep.PLANT_CODE_UNRESOLVED)
    return tuple(step for step in WaitingStep if step in found)


def waiting_steps(now: datetime) -> dict[int, tuple[WaitingStep, ...]]:
    """The steps waiting at each approved plant's region, in WaitingStep order; the health
    count, its plant list and the console's action links all read this one decision."""
    by_region = {plant.region_id: _plant_steps(plant, now) for plant in _candidates()}
    return {region_id: steps for region_id, steps in by_region.items() if steps}
