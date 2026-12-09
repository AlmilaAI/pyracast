from datetime import datetime

from django.db.models import Q, QuerySet

from pyracast.background.lease import holding
from pyracast.forecasts.timing import update_start
from pyracast.plants.models import PlantMethodFacts
from pyracast.plants.morning_work import available_slots, issuable_plant
from pyracast.update_clock import morning_of

from .assemble import morning_day_over
from .models import MethodSlotJob, SlotStatus

WAITING = (SlotStatus.PENDING, SlotStatus.RETRY)


def issuable() -> Q:
    return issuable_plant("plant__")


def morning_to_open(facts: PlantMethodFacts, now: datetime) -> datetime | None:
    """The morning whose job the dispatcher opens for these facts at `now`, if any; reads only."""
    region = facts.plant.region
    start = update_start(region)
    reference = morning_of(now)
    if (
        start is None
        or reference < max(facts.recorded_at, start)
        or morning_day_over(reference, region.timezone, now)
    ):
        return None
    return reference


def plant_morning_to_open(plant_id: int, now: datetime) -> datetime | None:
    """The morning whose job the dispatcher would open for the plant at `now`; reads only."""
    facts = (
        PlantMethodFacts.objects.filter(plant_id=plant_id)
        .select_related("plant__region")
        .order_by("recorded_at", "pk")
        .first()
    )
    return morning_to_open(facts, now) if facts is not None else None


def claimable_slots(now: datetime) -> QuerySet[MethodSlotJob]:
    return MethodSlotJob.objects.filter(available_slots(now))


def due_slot_jobs(now: datetime) -> QuerySet[MethodSlotJob]:
    return claimable_slots(now).filter(issuable())


def method_slot_open(now: datetime, lookahead: datetime) -> bool:
    return MethodSlotJob.objects.filter(
        holding(SlotStatus.RUNNING, now)
        | Q(pk__in=due_slot_jobs(now).values("pk"))
        | Q(pk__in=due_slot_jobs(lookahead).values("pk"))
    ).exists()
