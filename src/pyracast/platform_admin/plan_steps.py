from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime

from django.db.models import QuerySet
from django.urls import reverse
from django.utils.translation import gettext as _
from django.utils.translation import ngettext

from pyracast.metering.official_schedule_status import ScheduleSteps, schedule_steps
from pyracast.orchestration.waiting_steps import plan_linked_plants
from pyracast.plants.models import Plant
from pyracast.regions.customer_order import rank_by, region_ids

PLAN_STEPS = "plan_steps"
OVERVIEW_ROWS = 6


@dataclass(frozen=True, slots=True)
class IssueAction:
    label: str
    url: str
    since: datetime | None = None


def plan_page(region_id: int, fragment: str) -> str:
    return f"{reverse('admin:workspace_official_schedules', args=(region_id,))}{fragment}"


def read_plan_steps(now: datetime) -> dict[int, ScheduleSteps]:
    return schedule_steps(list(plan_linked_plants().values_list("pk", flat=True)), now)


def _plan_step_actions(region_id: int, steps: ScheduleSteps) -> tuple[IssueAction, ...]:
    found = []
    if steps.review:
        found.append((_("Review mapping"), "?advanced=1#catalog-title"))
    if steps.basis:
        found.append((_("Confirm basis"), "#basis-title"))
    if steps.missed:
        retry = ngettext("Try %(count)s day again", "Try %(count)s days again", steps.missed)
        found.append((retry % {"count": steps.missed}, "#missed-title"))
    return tuple(IssueAction(label, plan_page(region_id, part)) for label, part in found)


@dataclass(frozen=True, slots=True)
class PlanStepsRow:
    name: str
    company: str
    location: str
    url: str
    actions: tuple[IssueAction, ...]


def _plan_steps_plants(steps: Mapping[int, ScheduleSteps]) -> QuerySet[Plant]:
    """The plants with an open step of their plan, a customer's first."""
    open_steps = [pk for pk, found in steps.items() if found.review or found.basis or found.missed]
    return (
        Plant.objects.filter(pk__in=open_steps, region__tenant__is_internal=False)
        .select_related("region__tenant")
        .order_by(rank_by("region", region_ids), "region__tenant__name", "name", "pk")
    )


def plants_with_missed_days(steps: Mapping[int, ScheduleSteps]) -> list[Plant]:
    return [plant for plant in _plan_steps_plants(steps) if steps[plant.pk].missed]


def plan_step_actions(now: datetime) -> dict[int, tuple[IssueAction, ...]]:
    steps = read_plan_steps(now)
    return {
        plant.region_id: _plan_step_actions(plant.region_id, steps[plant.pk])
        for plant in _plan_steps_plants(steps)
    }


@dataclass(frozen=True, slots=True)
class PlanStepsOverview:
    rows: tuple[PlanStepsRow, ...]
    more: int
    more_url: str
    # Plants whose missed days one press asks for again; a single one has its own link.
    retried_together: int


def plan_steps_overview(steps: Mapping[int, ScheduleSteps]) -> PlanStepsOverview:
    plants = list(_plan_steps_plants(steps))
    missed = sum(bool(steps[plant.pk].missed) for plant in plants)
    return PlanStepsOverview(
        rows=tuple(
            PlanStepsRow(
                plant.name,
                plant.region.tenant.name,
                plant.region.name,
                plan_page(plant.region_id, ""),
                _plan_step_actions(plant.region_id, steps[plant.pk]),
            )
            for plant in plants[:OVERVIEW_ROWS]
        ),
        more=max(0, len(plants) - OVERVIEW_ROWS),
        more_url=f"{reverse('admin:workspace_plants')}?issue={PLAN_STEPS}",
        retried_together=missed if missed > 1 else 0,
    )
