from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

from django.db.models import Q

from pyracast.forecasts.timing import update_start
from pyracast.irradiance import local_day_bounds
from pyracast.local_time import local_slot
from pyracast.method_forecasts.assemble import morning_day_over
from pyracast.method_forecasts.models import MethodSlotJob, SlotPhase, SlotStatus
from pyracast.method_forecasts.slots import plant_morning_to_open
from pyracast.notifications.models import NotificationDelivery, NotificationDeliveryStatus
from pyracast.notifications.send_window import is_late, may_wait, wait_cutoff
from pyracast.plants.issue_choice import Chosen, current_forward_days
from pyracast.plants.issued_forecasts import Issued, issued_days
from pyracast.update_clock import grid_passed, morning_of

_UNSENT = (
    NotificationDeliveryStatus.SKIPPED,
    NotificationDeliveryStatus.CANCELLED,
    NotificationDeliveryStatus.FAILED,
)


def slot_days(delivery: NotificationDelivery) -> tuple[date, date]:
    if delivery.target_date is not None:
        return delivery.target_date - timedelta(days=1), delivery.target_date
    today = delivery.scheduled_for.astimezone(ZoneInfo(delivery.schedule.region.timezone)).date()
    return today, today + timedelta(days=1)


def published_days(
    delivery: NotificationDelivery, plant_id: int, moment: datetime
) -> dict[date, Chosen]:
    """What an email composed at `moment` selects: nothing issued or labelled after it."""
    today, tomorrow = slot_days(delivery)
    return current_forward_days(plant_id, today, tomorrow, known_by=moment, slot_until=moment)


def upcoming_slot_issues(
    plant_id: int, day: date, slot: datetime, now: datetime
) -> dict[date, Issued]:
    return issued_days(plant_id, day, day + timedelta(days=1), known_by=now, slot_until=slot)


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
    if is_late(delivery):
        return _late_row_waits(delivery, plant_id, reference, job, now)
    return _on_time_row_waits(delivery, reference, job, now)


def _on_time_row_waits(
    delivery: NotificationDelivery, reference: datetime, job: MethodSlotJob | None, now: datetime
) -> bool:
    if job is None:
        return reference == delivery.scheduled_for
    if job.phase != SlotPhase.WINDOW and not grid_passed(job.slot_at, now):
        return False
    return job.status in (SlotStatus.PENDING, SlotStatus.RUNNING) or (
        job.status == SlotStatus.RETRY and job.available_at < delivery.preparation_deadline
    )


def _late_row_waits(
    delivery: NotificationDelivery,
    plant_id: int,
    reference: datetime,
    job: MethodSlotJob | None,
    now: datetime,
) -> bool:
    published = published_days(delivery, plant_id, now).get(slot_days(delivery)[1])
    if (
        published is not None
        and published.issue is not None
        and published.issue.reference_at == reference
    ):
        return False
    if job is None:
        return plant_morning_to_open(plant_id, now) == reference
    return job.status == SlotStatus.RUNNING or (
        job.status in (SlotStatus.PENDING, SlotStatus.RETRY) and _due_in_time(job, delivery)
    )


def _due_in_time(job: MethodSlotJob, delivery: NotificationDelivery) -> bool:
    due = job.available_at
    return (
        due < delivery.preparation_deadline
        and due < wait_cutoff(delivery)
        and not morning_day_over(job.slot_at, delivery.schedule.region.timezone, due)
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
    if delivery.is_update:
        return local.strftime("%H:%M")
    start, end = local_day_bounds(local.date(), schedule.region.timezone)
    created = NotificationDelivery.objects.filter(
        Q(gate="")
        | Q(
            status__in=(
                NotificationDeliveryStatus.SENT,
                NotificationDeliveryStatus.UNCERTAIN,
                NotificationDeliveryStatus.SENDING,
            )
        ),
        schedule=schedule,
        scheduled_for__gte=start,
        scheduled_for__lt=end,
    ).exclude(status__in=_UNSENT)
    slots = {slot.astimezone(UTC) for slot in created.values_list("scheduled_for", flat=True)}
    slots.add(delivery.scheduled_for.astimezone(UTC))
    slots.update(
        slot
        for clock in schedule.times
        if (slot := local_slot(local.date(), clock, zone)) is not None and slot >= opens
    )
    return local.strftime("%H:%M") if len(slots) > 1 else None
