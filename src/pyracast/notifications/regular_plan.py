from collections.abc import Collection
from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo

from django.db.models import Max
from django.db.models.functions import Coalesce

from pyracast.local_time import local_day_bounds
from pyracast.notifications.delivery_ends import OPEN_STATUSES
from pyracast.notifications.eligibility import region_can_notify
from pyracast.notifications.models import (
    NotificationDelivery,
    NotificationDeliveryError,
    NotificationDeliveryStatus,
    ReminderSchedule,
)
from pyracast.notifications.recipients import freeze_recipients, recipient_keys
from pyracast.notifications.reminder_slot import regular_deliveries
from pyracast.notifications.send_window import regular_deadline, regular_slot, slot_closed
from pyracast.orchestration.models import RestoreHold

DAY = timedelta(days=1)


def _local_slot(schedule: ReminderSchedule, now: datetime, send_time: time) -> datetime:
    timezone = schedule.region.timezone
    return regular_slot(now.astimezone(ZoneInfo(timezone)).date(), timezone, send_time)


def sending_since(schedule: ReminderSchedule, now: datetime) -> datetime | None:
    """From when the schedule's regular emails are due; `None` while it may send none at `now`."""
    region = schedule.region
    if (
        region.approved_revision is None
        or region.approved_at is None
        or not region_can_notify(region, region.approved_revision, now)
    ):
        return None
    return max(schedule.effective_from, region.approved_at)


def due_slots(schedule: ReminderSchedule, now: datetime) -> list[datetime]:
    """The schedule's slots of local yesterday and today up to now."""
    opens = sending_since(schedule, now)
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
    opens = sending_since(schedule, now)
    return (
        opens is not None and opens <= now and _local_slot(schedule, now, schedule.send_time) <= now
    )


def first_slot(schedule: ReminderSchedule, since: datetime) -> datetime:
    """The send time that comes first when the emails start at `since`."""
    slot = _local_slot(schedule, since, schedule.send_time)
    return slot if since <= slot else _local_slot(schedule, since + DAY, schedule.send_time)


def next_slot(
    schedule: ReminderSchedule, now: datetime, *, readers: Collection[str] = ()
) -> datetime:
    """The next regular email that reaches all `readers`: one already planned keeps its list."""
    timezone = schedule.region.timezone
    day = now.astimezone(ZoneInfo(timezone)).date()
    planned = NotificationDelivery.objects.filter(
        schedule=schedule,
        gate="",
        status__in=OPEN_STATUSES,
        scheduled_for__gte=local_day_bounds(day, timezone)[0],
    )
    for key in recipient_keys(readers):
        planned = planned.filter(recipient_rows__key=key, recipient_rows__revoked=False)
    held: datetime | None = planned.values_list("scheduled_for", flat=True).first()
    if held is not None:
        return held
    today = _local_slot(schedule, now, schedule.send_time)
    if now < today and not regular_deliveries(schedule, [today], now):
        return today
    return regular_slot(day + DAY, timezone, schedule.send_time)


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
    opens = sending_since(schedule, now)
    slot = _local_slot(schedule, now, schedule.send_time)
    return (
        opens is not None
        and slot <= now
        and opens <= _local_slot(schedule, now, previous)
        and not regular_deliveries(schedule, [now], now)
    )


def record_restored(schedule: ReminderSchedule, slot: datetime, now: datetime) -> int:
    return NotificationDelivery.objects.create(
        schedule=schedule,
        scheduled_for=slot,
        language=schedule.language,
        region_revision=schedule.region.revision,
        preparation_deadline=regular_deadline(slot),
        available_at=now,
        status=NotificationDeliveryStatus.SKIPPED,
        last_error=NotificationDeliveryError.RESTORED,
    ).pk


def record_possibly_sent(schedule: ReminderSchedule, now: datetime) -> None:
    """Call it before the schedule stops or moves: its due emails may have left an older database
    before the restore, and no later look asks for them. A standing hold has no cutoff yet."""
    cutoff: datetime | None = RestoreHold.objects.aggregate(
        cutoff=Max(Coalesce("suppress_through", "restored_at"))
    )["cutoff"]
    if cutoff is None:
        return
    slots = [slot for slot in due_slots(schedule, now) if slot <= cutoff]
    answered = regular_deliveries(schedule, slots, now) if slots else {}
    for slot in slots:
        if slot not in answered:
            record_restored(schedule, slot, now)
