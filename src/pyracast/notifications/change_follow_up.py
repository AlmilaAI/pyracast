from dataclasses import dataclass
from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo

from django.db import models

from pyracast.local_time import local_day_bounds
from pyracast.method_forecasts.forecast_update_impact import ChangeAhead
from pyracast.method_forecasts.issued_days import day_without_figures
from pyracast.notifications.delivery_ends import last_told_of_today
from pyracast.notifications.models import ForecastUpdates, ReminderSchedule, ReminderState
from pyracast.notifications.operations import recipient_limit
from pyracast.notifications.overview import assess, region_files_plan
from pyracast.notifications.recipients import workspace
from pyracast.notifications.regular_plan import next_slot
from pyracast.notifications.reminder_slot import holds_first_email
from pyracast.notifications.send_window import (
    last_safe_dispatch_at,
    takes_changes,
    update_due_at,
)
from pyracast.notifications.update_assessment import (
    first_tradable_hour,
    last_email,
    whole_hour_from,
)
from pyracast.plants.models import Plant
from pyracast.plants.plan_source import MARKET_ZONE, GateWindow, MarketGate, gate_window
from pyracast.regions.delivery import delivery_is_on

DAY = timedelta(days=1)
# A changed record is first calculated anew. Later than this before a window's last start the email
# may not make it, and a promise that fails costs the plant more than a telephone call.
TIME_TO_MAIL = timedelta(minutes=5)
# A plan can be corrected until half an hour before its hour: docs/MARKET.md.
PLAN_LEAD = timedelta(minutes=30)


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
    # Some changed hours can still be corrected now, but not once the email is there.
    misses_open_hours: bool = False


def change_follow_up(
    plant: Plant, change: ChangeAhead | None, now: datetime
) -> ChangeFollowUp | None:
    if change is None or not delivery_is_on(plant.region, now):
        return None
    files_plan = region_files_plan(plant.region, now)
    nothing = ChangeFollowUp(NextEmail.NONE, None, files_plan)
    schedule = (
        ReminderSchedule.objects.select_related("region").filter(region_id=plant.region_id).first()
    )
    if schedule is None or not _is_sending(schedule, now):
        return nothing
    zone = ZoneInfo(plant.region.timezone)
    slot = next_slot(schedule, now).astimezone(zone)
    if now < slot and slot.date() == now.astimezone(zone).date():
        if _waits_for_the_first_forecast(plant, now):
            return nothing
        return ChangeFollowUp(
            NextEmail.REGULAR,
            slot.time(),
            files_plan,
            misses_open_hours=files_plan and _misses_open_hours(change, now, slot),
        )
    if zone != MARKET_ZONE or change.figures is None:
        return nothing
    figures_until = change.figures[1]
    if window := _update_window(schedule, schedule.updates, figures_until, now):
        return ChangeFollowUp(
            NextEmail.UPDATE,
            window.cutoff_at.astimezone(MARKET_ZONE).time(),
            files_plan,
            misses_open_hours=files_plan
            and _misses_open_hours(change, now, update_due_at(window, now)),
        )
    all_day = _update_window(schedule, ForecastUpdates.DAY, figures_until, now)
    return ChangeFollowUp(
        NextEmail.NONE, None, files_plan, all_day_reaches=files_plan and all_day is not None
    )


def _is_sending(schedule: ReminderSchedule, now: datetime) -> bool:
    members = workspace(schedule.region.tenant_id)
    (assessment,) = assess([schedule], members, recipient_limit(), now)
    return assessment.state == ReminderState.SENDING


def _waits_for_the_first_forecast(plant: Plant, now: datetime) -> bool:
    tomorrow = now.astimezone(ZoneInfo(plant.region.timezone)).date() + DAY
    return holds_first_email(day_without_figures(plant.pk, tomorrow, now), plant.pk, now)


def _misses_open_hours(change: ChangeAhead, now: datetime, leaves_at: datetime) -> bool:
    if change.figures is None:
        return False
    first, last = change.figures
    still_open = max(first, whole_hour_from(now + PLAN_LEAD))
    return still_open < min(last, first_tradable_hour(leaves_at + TIME_TO_MAIL))


def _update_window(
    schedule: ReminderSchedule, updates: str, figures_until: datetime, now: datetime
) -> GateWindow | None:
    """The window of the update: one of tomorrow, or of today's hours that can still be traded
    once it leaves, which only updates throughout the day carry."""
    today = now.astimezone(MARKET_ZONE).date()
    window = next(
        (
            window
            for gate in MarketGate
            if takes_changes(updates, gate)
            and now + TIME_TO_MAIL
            <= last_safe_dispatch_at(window := gate_window(gate, today + DAY))
        ),
        None,
    )
    email = last_email(schedule, today + DAY, now)
    if window is None or email is None:
        return None
    if figures_until <= local_day_bounds(today, MARKET_ZONE.key)[1] and (
        updates != ForecastUpdates.DAY
        or last_told_of_today(email) is None
        or figures_until <= first_tradable_hour(update_due_at(window, now) + TIME_TO_MAIL)
    ):
        return None
    return window
