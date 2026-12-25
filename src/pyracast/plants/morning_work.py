from datetime import UTC, datetime

from django.db import models
from django.db.models import Q
from django.db.models.functions import TruncTime
from django.db.models.lookups import Exact
from django.utils.translation import gettext_lazy

from pyracast.plants.models import Plant, active_plant
from pyracast.regions.models import approved_at_current_revision
from pyracast.update_clock import MORNING_UTC, QUALIFIED_ZONES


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
    SHADOW = "shadow", gettext_lazy("Shadow")


MORNING_PHASES = (SlotPhase.WINDOW, SlotPhase.CATCH_UP)


def morning_phase(path: str = "") -> Q:
    return Q(**{f"{path}phase__in": MORNING_PHASES})


def morning_slot(path: str = "") -> Q:
    """Only the morning's slot job, excluding later rounds on the same day."""
    return Q(Exact(TruncTime(f"{path}slot_at", tzinfo=UTC), MORNING_UTC.replace(tzinfo=None)))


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


def method_work_due(now: datetime, lookahead: datetime) -> bool:
    return Plant.objects.filter(
        issuable_plant(),
        morning_phase("methodslotjob__"),
        morning_slot("methodslotjob__"),
        Q(methodslotjob__status=SlotStatus.RUNNING, methodslotjob__lease_expires_at__gt=now)
        | available_slots(lookahead, "methodslotjob__"),
        region__tenant__is_internal=False,
    ).exists()
