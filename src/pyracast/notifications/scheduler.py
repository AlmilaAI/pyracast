import logging
from datetime import date, datetime, timedelta
from functools import partial
from itertools import chain
from zoneinfo import ZoneInfo

from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Max, Q

from pyracast.accounts.models import Tenant
from pyracast.background.failures import BACK_OFF, Deferrals, isolate
from pyracast.forecasts.models import RestoreHold
from pyracast.irradiance import local_day_bounds
from pyracast.notifications.eligibility import region_can_notify, revision_can_notify
from pyracast.notifications.models import (
    NotificationDelivery,
    NotificationDeliveryError,
    NotificationDeliveryStatus,
    ReminderSchedule,
)
from pyracast.notifications.operations import recipient_limit, recipient_refusal
from pyracast.notifications.recipients import effective_recipients, freeze_recipients
from pyracast.notifications.send_window import PREPARATION_GRACE, regular_slot, slot_closed
from pyracast.notifications.update_schedule import enqueue_updates
from pyracast.regions.models import Region, active_region, approved_at_current_revision

logger = logging.getLogger(__name__)
_deferrals = Deferrals(BACK_OFF)
_ENDED_UNSENT = (
    NotificationDeliveryStatus.SKIPPED,
    NotificationDeliveryStatus.CANCELLED,
    NotificationDeliveryStatus.FAILED,
)


def enqueue_due(now: datetime) -> list[int]:
    if now.tzinfo is None:
        raise ValidationError("An aware timestamp is required.")
    cutoff = restored_cutoff()
    schedules = list(
        ReminderSchedule.objects.filter(
            active_region("region__"),
            approved_at_current_revision("region__"),
            enabled=True,
        )
        .exclude(pk__in=_deferrals.active(now))
        .select_related("region")
        .order_by("pk")
    )
    batches = isolate(
        schedules,
        partial(_enqueue_schedule, now=now, cutoff=cutoff),
        logger=logger,
        event="notification_schedule_failed",
        name=lambda schedule: f"schedule:{schedule.pk}",
        back_off=lambda schedule: _deferrals.defer(schedule.pk, now),
    )
    return [*chain.from_iterable(batches), *enqueue_updates(schedules, now, cutoff)]


def restored_cutoff() -> datetime | None:
    """Slots at or before this were due while an older database served, before it was restored,
    and may have gone out then: they are recorded, never sent."""
    cutoff: datetime | None = RestoreHold.objects.aggregate(cutoff=Max("suppress_through"))[
        "cutoff"
    ]
    return cutoff


def slot_recipients(schedule: ReminderSchedule, limit: int) -> tuple[list[str], str]:
    recipients = effective_recipients(schedule)
    return recipients, recipient_refusal(recipients, limit)


def due_slots(schedule: ReminderSchedule, now: datetime) -> list[datetime]:
    """The schedule's slots of local yesterday and today up to now."""
    region = schedule.region
    revision = region.approved_revision
    approved_at = region.approved_at
    if revision is None or approved_at is None or not region_can_notify(region, revision):
        return []
    today = now.astimezone(ZoneInfo(region.timezone)).date()
    opens = max(schedule.effective_from, approved_at)
    return [
        slot
        for day in (today - timedelta(days=1), today)
        if opens <= (slot := regular_slot(day, region.timezone)) <= now
    ]


def _regular_deliveries(schedule: ReminderSchedule, slots: list[datetime]) -> dict[date, int]:
    """By local day, the slot's own delivery or any regular one of that day not ended unsent:
    a day gets one regular email, whatever time it was due at."""
    timezone = schedule.region.timezone
    zone = ZoneInfo(timezone)
    days = [slot.astimezone(zone).date() for slot in slots]
    rows = NotificationDelivery.objects.filter(
        Q(scheduled_for__in=slots) | ~Q(status__in=_ENDED_UNSENT),
        schedule=schedule,
        gate="",
        scheduled_for__gte=local_day_bounds(min(days), timezone)[0],
        scheduled_for__lt=local_day_bounds(max(days), timezone)[1],
    )
    return {
        scheduled_for.astimezone(zone).date(): pk
        for scheduled_for, pk in rows.values_list("scheduled_for", "pk")
    }


def _enqueue_schedule(
    schedule: ReminderSchedule, now: datetime, cutoff: datetime | None = None
) -> list[int]:
    slots = due_slots(schedule, now)
    revision = schedule.region.approved_revision
    if not slots or revision is None:
        return []
    existing = _regular_deliveries(schedule, slots)
    zone = ZoneInfo(schedule.region.timezone)
    ids: list[int] = []
    for slot in slots:
        delivery_id = existing.get(slot.astimezone(zone).date()) or _create_slot(
            schedule, revision, slot, now, cutoff
        )
        if delivery_id is not None:
            ids.append(delivery_id)
    return ids


def _create_slot(
    schedule: ReminderSchedule,
    revision: int,
    slot: datetime,
    now: datetime,
    cutoff: datetime | None = None,
) -> int | None:
    with transaction.atomic():
        Tenant.objects.select_for_update().get(pk=schedule.region.tenant_id)
        limit = recipient_limit(lock=True)
        region = Region.objects.select_for_update().filter(pk=schedule.region_id).first()
        current = ReminderSchedule.objects.filter(pk=schedule.pk).first()
        if (
            region is None
            or current is None
            or not revision_can_notify(region.pk, revision)
            or region.approved_at is None
            or region.approved_at > slot
            or not current.enabled
            or current.effective_from > slot
        ):
            return None
        current.region = region
        if existing := _regular_deliveries(current, [slot]):
            return next(iter(existing.values()))
        if cutoff is not None and slot <= cutoff:
            return _record_restored(current, revision, slot, now)
        recipients, reason = slot_recipients(current, limit)
        closed = slot_closed(slot, region.timezone, now)
        if reason:
            logger.info("notification_slot_skipped schedule_id=%s reason=%s", current.pk, reason)
        delivery = NotificationDelivery.objects.create(
            schedule=current,
            scheduled_for=slot,
            language=current.language,
            region_revision=revision,
            preparation_deadline=slot + PREPARATION_GRACE,
            available_at=now,
            status=NotificationDeliveryStatus.SKIPPED
            if reason or closed
            else NotificationDeliveryStatus.PENDING,
            last_error=reason or (NotificationDeliveryError.MISSED_SCHEDULE if closed else ""),
        )
        if not reason:
            freeze_recipients(delivery, recipients)
        return delivery.pk


def _record_restored(
    schedule: ReminderSchedule, revision: int, slot: datetime, now: datetime
) -> int:
    return NotificationDelivery.objects.create(
        schedule=schedule,
        scheduled_for=slot,
        language=schedule.language,
        region_revision=revision,
        preparation_deadline=slot + PREPARATION_GRACE,
        available_at=now,
        status=NotificationDeliveryStatus.SKIPPED,
        last_error=NotificationDeliveryError.RESTORED,
    ).pk
