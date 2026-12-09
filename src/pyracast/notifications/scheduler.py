import logging
from datetime import datetime, timedelta
from functools import partial
from itertools import chain
from zoneinfo import ZoneInfo

from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Max

from pyracast.accounts.models import Tenant
from pyracast.background.failures import BACK_OFF, Deferrals, isolate
from pyracast.forecasts.models import RestoreHold
from pyracast.local_time import local_slot
from pyracast.notifications.eligibility import revision_can_notify
from pyracast.notifications.models import (
    NotificationDelivery,
    NotificationDeliveryError,
    NotificationDeliveryStatus,
    ReminderSchedule,
)
from pyracast.notifications.operations import recipient_limit, validate_recipient
from pyracast.notifications.recipients import effective_recipients, freeze_recipients
from pyracast.notifications.send_window import PREPARATION_GRACE, slot_closed
from pyracast.regions.models import Region, active_region

logger = logging.getLogger(__name__)
_deferrals = Deferrals(BACK_OFF)


def enqueue_due(now: datetime) -> list[int]:
    if now.tzinfo is None:
        raise ValidationError("An aware timestamp is required.")
    cutoff = restored_cutoff()
    schedules = list(
        ReminderSchedule.objects.filter(active_region("region__"), enabled=True)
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
    return list(chain.from_iterable(batches))


def restored_cutoff() -> datetime | None:
    """Slots at or before this were due while an older database served, before it was restored,
    and may have gone out then: they are recorded, never sent."""
    cutoff: datetime | None = RestoreHold.objects.aggregate(cutoff=Max("suppress_through"))[
        "cutoff"
    ]
    return cutoff


def recipient_refusal(recipients: list[str], limit: int) -> str:
    try:
        for address in recipients:
            validate_recipient(address)
    except ValidationError:
        return NotificationDeliveryError.INVALID_RECIPIENT
    if not recipients:
        return NotificationDeliveryError.NO_RECIPIENTS
    if len(recipients) > limit:
        return NotificationDeliveryError.RECIPIENT_LIMIT_EXCEEDED
    return ""


def slot_recipients(schedule: ReminderSchedule, limit: int) -> tuple[list[str], str]:
    recipients = effective_recipients(schedule)
    return recipients, recipient_refusal(recipients, limit)


def due_slots(schedule: ReminderSchedule, now: datetime) -> list[tuple[str, datetime]]:
    """The schedule's slots of local yesterday and today up to now, as (clock, instant)."""
    region = schedule.region
    revision = region.approved_revision
    approved_at = region.approved_at
    if revision is None or approved_at is None or not revision_can_notify(region.pk, revision):
        return []
    zone = ZoneInfo(region.timezone)
    today = now.astimezone(zone).date()
    return [
        (clock, slot)
        for day in (today - timedelta(days=1), today)
        for clock in schedule.times
        if (slot := local_slot(day, clock, zone)) is not None
        and max(schedule.effective_from, approved_at) <= slot <= now
    ]


def _enqueue_schedule(
    schedule: ReminderSchedule, now: datetime, cutoff: datetime | None = None
) -> list[int]:
    slots = due_slots(schedule, now)
    revision = schedule.region.approved_revision
    if not slots or revision is None:
        return []
    existing = dict(
        NotificationDelivery.objects.filter(
            schedule=schedule, scheduled_for__in=[slot for _, slot in slots]
        ).values_list("scheduled_for", "pk")
    )
    ids: list[int] = []
    for clock, slot in slots:
        delivery_id = existing.get(slot) or _create_slot(
            schedule, revision, clock, slot, now, cutoff
        )
        if delivery_id is not None:
            ids.append(delivery_id)
    return ids


def _create_slot(
    schedule: ReminderSchedule,
    revision: int,
    clock: str,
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
            or clock not in current.times
        ):
            return None
        existing: int | None = (
            NotificationDelivery.objects.filter(schedule=current, scheduled_for=slot)
            .values_list("pk", flat=True)
            .first()
        )
        if existing is not None:
            return existing
        if cutoff is not None and slot <= cutoff:
            return _record_restored(current, revision, slot, now)
        current.region = region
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
