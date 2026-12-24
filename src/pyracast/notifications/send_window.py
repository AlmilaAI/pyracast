from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from pyracast.background.deadlines import HEARTBEAT_LAG
from pyracast.local_time import local_day_bounds
from pyracast.notifications.models import (
    ForecastUpdates,
    NotificationDelivery,
    ReminderSchedule,
)
from pyracast.plants.plan_source import GateWindow, MarketGate, gate_window

# The longest our own late work may hold the email, and the latest start of its next attempt while
# it can still be out within ten minutes, however many attempts have failed before.
REGULAR_WAIT = timedelta(minutes=6)
REGULAR_REPEAT = timedelta(minutes=8)

QUIET_PERIOD = timedelta(minutes=15)
LAST_SAFE_DISPATCH_LEAD = timedelta(minutes=1)

PREPARATION_GRACE = timedelta(minutes=15)
RECHECK = timedelta(seconds=30)


def regular_slot(day: date, timezone: str, send_time: time) -> datetime:
    return datetime.combine(day, send_time, ZoneInfo(timezone)).astimezone(UTC)


def regular_deadline(slot: datetime) -> datetime:
    return slot + REGULAR_WAIT


def last_safe_dispatch_at(window: GateWindow) -> datetime:
    return window.cutoff_at - LAST_SAFE_DISPATCH_LEAD


def update_windows(schedule: ReminderSchedule, target_date: date) -> list[GateWindow]:
    """The windows in which an updated forecast of `target_date` may leave. The evening's is only
    for a firm that wants updates all day, and to complete an email sent once the plan is due, also
    after the firm moved its send time that evening, which `effective_from` tells."""
    plan = gate_window(MarketGate.PLAN, target_date)
    sent_at = regular_slot(
        target_date - timedelta(days=1), schedule.region.timezone, schedule.send_time
    )
    windows = [gate_window(MarketGate.SALE, target_date), plan]
    late = max(sent_at, schedule.effective_from) >= plan.cutoff_at
    if schedule.updates == ForecastUpdates.DAY or late:
        windows.append(gate_window(MarketGate.DAY, target_date))
    return windows


def takes_changes(updates: str, gate: str) -> bool:
    """Whether a changed forecast may leave in the window; the others only complete an email."""
    return updates == ForecastUpdates.DAY or (
        updates == ForecastUpdates.PLAN and gate != MarketGate.DAY
    )


def update_due_at(window: GateWindow, source_changed_at: datetime) -> datetime:
    return max(
        window.window_start, min(source_changed_at + QUIET_PERIOD, last_safe_dispatch_at(window))
    )


def gate_closed(cutoff_at: datetime, moment: datetime) -> bool:
    return moment > cutoff_at


def can_open_gate_send(window: GateWindow, source_changed_at: datetime, now: datetime) -> bool:
    return update_due_at(window, source_changed_at) >= source_changed_at and not gate_closed(
        window.cutoff_at, now
    )


def _window_end(slot: datetime, timezone: str) -> datetime:
    """The end of the slot's local day: its "Today" and "Tomorrow" are wrong after it."""
    return local_day_bounds(slot.astimezone(ZoneInfo(timezone)).date(), timezone)[1]


def _delivery_window_end(delivery: NotificationDelivery) -> datetime:
    if delivery.target_date is not None:
        return local_day_bounds(
            delivery.target_date - timedelta(days=1), delivery.schedule.region.timezone
        )[1]
    return _window_end(delivery.scheduled_for, delivery.schedule.region.timezone)


def slot_closed(slot: datetime, timezone: str, moment: datetime) -> bool:
    return moment >= _window_end(slot, timezone)


def delivery_closed(delivery: NotificationDelivery, moment: datetime) -> bool:
    return (
        delivery.cutoff_at is not None and gate_closed(delivery.cutoff_at, moment)
    ) or moment >= _delivery_window_end(delivery)


def is_late(delivery: NotificationDelivery) -> bool:
    """Its first late handling moved the deadline; it is never moved again."""
    return not delivery.is_update and delivery.preparation_deadline > regular_deadline(
        delivery.scheduled_for
    )


def overdue(delivery: NotificationDelivery, moment: datetime) -> bool:
    return moment - delivery.preparation_deadline > HEARTBEAT_LAG


def next_check(delivery: NotificationDelivery, now: datetime) -> datetime:
    return min(now + RECHECK, delivery.preparation_deadline)


def wait_cutoff(delivery: NotificationDelivery) -> datetime:
    # The dispatcher hands a deferred row back up to HEARTBEAT_LAG after its next check.
    if delivery.cutoff_at is not None:
        return delivery.cutoff_at - LAST_SAFE_DISPATCH_LEAD
    return _delivery_window_end(delivery) - HEARTBEAT_LAG


def last_start(delivery: NotificationDelivery, now: datetime) -> datetime:
    punctual = delivery.scheduled_for + REGULAR_REPEAT
    return punctual if not delivery.is_update and now < punctual else wait_cutoff(delivery)


def may_wait(delivery: NotificationDelivery, now: datetime) -> bool:
    check = now if delivery.is_update else next_check(delivery, now)
    return now < delivery.preparation_deadline and check < wait_cutoff(delivery)
