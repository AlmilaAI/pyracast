from datetime import UTC, date, datetime

from django.db import models
from django.db.models import Q
from django.db.models.functions import TruncTime
from django.db.models.lookups import GreaterThanOrEqual, LessThanOrEqual
from django.utils.translation import gettext_lazy

from pyracast.background.deadlines import LEASE
from pyracast.plants.models import Plant, active_plant
from pyracast.regions.models import approved_at_current_revision
from pyracast.update_clock import (
    BID_RECOVERY_END_UTC,
    MORNING_UTC,
    ONE_REFERENCE_FROM,
    QUALIFIED_ZONES,
    ROUND_PROTECT_AFTER,
    bid_finish_end,
    in_bid_closing_quiet,
    in_morning_protection,
    morning_of,
)

_BID_EARLIEST_UTC = (
    (datetime.combine(date(2000, 1, 1), MORNING_UTC) + ROUND_PROTECT_AFTER)
    .time()
    .replace(tzinfo=None)
)
_BID_LATEST_UTC = BID_RECOVERY_END_UTC.replace(tzinfo=None)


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


def at_a_bid_slot(path: str = "") -> Q:
    """Slot timestamps belonging to a pre-bid round (06:20-11:40 UTC from ONE_REFERENCE_FROM)."""
    slot_time = TruncTime(f"{path}slot_at", tzinfo=UTC)
    return (
        Q(**{f"{path}slot_at__gte": ONE_REFERENCE_FROM})
        & Q(GreaterThanOrEqual(slot_time, _BID_EARLIEST_UTC))
        & Q(LessThanOrEqual(slot_time, _BID_LATEST_UTC))
    )


def live_slot(at: datetime, path: str = "") -> Q:
    """Every non-bid slot, plus today's pre-bid slots while they may still run."""
    morning = morning_of(at)
    if (
        in_morning_protection(at, LEASE)
        or in_bid_closing_quiet(at, LEASE)
        or at >= bid_finish_end(morning)
    ):
        return ~at_a_bid_slot(path)
    return ~at_a_bid_slot(path) | Q(**{f"{path}slot_at__gte": morning})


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
    due = available_slots(lookahead, "methodslotjob__") & (
        live_slot(now, "methodslotjob__") | live_slot(lookahead, "methodslotjob__")
    )
    return Plant.objects.filter(
        issuable_plant(),
        morning_phase("methodslotjob__"),
        Q(methodslotjob__status=SlotStatus.RUNNING, methodslotjob__lease_expires_at__gt=now) | due,
        region__tenant__is_internal=False,
    ).exists()
