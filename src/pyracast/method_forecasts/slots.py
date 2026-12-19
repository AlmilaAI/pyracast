from datetime import datetime

from django.db.models import Q, QuerySet

from pyracast.background.lease import holding
from pyracast.forecasts.timing import update_start
from pyracast.plants.models import Plant, PlantMethodFacts
from pyracast.plants.morning_work import available_slots, issuable_plant
from pyracast.update_clock import morning_of

from .assemble import morning_day_over
from .inputs import latest_site_facts, site_epoch_facts_queryset
from .models import MethodSlotJob, SlotStatus

WAITING = (SlotStatus.PENDING, SlotStatus.RETRY)


def issuable() -> Q:
    return issuable_plant("plant__")


def morning_to_open(facts: PlantMethodFacts, now: datetime) -> datetime | None:
    """The morning whose job the dispatcher opens for these facts at `now`, if any; reads only."""
    region = facts.plant.region
    start = update_start(region)
    reference = morning_of(now)
    enrolled = facts.recorded_at
    if facts.effective_from:
        enrolled = (
            site_epoch_facts_queryset()
            .filter(plant_id=facts.plant_id)
            .order_by("revision")
            .values_list("recorded_at", flat=True)[0]
        )
    if (
        start is None
        or (facts.latitude, facts.longitude) != (region.latitude, region.longitude)
        or reference < max(enrolled, start)
        or morning_day_over(reference, region.timezone, now)
    ):
        return None
    return reference


def plant_morning_to_open(plant_id: int, now: datetime) -> datetime | None:
    """The morning whose job the dispatcher would open for the plant at `now`; reads only."""
    plant = Plant.objects.active().select_related("region").filter(pk=plant_id).first()
    if plant is None:
        return None
    facts = latest_site_facts(plant.pk, plant.region, as_of=morning_of(now), withdrawal_as_of=now)
    if facts is None:
        return None
    facts.plant = plant
    return morning_to_open(facts, now)


def claimable_slots(now: datetime) -> QuerySet[MethodSlotJob]:
    return MethodSlotJob.objects.filter(available_slots(now))


def due_slot_jobs(now: datetime) -> QuerySet[MethodSlotJob]:
    return claimable_slots(now).filter(issuable())


def open_method_slots(now: datetime, lookahead: datetime) -> QuerySet[MethodSlotJob]:
    return MethodSlotJob.objects.filter(
        holding(SlotStatus.RUNNING, now)
        | Q(pk__in=due_slot_jobs(now).values("pk"))
        | Q(pk__in=due_slot_jobs(lookahead).values("pk")),
        plant__region__tenant__is_internal=False,
    )


def method_slot_open(now: datetime, lookahead: datetime) -> bool:
    return open_method_slots(now, lookahead).exists()
