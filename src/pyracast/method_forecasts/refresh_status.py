from datetime import date, datetime

from pyracast.plants.models import Plant
from pyracast.update_clock import bid_sale_quiet_start

from .models import SlotStatus
from .refresh import DAY, SOURCES
from .refresh_reads import refresh_plans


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
    plan = refresh_plans(morning, now, [plant.pk]).get(plant.pk)
    if plan and (change := plan.days.get(target_date)) and not change.reason:
        if plan.tried.get(change.digest) == SlotStatus.FAILED:
            return "failed"
        if plan.active and target_date in plan.pending:
            return "calculating"
    return "none"
