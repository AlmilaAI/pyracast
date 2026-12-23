"""A morning message says that work waits, not which: a queued message can be older than the
arrival of a mailed plant's weather, so the worker serves the plants ranked before it first."""

import time

from django.utils import timezone

from pyracast.hosted_weather.models import MorningOpportunity
from pyracast.regions.customer_order import CustomerRank, plant_rank

from .feed_ranks import point_rank
from .fetching import LAST_REQUEST_START
from .models import MethodSlotJob
from .morning_opportunities import deliver_morning_opportunity
from .runtime import deliver_method_issue
from .scheduler import pending_method_job_ids

SLOTS_TRIED_AHEAD = 5


def _served_ahead(rank: int, started: float) -> bool:
    if rank == CustomerRank.MAILED:
        return False
    for job_id in pending_method_job_ids(timezone.now(), ahead_of=rank, limit=SLOTS_TRIED_AHEAD):
        if deliver_method_issue(job_id, started=started):
            return True
        if time.monotonic() - started >= LAST_REQUEST_START:
            return True
    return False


def deliver_slot_in_turn(job_id: int) -> None:
    started = time.monotonic()
    rank = (
        MethodSlotJob.objects.filter(pk=job_id).values_list(plant_rank("plant"), flat=True).first()
    )
    if rank is not None and not _served_ahead(rank, started):
        deliver_method_issue(job_id, started=started)


def deliver_point_in_turn(opportunity_id: int) -> None:
    started = time.monotonic()
    rank = (
        MorningOpportunity.objects.filter(pk=opportunity_id)
        .values_list(point_rank(MorningOpportunity.objects.all()), flat=True)
        .first()
    )
    if rank is not None and not _served_ahead(rank, started):
        deliver_morning_opportunity(opportunity_id, started=started)
