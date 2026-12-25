from collections.abc import Mapping
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from django.db.models import Q

from pyracast.local_time import local_day_bounds
from pyracast.method_forecasts.assemble import morning_day_over
from pyracast.method_forecasts.issued_days import forward_identity
from pyracast.method_forecasts.models import MethodSlotJob, SlotStatus
from pyracast.method_forecasts.slots import WAITING, plant_morning_to_open
from pyracast.notifications.models import (
    NotificationDelivery,
    NotificationDeliveryError,
    NotificationDeliveryStatus,
    ReminderSchedule,
)
from pyracast.notifications.send_window import (
    last_safe_dispatch_at,
    may_wait,
    update_windows,
    wait_cutoff,
)
from pyracast.plants.issue_choice import Chosen, current_forward_days
from pyracast.plants.issued_forecasts import Issued, issued_days
from pyracast.plants.method_outlook import has_settled_forecast, provisional_record_days
from pyracast.regions.review import update_start
from pyracast.update_clock import morning_of

_ENDED_UNSENT = Q(
    status__in=(
        NotificationDeliveryStatus.SKIPPED,
        NotificationDeliveryStatus.CANCELLED,
        NotificationDeliveryStatus.FAILED,
    )
) & ~Q(last_error=NotificationDeliveryError.RESTORED)


def regular_deliveries(
    schedule: ReminderSchedule, slots: list[datetime], now: datetime
) -> dict[datetime, int]:
    """By slot, the regular email that answers its local day whatever time it was due at: the
    slot's own, one that went or may still go out, and on a day already over any at all."""
    timezone = schedule.region.timezone
    zone = ZoneInfo(timezone)
    by_day = {slot.astimezone(zone).date(): slot for slot in slots}
    today = local_day_bounds(now.astimezone(zone).date(), timezone)[0]
    rows = NotificationDelivery.objects.filter(
        Q(scheduled_for__in=slots) | ~_ENDED_UNSENT | Q(scheduled_for__lt=today),
        schedule=schedule,
        gate="",
        scheduled_for__gte=local_day_bounds(min(by_day), timezone)[0],
        scheduled_for__lt=local_day_bounds(max(by_day), timezone)[1],
    ).values_list("scheduled_for", "pk")
    return {
        slot: pk
        for scheduled_for, pk in rows
        if (slot := by_day.get(scheduled_for.astimezone(zone).date())) is not None
    }


def slot_days(delivery: NotificationDelivery) -> tuple[date, date]:
    if delivery.target_date is not None:
        return delivery.target_date - timedelta(days=1), delivery.target_date
    today = delivery.scheduled_for.astimezone(ZoneInfo(delivery.schedule.region.timezone)).date()
    return today, today + timedelta(days=1)


def later_mail_by(delivery: NotificationDelivery, moment: datetime) -> datetime | None:
    """By when an updated forecast may still follow a regular email that leaves at `moment`."""
    if delivery.is_update:
        return None
    window = update_windows(delivery.schedule, slot_days(delivery)[1])[-1]
    return window.cutoff_at if moment < last_safe_dispatch_at(window) else None


def carries_until(delivery: NotificationDelivery) -> datetime | None:
    """The last forecast round that the email may carry: a regular one keeps to those begun by the
    time it was due, however late it leaves; an updated one takes the newest."""
    return None if delivery.is_update else delivery.scheduled_for


def days_to_carry(
    delivery: NotificationDelivery, plant_id: int, moment: datetime
) -> dict[date, Chosen]:
    today, tomorrow = slot_days(delivery)
    return current_forward_days(
        plant_id, today, tomorrow, known_by=moment, reference_until=carries_until(delivery)
    )


def _provisional(chosen: Chosen) -> bool:
    return (
        chosen.issue is not None
        and provisional_record_days(chosen.issue, chosen.version) is not None
    )


def published_days(
    delivery: NotificationDelivery, plant_id: int, moment: datetime
) -> dict[date, Chosen]:
    """What an email composed at `moment` selects: no provisional day, which only the page
    shows."""
    return without_provisional(days_to_carry(delivery, plant_id, moment))


def without_provisional(days: Mapping[date, Chosen]) -> dict[date, Chosen]:
    return {day: chosen for day, chosen in days.items() if not _provisional(chosen)}


def record_too_short(delivery: NotificationDelivery, plant_id: int, moment: datetime) -> bool:
    """The email starts with the plant's first settled forecast: until then it would say every
    morning that there is none."""
    tomorrow = days_to_carry(delivery, plant_id, moment).get(slot_days(delivery)[1])
    return holds_first_email(tomorrow, plant_id, moment, reference_until=carries_until(delivery))


def holds_first_email(
    tomorrow: Chosen | None,
    plant_id: int,
    moment: datetime,
    *,
    reference_until: datetime | None = None,
) -> bool:
    if tomorrow is None or tomorrow.issue is None:
        return not has_settled_forecast(plant_id, moment, reference_until=reference_until)
    return _provisional(tomorrow)


def upcoming_slot_issues(
    plant_id: int, day: date, slot: datetime, now: datetime
) -> dict[date, Issued]:
    days = issued_days(plant_id, day, day + timedelta(days=1), known_by=now, reference_until=slot)
    return {
        target: issued
        for target, issued in days.items()
        if forward_identity(plant_id, target, now, reference_until=slot) is not None
    }


def update_slot(delivery: NotificationDelivery, moment: datetime) -> datetime | None:
    start = update_start(delivery.schedule.region)
    reference = morning_of(moment)
    return reference if start is not None and reference >= start else None


def method_waiting(delivery: NotificationDelivery, plant_id: int, now: datetime) -> bool:
    """Reads rows only: a wait never starts a job or a weather request."""
    reference = update_slot(delivery, now) if may_wait(delivery, now) else None
    if reference is None or morning_day_over(reference, delivery.schedule.region.timezone, now):
        return False
    job = MethodSlotJob.objects.filter(plant_id=plant_id, slot_at=reference).first()
    if job is None:
        return plant_morning_to_open(plant_id, now) == reference
    if job.status == SlotStatus.RUNNING:
        return True
    if job.status not in WAITING:
        return False
    published = days_to_carry(delivery, plant_id, now).get(slot_days(delivery)[1])
    issued_this_morning = (
        published is not None
        and published.issue is not None
        and published.issue.reference_at >= reference
    )
    if issued_this_morning:
        # What is left is a look for late weather, which holds no daily email.
        return delivery.is_update and job.available_at <= now
    return _due_in_time(job, delivery)


def _due_in_time(job: MethodSlotJob, delivery: NotificationDelivery) -> bool:
    due = job.available_at
    return (
        due < delivery.preparation_deadline
        and due < wait_cutoff(delivery)
        and not morning_day_over(job.slot_at, delivery.schedule.region.timezone, due)
    )


def edition(delivery: NotificationDelivery) -> str | None:
    """The clock that tells an updated forecast from the day's regular email."""
    if not delivery.is_update:
        return None
    zone = ZoneInfo(delivery.schedule.region.timezone)
    return delivery.scheduled_for.astimezone(zone).strftime("%H:%M")
