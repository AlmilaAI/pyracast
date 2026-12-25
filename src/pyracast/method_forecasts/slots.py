from datetime import datetime

from django.db.models import Q, QuerySet

from pyracast.background.deadlines import LEASE
from pyracast.background.lease import holding
from pyracast.plants.models import Plant, PlantMethodFacts
from pyracast.plants.morning_work import (
    available_slots,
    issuable_plant,
    morning_phase,
    morning_slot,
)
from pyracast.regions.review import update_start
from pyracast.update_clock import in_bid_closing_quiet, in_morning_protection, morning_of

from .assemble import morning_day_over
from .inputs import latest_site_facts, site_epoch_facts_queryset
from .models import MethodSlotJob, SlotStatus

WAITING = (SlotStatus.PENDING, SlotStatus.RETRY)


def issuable() -> Q:
    return issuable_plant("plant__")


def morning_to_open(facts: PlantMethodFacts, now: datetime) -> datetime | None:
    """The morning whose job the dispatcher opens for these facts at `now`, if any; reads only."""
    slot = morning_of(now)
    region = facts.plant.region
    start = update_start(region)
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
        or slot < max(enrolled, start)
        or morning_day_over(slot, region.timezone, now)
    ):
        return None
    return slot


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


def claimable_slots(now: datetime, *, include_bid: bool = True) -> QuerySet[MethodSlotJob]:
    qs = MethodSlotJob.objects.filter(morning_phase(), available_slots(now))
    if not include_bid or in_morning_protection(now, LEASE) or in_bid_closing_quiet(now, LEASE):
        return qs.filter(morning_slot())
    return qs


def due_slot_jobs(now: datetime, *, include_bid: bool = True) -> QuerySet[MethodSlotJob]:
    return claimable_slots(now, include_bid=include_bid).filter(issuable())


def open_method_slots(now: datetime, lookahead: datetime) -> QuerySet[MethodSlotJob]:
    return MethodSlotJob.objects.filter(
        morning_phase(),
        morning_slot(),
        holding(SlotStatus.RUNNING, now)
        | Q(pk__in=due_slot_jobs(now, include_bid=False).values("pk"))
        | Q(pk__in=due_slot_jobs(lookahead, include_bid=False).values("pk")),
        plant__region__tenant__is_internal=False,
    )
