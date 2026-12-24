from collections.abc import Collection
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from django.db import models

from pyracast.notifications.models import ForecastUpdates, ReminderSchedule, ReminderState
from pyracast.notifications.operations import recipient_limit
from pyracast.notifications.overview import assess, region_files_plan
from pyracast.notifications.recipients import workspace
from pyracast.notifications.regular_plan import next_slot
from pyracast.notifications.send_window import last_safe_dispatch_at, takes_changes
from pyracast.notifications.update_assessment import last_email
from pyracast.plants.models import Plant
from pyracast.plants.plan_source import MARKET_ZONE, MarketGate, gate_window

DAY = timedelta(days=1)
# A changed record is first calculated anew. Later than this before a window's last start the email
# may not make it, and a promise that fails costs the plant more than a telephone call.
TIME_TO_MAIL = timedelta(minutes=5)


class NextEmail(models.TextChoices):
    REGULAR = "regular", "Today's regular email"
    UPDATE = "update", "An update, if the forecast changes enough"
    NONE = "none", "None today"


@dataclass(frozen=True, slots=True)
class ChangeFollowUp:
    """What a person who changed the forecast can count on today."""

    email: NextEmail
    # On the plant's clock; an update leaves by then.
    leaves_at: time | None
    files_plan: bool
    # Updates throughout the day would still bring the change today.
    all_day_reaches: bool = False


def change_follow_up(plant: Plant, days: Collection[date], now: datetime) -> ChangeFollowUp | None:
    """`days` are today and tomorrow, as far as their hours to come change."""
    if not days:
        return None
    files_plan = region_files_plan(plant.region, now)
    nothing = ChangeFollowUp(NextEmail.NONE, None, files_plan)
    schedule = (
        ReminderSchedule.objects.select_related("region").filter(region_id=plant.region_id).first()
    )
    if schedule is None or not _is_sending(schedule):
        return nothing
    zone = ZoneInfo(plant.region.timezone)
    today = now.astimezone(zone).date()
    slot = next_slot(schedule, now).astimezone(zone)
    if slot.date() == today:
        return ChangeFollowUp(NextEmail.REGULAR, slot.time(), files_plan)
    if zone != MARKET_ZONE or last_email(schedule, today + DAY, now) is None:
        return nothing
    if leaves_at := _last_update_time(schedule.updates, days, today, now):
        return ChangeFollowUp(NextEmail.UPDATE, leaves_at, files_plan)
    all_day = _last_update_time(ForecastUpdates.DAY, days, today, now)
    return ChangeFollowUp(
        NextEmail.NONE, None, files_plan, all_day_reaches=files_plan and all_day is not None
    )


def _is_sending(schedule: ReminderSchedule) -> bool:
    (assessment,) = assess([schedule], workspace(schedule.region.tenant_id), recipient_limit())
    return assessment.state == ReminderState.SENDING


def _last_update_time(
    updates: str, days: Collection[date], today: date, now: datetime
) -> time | None:
    if updates != ForecastUpdates.DAY and today + DAY not in days:
        return None
    windows = (
        gate_window(gate, today + DAY) for gate in MarketGate if takes_changes(updates, gate)
    )
    return next(
        (
            window.cutoff_at.astimezone(MARKET_ZONE).time()
            for window in windows
            if now + TIME_TO_MAIL <= last_safe_dispatch_at(window)
        ),
        None,
    )
