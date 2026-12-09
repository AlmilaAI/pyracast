from datetime import UTC, datetime
from zoneinfo import ZoneInfo

from pyracast.forecasts.timing import update_start
from pyracast.irradiance import local_day_bounds
from pyracast.local_time import local_slot
from pyracast.method_forecasts.models import MethodSlotJob, SlotPhase, SlotStatus
from pyracast.notifications.models import NotificationDelivery, NotificationDeliveryStatus
from pyracast.update_clock import grid_passed, morning_of

_UNSENT = (
    NotificationDeliveryStatus.SKIPPED,
    NotificationDeliveryStatus.CANCELLED,
    NotificationDeliveryStatus.FAILED,
)


def update_slot(delivery: NotificationDelivery, moment: datetime) -> datetime | None:
    start = update_start(delivery.schedule.region)
    reference = morning_of(moment)
    return reference if start is not None and reference >= start else None


def method_waiting(delivery: NotificationDelivery, plant_id: int, now: datetime) -> bool:
    deadline = delivery.preparation_deadline
    if now >= deadline:
        return False
    slot = update_slot(delivery, delivery.scheduled_for)
    if slot is None:
        return False
    job = MethodSlotJob.objects.filter(plant_id=plant_id, slot_at=slot).first()
    if job is None:
        return slot == delivery.scheduled_for
    if job.phase != SlotPhase.WINDOW and not grid_passed(job.slot_at, now):
        return False
    return job.status in (SlotStatus.PENDING, SlotStatus.RUNNING) or (
        job.status == SlotStatus.RETRY and job.available_at < deadline
    )


def edition(delivery: NotificationDelivery) -> str | None:
    """The slot's plant-local clock when its day has more than one send: the slots already
    created and not ended unsent, with those the schedule can still create (at or after both
    its effective time and the region's approval, as the scheduler bounds them)."""
    schedule = delivery.schedule
    approved_at = schedule.region.approved_at
    opens = max(schedule.effective_from, approved_at or schedule.effective_from)
    zone = ZoneInfo(schedule.region.timezone)
    local = delivery.scheduled_for.astimezone(zone)
    start, end = local_day_bounds(local.date(), schedule.region.timezone)
    created = NotificationDelivery.objects.filter(
        schedule=schedule, scheduled_for__gte=start, scheduled_for__lt=end
    ).exclude(status__in=_UNSENT)
    slots = {slot.astimezone(UTC) for slot in created.values_list("scheduled_for", flat=True)}
    slots.add(delivery.scheduled_for.astimezone(UTC))
    slots.update(
        slot
        for clock in schedule.times
        if (slot := local_slot(local.date(), clock, zone)) is not None and slot >= opens
    )
    return local.strftime("%H:%M") if len(slots) > 1 else None
