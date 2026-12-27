import logging
from datetime import date, datetime, timedelta

from pyracast.background.failures import limited_read
from pyracast.db import no_query_after
from pyracast.plants.models import Plant
from pyracast.update_clock import bid_sale_quiet_start

from .models import SlotStatus
from .refresh import DAY, SOURCES, refresh_paused
from .refresh_reads import OPEN_STATUSES, jobs, refresh_plans

_READ_LIMIT = timedelta(milliseconds=500)


def bid_round_settled(plant: Plant, target_date: date, morning: datetime, now: datetime) -> bool:
    if (
        now >= bid_sale_quiet_start(morning)
        or target_date != morning.date() + DAY
        or "weathernext" not in SOURCES
    ):
        return True
    plan = refresh_plans(morning, now, [plant.pk]).get(plant.pk)
    if plan and (change := plan.days.get(target_date)):
        return change.bid_settled or (change.bid and change.digest in plan.tried)
    return False


def day_refresh_state(plant: Plant, target_date: date, morning: datetime, now: datetime) -> str:
    if target_date < morning.date():
        return "none"
    return limited_read(
        lambda: _state(plant, target_date, morning, now),
        "none",
        limit=_READ_LIMIT,
        logger=logging.getLogger(__name__),
        event="forecast_refresh_state_unavailable",
        plant_id=plant.pk,
    )


def _state(plant: Plant, target_date: date, morning: datetime, now: datetime) -> str:
    with no_query_after(_READ_LIMIT):
        relevant = jobs(morning).filter(plant=plant, status__in=(*OPEN_STATUSES, SlotStatus.FAILED))
        if not relevant.exists():
            return "none"
        plan = refresh_plans(morning, now, [plant.pk]).get(plant.pk)
    if plan and (change := plan.days.get(target_date)) and not change.reason:
        if plan.tried.get(change.digest) == SlotStatus.FAILED:
            return "failed"
        if plan.active and target_date in plan.pending and not refresh_paused(now):
            return "calculating"
    return "none"
