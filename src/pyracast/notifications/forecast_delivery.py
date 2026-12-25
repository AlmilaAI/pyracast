"""What turning a plant's forecasts on again does to its emails (regions/delivery.py)."""

from datetime import datetime
from zoneinfo import ZoneInfo

from pyracast.local_time import local_day_bounds
from pyracast.notifications.models import ReminderSchedule
from pyracast.notifications.regular_plan import plan_regular
from pyracast.notifications.scheduler import missing_slots, slot_recipients
from pyracast.regions.delivery import delivery_is_on
from pyracast.regions.models import Region


def resume_delivery(region: Region, now: datetime) -> bool:
    """Whether the locked plant's forecasts were off. The emails of the days without delivery are
    then neither due nor missing."""
    was_off = not delivery_is_on(region, now)
    region.delivery_ends_at = None
    region.save(update_fields=["delivery_ends_at"])
    if was_off:
        today = now.astimezone(ZoneInfo(region.timezone)).date()
        midnight = local_day_bounds(today, region.timezone)[0]
        ReminderSchedule.objects.filter(region=region, effective_from__lt=midnight).update(
            effective_from=midnight
        )
    return was_off


def send_todays_email(region: Region, limit: int, now: datetime) -> None:
    """At once when its time is over; otherwise it leaves at its time."""
    schedule = ReminderSchedule.objects.filter(region=region, enabled=True).first()
    if schedule is None:
        return
    schedule.region = region
    if missing_slots(schedule, now):
        plan_regular(schedule, now, now, *slot_recipients(schedule, limit))


def resume_all(now: datetime) -> list[Region]:
    """The plants whose stop is undone, for a restored database: it does not know who came back
    after its dump, and a firm that pays must not stay without emails."""
    stopped = list(
        Region.objects.select_for_update(of=("self",))
        .filter(delivery_ends_at__isnull=False)
        .select_related("tenant")
        .order_by("pk")
    )
    for region in stopped:
        resume_delivery(region, now)
    return stopped
