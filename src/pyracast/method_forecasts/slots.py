from datetime import datetime

from django.db import transaction
from django.db.models import Q, QuerySet

from pyracast.background.lease import holding
from pyracast.forecasts.timing import update_start
from pyracast.hosted_weather.roads import denied_everywhere
from pyracast.openmeteo.access import Mode
from pyracast.plants.models import Plant, PlantMethodFacts
from pyracast.plants.morning_work import available_slots, issuable_plant, morning_phase
from pyracast.update_clock import catch_up_checks, morning_of

from .assemble import morning_day_over
from .inputs import latest_site_facts, site_epoch_facts_queryset
from .models import MethodSlotJob, SlotPhase, SlotStatus

WAITING = (SlotStatus.PENDING, SlotStatus.RETRY)


def issuable() -> Q:
    return issuable_plant("plant__")


def slot_to_open(facts: PlantMethodFacts, slot: datetime, now: datetime) -> datetime | None:
    """Whether `slot` should open for these facts at `now`; reads only."""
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


def morning_to_open(facts: PlantMethodFacts, now: datetime) -> datetime | None:
    """The morning whose job the dispatcher opens for these facts at `now`, if any; reads only."""
    return slot_to_open(facts, morning_of(now), now)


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
    return MethodSlotJob.objects.filter(morning_phase(), available_slots(now))


def due_slot_jobs(now: datetime) -> QuerySet[MethodSlotJob]:
    return claimable_slots(now).filter(issuable())


def open_method_slots(now: datetime, lookahead: datetime) -> QuerySet[MethodSlotJob]:
    return MethodSlotJob.objects.filter(
        morning_phase(),
        holding(SlotStatus.RUNNING, now)
        | Q(pk__in=due_slot_jobs(now).values("pk"))
        | Q(pk__in=due_slot_jobs(lookahead).values("pk")),
        plant__region__tenant__is_internal=False,
    )


def refusal_cleared(slot: datetime, now: datetime) -> bool:
    """Whether the first check after the window can still ask for the newest weather."""
    return now < catch_up_checks(slot)[0] and not denied_everywhere(Mode.PAID)


@transaction.atomic
def reopen_refused_morning(now: datetime) -> None:
    """A refusal cleared before the first check after the window sends the morning back to it."""
    reference = morning_of(now)
    if not refusal_cleared(reference, now):
        return
    jobs = MethodSlotJob.objects.filter(morning_phase(), slot_at=reference, key_refused=True)
    # A job ending at this moment may not have seen the refusal cleared; its lock waits for it.
    list(jobs.order_by("pk").select_for_update(of=("self",)).values_list("pk"))
    jobs.filter(status__in=(SlotStatus.SUCCEEDED, SlotStatus.FAILED)).update(
        status=SlotStatus.RETRY,
        phase=SlotPhase.CATCH_UP,
        key_refused=False,
        attempts=0,
        last_error="",
        available_at=catch_up_checks(reference)[0],
        finished_at=None,
    )
