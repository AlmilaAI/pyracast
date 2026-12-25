"""What turning a plant's forecasts on again does to its emails (regions/delivery.py)."""

from datetime import datetime

from pyracast.notifications.models import ReminderSchedule
from pyracast.regions.delivery import delivery_is_on
from pyracast.regions.models import Region


def resume_delivery(region: Region, now: datetime) -> None:
    """Call it under the plant's lock. The emails of the time without delivery are then neither
    due nor missing."""
    if not delivery_is_on(region, now):
        ReminderSchedule.objects.filter(region=region, effective_from__lt=now).update(
            effective_from=now
        )
    region.delivery_ends_at = None
    region.save(update_fields=["delivery_ends_at"])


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
