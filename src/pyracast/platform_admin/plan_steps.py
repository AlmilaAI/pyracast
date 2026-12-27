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


def by_customer(plants: QuerySet[Plant]) -> QuerySet[Plant]:
    """Plants of ordinary workspaces, a customer's first; `rank` is their `CustomerRank`."""
    return (
        plants.filter(region__tenant__is_internal=False)
        .annotate(rank=rank_by("region", region_ids))
        .select_related("region__tenant")
        .order_by("rank", "region__tenant__name", "name", "pk")
    )


def _plan_steps_plants(steps: Mapping[int, ScheduleSteps]) -> QuerySet[Plant]:
    """The plants with an open step of their plan."""
    open_steps = [pk for pk, found in steps.items() if found.review or found.basis or found.missed]
    return by_customer(Plant.objects.filter(pk__in=open_steps))


def plants_with_missed_days(steps: Mapping[int, ScheduleSteps]) -> list[Plant]:
    return [plant for plant in _plan_steps_plants(steps) if steps[plant.pk].missed]


def plan_step_rows(steps: Mapping[int, ScheduleSteps]) -> list[tuple[Plant, list[IssueAction]]]:
    """The plants with an open step of their plan, a customer's first, each with its steps."""
    return [
        (plant, list(_plan_step_actions(plant.region_id, steps[plant.pk])))
        for plant in _plan_steps_plants(steps)
    ]


def plan_step_actions(now: datetime) -> dict[int, tuple[IssueAction, ...]]:
    return {
        plant.region_id: tuple(actions) for plant, actions in plan_step_rows(read_plan_steps(now))
    }
