from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from pyracast.forecasts.timing import update_start
from pyracast.method_forecasts.assemble import morning_day_over
from pyracast.method_forecasts.models import MethodSlotJob, SlotStatus
from pyracast.method_forecasts.slots import WAITING, plant_morning_to_open
from pyracast.notifications.models import NotificationDelivery
from pyracast.notifications.send_window import may_wait, wait_cutoff
from pyracast.plants.issue_choice import Chosen, current_forward_days
from pyracast.plants.issued_forecasts import Issued, issued_days
from pyracast.update_clock import morning_of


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
    if job is None:
        return plant_morning_to_open(plant_id, now) == reference
    if job.status == SlotStatus.RUNNING:
        return True
    if job.status not in WAITING:
        return False
    published = published_days(delivery, plant_id, now).get(slot_days(delivery)[1])
    if (
        published is not None
        and published.issue is not None
        and published.issue.reference_at == reference
    ):
        return job.available_at <= now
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
