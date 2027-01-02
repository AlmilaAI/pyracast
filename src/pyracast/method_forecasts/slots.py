from collections.abc import Sequence
from datetime import datetime

from django.db.models import Case, Exists, F, OuterRef, Q, QuerySet, Subquery, When

from pyracast.background.lease import holding
from pyracast.plants.layout import LAYOUT_REFUSALS
from pyracast.plants.models import Plant, PlantMethodFacts
from pyracast.plants.morning_work import (
    available_slots,
    issuable_plant,
    live_slot,
    morning_phase,
)
from pyracast.plants.present_version import at_the_morning
from pyracast.regions.review import began_at, beginning, update_start
from pyracast.update_clock import morning_of

from .gate import morning_day_over
from .inputs import latest_site_facts, site_epoch_facts_queryset
from .models import MethodSlotJob, SlotStatus

WAITING = (SlotStatus.PENDING, SlotStatus.RETRY)


def issuable() -> Q:
    return issuable_plant("plant__")


def _open_slot(
    facts: PlantMethodFacts,
    now: datetime,
    *,
    start: datetime | None,
    enrolled: datetime | None,
) -> datetime | None:
    slot = morning_of(now)
    region = facts.plant.region
    if (
        start is None
        or enrolled is None
        or (facts.latitude, facts.longitude) != (region.latitude, region.longitude)
        or slot < max(enrolled, start)
        or morning_day_over(slot, region.timezone, now)
    ):
        return None
    return slot


def morning_to_open(facts: PlantMethodFacts, now: datetime) -> datetime | None:
    """The morning whose job the dispatcher opens for these facts at `now`, if any; reads only."""
    start = began_at(facts.plant.region, now)
    enrolled: datetime | None = facts.recorded_at
    if facts.effective_from:
        enrolled = (
            site_epoch_facts_queryset()
            .filter(plant_id=facts.plant_id)
            .order_by("revision")
            .values_list("recorded_at", flat=True)
            .first()
        )
    return _open_slot(facts, now, start=start, enrolled=enrolled)


def mornings_to_open(facts_rows: Sequence[PlantMethodFacts], now: datetime) -> dict[int, datetime]:
    """Batched equivalent of `morning_to_open`, keyed by plant id."""
    candidates = [facts for facts in facts_rows if update_start(facts.plant.region) is not None]
    if not candidates:
        return {}
    first_epoch = (
        site_epoch_facts_queryset()
        .filter(plant_id=OuterRef("plant_id"))
        .order_by("revision")
        .values("recorded_at")[:1]
    )
    resolved: dict[int, tuple[datetime | None, datetime | None]] = {
        pk: (start, enrolled)
        for pk, start, enrolled in PlantMethodFacts.objects.filter(
            pk__in=[facts.pk for facts in candidates]
        ).values_list(
            "pk",
            beginning("plant__region__", now),
            Case(
                When(effective_from__isnull=False, then=Subquery(first_epoch)),
                default=F("recorded_at"),
            ),
        )
    }
    opened: dict[int, datetime] = {}
    for facts in candidates:
        if (row := resolved.get(facts.pk)) is None:
            continue
        start, enrolled = row
        if (slot := _open_slot(facts, now, start=start, enrolled=enrolled)) is not None:
            opened[facts.plant_id] = slot
    return opened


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


def claimable_slots(now: datetime, *, include_refresh: bool = False) -> QuerySet[MethodSlotJob]:
    slot_filter = live_slot(now) if include_refresh else at_the_morning("slot_at")
    return MethodSlotJob.objects.filter(morning_phase(), available_slots(now), slot_filter)


def due_slot_jobs(now: datetime, *, include_refresh: bool = False) -> QuerySet[MethodSlotJob]:
    return claimable_slots(now, include_refresh=include_refresh).filter(issuable())


def open_method_slots(now: datetime, lookahead: datetime) -> QuerySet[MethodSlotJob]:
    return MethodSlotJob.objects.filter(
        morning_phase(),
        holding(SlotStatus.RUNNING, now)
        | Q(pk__in=due_slot_jobs(now, include_refresh=True).values("pk"))
        | Q(pk__in=due_slot_jobs(lookahead, include_refresh=True).values("pk")),
        plant__region__tenant__is_internal=False,
    )


def failed_mornings() -> QuerySet[MethodSlotJob]:
    """Mornings that ended without a forecast, until a later one of the plant ends well."""
    mornings = MethodSlotJob.objects.filter(morning_phase(), at_the_morning("slot_at"))
    later = mornings.filter(
        plant_id=OuterRef("plant_id"),
        slot_at__gt=OuterRef("slot_at"),
        status__in=(SlotStatus.SUCCEEDED, SlotStatus.NO_NEW_RUN),
    )
    return mornings.filter(issuable(), ~Exists(later), status=SlotStatus.FAILED).exclude(
        last_error__in=LAYOUT_REFUSALS
    )
