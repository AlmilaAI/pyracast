from datetime import datetime, timedelta

from pyracast.notifications.models import NotificationDelivery

PREPARATION_GRACE = timedelta(minutes=15)
_MAX_LATENESS = timedelta(hours=2)
_RECHECK = timedelta(seconds=30)


def slot_closed(slot: datetime, moment: datetime) -> bool:
    return moment - slot > _MAX_LATENESS


def delivery_closed(delivery: NotificationDelivery, moment: datetime) -> bool:
    return slot_closed(delivery.scheduled_for, moment)


def next_check(delivery: NotificationDelivery, now: datetime) -> datetime:
    return min(now + _RECHECK, delivery.preparation_deadline)
