from datetime import datetime

from django.db import models
from django.db.models import Q
from django.utils.translation import gettext_lazy

from pyracast.background.deadlines import LEASE
from pyracast.plants.models import Plant, active_plant
from pyracast.plants.present_version import at_the_morning
from pyracast.regions.models import approved_at_current_revision
from pyracast.update_clock import (
    ONE_REFERENCE_FROM,
    QUALIFIED_ZONES,
    in_morning_protection,
    morning_of,
    rounds_rest,
)


class SlotStatus(models.TextChoices):
    PENDING = "pending", "Pending"
    RUNNING = "running", "Running"
    RETRY = "retry", "Retry"
    SUCCEEDED = "succeeded", "Succeeded"
    NO_NEW_RUN = "no_new_run", gettext_lazy("No new run")
    FAILED = "failed", "Failed"
    STALE = "stale", "Stale"


class SlotPhase(models.TextChoices):
    WINDOW = "window", "Window"
    CATCH_UP = "catch_up", "Catch-up"
    SHADOW = "shadow", gettext_lazy("Shadow")  # Historical jobs still carry this phase.


MORNING_PHASES = (SlotPhase.WINDOW, SlotPhase.CATCH_UP)


def morning_phase(path: str = "") -> Q:
    return Q(**{f"{path}phase__in": MORNING_PHASES})


def at_a_refresh_slot(path: str = "") -> Q:
    return Q(**{f"{path}slot_at__gte": ONE_REFERENCE_FROM}) & ~at_the_morning(f"{path}slot_at")


def live_slot(at: datetime, path: str = "") -> Q:
    if rounds_rest(at, LEASE):
        return ~at_a_refresh_slot(path)
    return ~at_a_refresh_slot(path) | Q(**{f"{path}slot_at__gte": morning_of(at)})


def issuable_plant(path: str = "") -> Q:
    return (
        active_plant(path)
        & approved_at_current_revision(f"{path}region__")
        & Q(**{f"{path}region__timezone__in": QUALIFIED_ZONES})
    )


def available_slots(at: datetime, path: str = "") -> Q:
    pending = Q(**{f"{path}status__in": (SlotStatus.PENDING, SlotStatus.RETRY)})
    expired = Q(**{f"{path}status": SlotStatus.RUNNING, f"{path}lease_expires_at__lte": at})
    return (pending | expired) & Q(**{f"{path}available_at__lte": at})


def customers_await_morning(now: datetime) -> bool:
    """Whether a customer's plant waits for the morning's own forecast, also between two tries:
    its mail goes before every newer forecast. One in trouble holds back the others' newer weather
    no longer than the morning's protection; from then on its tries only go first in the queue."""
    return (
        in_morning_protection(now)
        and Plant.objects.filter(
            issuable_plant(),
            morning_phase("methodslotjob__"),
            methodslotjob__slot_at=morning_of(now),
            methodslotjob__status__in=(SlotStatus.PENDING, SlotStatus.RETRY, SlotStatus.RUNNING),
            region__tenant__is_internal=False,
        ).exists()
    )


def method_work_due(now: datetime, lookahead: datetime) -> bool:
    due = available_slots(lookahead, "methodslotjob__") & (
        live_slot(now, "methodslotjob__") | live_slot(lookahead, "methodslotjob__")
    )
    return Plant.objects.filter(
        issuable_plant(),
        morning_phase("methodslotjob__"),
        Q(methodslotjob__status=SlotStatus.RUNNING, methodslotjob__lease_expires_at__gt=now) | due,
        region__tenant__is_internal=False,
    ).exists()
