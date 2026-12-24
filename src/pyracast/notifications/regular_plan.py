from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo

from pyracast.notifications.eligibility import region_can_notify
from pyracast.notifications.models import (
    NotificationDelivery,
    NotificationDeliveryError,
    NotificationDeliveryStatus,
    ReminderSchedule,
)
from pyracast.notifications.recipients import freeze_recipients
from pyracast.notifications.reminder_slot import regular_deliveries
from pyracast.notifications.send_window import regular_deadline, regular_slot, slot_closed

DAY = timedelta(days=1)


def _local_slot(schedule: ReminderSchedule, now: datetime, send_time: time) -> datetime:
    timezone = schedule.region.timezone
    return regular_slot(now.astimezone(ZoneInfo(timezone)).date(), timezone, send_time)


def sending_since(schedule: ReminderSchedule) -> datetime | None:
    """From when the schedule's regular emails are due; `None` while it may send none."""
    region = schedule.region
    if (
        region.approved_revision is None
        or region.approved_at is None
        or not region_can_notify(region, region.approved_revision)
    ):
        return None
    return max(schedule.effective_from, region.approved_at)


def due_slots(schedule: ReminderSchedule, now: datetime) -> list[datetime]:
    """The schedule's slots of local yesterday and today up to now."""
    opens = sending_since(schedule)
    if opens is None:
        return []
    timezone = schedule.region.timezone
    today = now.astimezone(ZoneInfo(timezone)).date()
    return [
        slot
        for day in (today - DAY, today)
        if opens <= (slot := regular_slot(day, timezone, schedule.send_time)) <= now
    ]


def time_is_over(schedule: ReminderSchedule, now: datetime) -> bool:
    return _local_slot(schedule, now, schedule.send_time) <= now


def next_slot(schedule: ReminderSchedule, now: datetime) -> datetime:
    today = _local_slot(schedule, now, schedule.send_time)
    if now < today and not regular_deliveries(schedule, [today], now):
        return today
    timezone = schedule.region.timezone
    tomorrow = now.astimezone(ZoneInfo(timezone)).date() + DAY
    return regular_slot(tomorrow, timezone, schedule.send_time)


def plan_regular(
    schedule: ReminderSchedule, slot: datetime, now: datetime, recipients: list[str], refusal: str
) -> NotificationDelivery:
    """Call it under the plant's lock, once `regular_deliveries` has no email of that day."""
    closed = slot_closed(slot, schedule.region.timezone, now)
    delivery = NotificationDelivery.objects.create(
        schedule=schedule,
        scheduled_for=slot,
        language=schedule.language,
        region_revision=schedule.region.revision,
        preparation_deadline=regular_deadline(slot),
        available_at=now,
        status=NotificationDeliveryStatus.SKIPPED
        if refusal or closed
        else NotificationDeliveryStatus.PENDING,
        last_error=refusal or (NotificationDeliveryError.MISSED_SCHEDULE if closed else ""),
    )
    if not refusal:
        freeze_recipients(delivery, recipients)
    return delivery


def leaves_at_change(schedule: ReminderSchedule, previous: time, now: datetime) -> bool:
    """Whether today's email was still to come at its `previous` time while its new one is over."""
    opens = sending_since(schedule)
    slot = _local_slot(schedule, now, schedule.send_time)
    return (
        opens is not None
        and slot <= now
        and opens <= _local_slot(schedule, now, previous)
        and not regular_deliveries(schedule, [slot], now)
    )
