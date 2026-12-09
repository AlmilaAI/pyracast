from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from pyracast.background.deadlines import HEARTBEAT_LAG
from pyracast.irradiance import local_day_bounds
from pyracast.notifications.models import NotificationDelivery

PREPARATION_GRACE = timedelta(minutes=15)
_RECHECK = timedelta(seconds=30)


def _window_end(slot: datetime, timezone: str) -> datetime:
    """The end of the slot's local day: its "Today" and "Tomorrow" are wrong after it."""
    return local_day_bounds(slot.astimezone(ZoneInfo(timezone)).date(), timezone)[1]


def _delivery_window_end(delivery: NotificationDelivery) -> datetime:
    return _window_end(delivery.scheduled_for, delivery.schedule.region.timezone)


def slot_closed(slot: datetime, timezone: str, moment: datetime) -> bool:
    return moment >= _window_end(slot, timezone)


def delivery_closed(delivery: NotificationDelivery, moment: datetime) -> bool:
    return moment >= _delivery_window_end(delivery)


def is_late(delivery: NotificationDelivery) -> bool:
    """Its first late handling moved the deadline; it is never moved again."""
    return delivery.preparation_deadline > delivery.scheduled_for + PREPARATION_GRACE


def overdue(delivery: NotificationDelivery, moment: datetime) -> bool:
    return moment - delivery.preparation_deadline > HEARTBEAT_LAG


def next_check(delivery: NotificationDelivery, now: datetime) -> datetime:
    return min(now + _RECHECK, delivery.preparation_deadline)


def wait_cutoff(delivery: NotificationDelivery) -> datetime:
    # The dispatcher hands a deferred row back up to HEARTBEAT_LAG after its next check.
    return _delivery_window_end(delivery) - HEARTBEAT_LAG


def may_wait(delivery: NotificationDelivery, now: datetime) -> bool:
    return now < delivery.preparation_deadline and next_check(delivery, now) < wait_cutoff(delivery)
