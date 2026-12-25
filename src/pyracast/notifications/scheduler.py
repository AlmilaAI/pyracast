import logging
from datetime import datetime, timedelta
from functools import partial
from itertools import chain

from django.contrib.postgres.expressions import ArraySubquery
from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import F, Max, OuterRef, Q, QuerySet

from pyracast.accounts.models import Tenant
from pyracast.background.failures import Deferrals, isolate
from pyracast.background.lease import holding
from pyracast.notifications.delivery_ends import SKIPPED_AS_PROVISIONAL
from pyracast.notifications.models import (
    NotificationDelivery,
    NotificationDeliveryStatus,
    ReminderSchedule,
)
from pyracast.notifications.operations import recipient_limit, recipient_refusal
from pyracast.notifications.recipients import effective_recipients
from pyracast.notifications.regular_plan import (
    due_slots,
    plan_regular,
    record_restored,
    sending_since,
    time_is_over,
)
from pyracast.notifications.reminder_slot import (
    record_too_short,
    regular_deliveries,
    slot_days,
)
from pyracast.notifications.report_data import report_plant
from pyracast.notifications.send_window import update_windows
from pyracast.notifications.update_schedule import enqueue_updates
from pyracast.orchestration.models import RestoreHold
from pyracast.regions.delivery import delivery_on_at
from pyracast.regions.models import Region, active_region, approved_at_current_revision

logger = logging.getLogger(__name__)
# The email is out within ten minutes of its send time, also when planning it fails at first.
BACK_OFF = timedelta(minutes=2)
_deferrals = Deferrals(BACK_OFF)


def enqueue_due(now: datetime) -> list[int]:
    if now.tzinfo is None:
        raise ValidationError("An aware timestamp is required.")
    cutoff = restored_cutoff()
    schedules = list(_running_schedules(now).exclude(pk__in=_deferrals.active(now)))
    batches = isolate(
        schedules,
        partial(_enqueue_schedule, now=now, cutoff=cutoff),
        logger=logger,
        event="notification_schedule_failed",
        name=lambda schedule: f"schedule:{schedule.pk}",
        back_off=lambda schedule: _deferrals.defer(schedule.pk, now),
    )
    return [
        *chain.from_iterable(batches),
        *_reopen_settled(schedules, now, cutoff),
        *enqueue_updates(schedules, now, cutoff),
    ]


def _running_schedules(now: datetime) -> QuerySet[ReminderSchedule]:
    return (
        ReminderSchedule.objects.filter(
            active_region("region__"),
            approved_at_current_revision("region__"),
            delivery_on_at(now, "region__"),
            enabled=True,
        )
        .select_related("region")
        .order_by("pk")
    )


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


def missing_slots(schedule: ReminderSchedule, now: datetime) -> list[datetime]:
    """The due slots whose local day no regular email answers yet."""
    slots = due_slots(schedule, now)
    answered = regular_deliveries(schedule, slots, now) if slots else {}
    return [slot for slot in slots if slot not in answered]


def regions_missing_regular_mail(now: datetime) -> list[int]:
    """Plants whose regular email was due by `now` although no delivery answers it."""
    recent = NotificationDelivery.objects.filter(
        schedule_id=OuterRef("pk"), gate="", scheduled_for__gte=now - timedelta(days=2)
    )
    schedules = _running_schedules(now).annotate(
        planned=ArraySubquery(recent.values("scheduled_for"))
    )
    return [
        schedule.region_id
        for schedule in schedules
        if not set(due_slots(schedule, now)).issubset(schedule.planned)
        and missing_slots(schedule, now)
    ]


def regular_mail_open(now: datetime) -> bool:
    """Whether any customer's regular forecast email is due, waiting to send now, or sending.

    Sleeping retries (whose backoff `available_at` lies in the future) do not hold other rounds.
    """
    active = NotificationDelivery.objects.filter(
        active_region("schedule__region__"),
        approved_at_current_revision("schedule__region__"),
        gate="",
        schedule__enabled=True,
        schedule__region__tenant__is_internal=False,
        scheduled_for__lte=now,
        scheduled_for__gt=now - timedelta(days=1),
    )
    due_or_sending = holding(NotificationDeliveryStatus.SENDING, now) | Q(
        status__in=(NotificationDeliveryStatus.PENDING, NotificationDeliveryStatus.RETRY),
        available_at__lte=now,
    )
    if active.filter(due_or_sending).exists():
        return True
    recent = NotificationDelivery.objects.filter(
        schedule_id=OuterRef("pk"), gate="", scheduled_for__gte=now - timedelta(days=2)
    )
    schedules = (
        _running_schedules(now)
        .filter(region__tenant__is_internal=False)
        .annotate(planned=ArraySubquery(recent.values("scheduled_for")))
    )
    return any(
        not set(due_slots(schedule, now)).issubset(schedule.planned)
        and missing_slots(schedule, now)
        for schedule in schedules
    )


def _enqueue_schedule(
    schedule: ReminderSchedule, now: datetime, cutoff: datetime | None = None
) -> list[int]:
    slots = due_slots(schedule, now)
    revision = schedule.region.approved_revision
    if not slots or revision is None:
        return []
    existing = regular_deliveries(schedule, slots, now)
    ids: list[int] = []
    for slot in slots:
        delivery_id = existing.get(slot) or _create_slot(schedule, revision, slot, now, cutoff)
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
        current = ReminderSchedule.objects.filter(pk=schedule.pk, enabled=True).first()
        if region is None or current is None or region.approved_revision != revision:
            return None
        current.region = region
        if slot not in due_slots(current, now):
            return None
        if existing := regular_deliveries(current, [slot], now):
            return existing[slot]
        if cutoff is not None and slot <= cutoff:
            return record_restored(current, slot, now)
        recipients, reason = slot_recipients(current, limit)
        if reason:
            logger.info("notification_slot_skipped schedule_id=%s reason=%s", current.pk, reason)
        return plan_regular(current, slot, now, recipients, reason).pk


def _reopen_settled(
    schedules: list[ReminderSchedule], now: datetime, cutoff: datetime | None
) -> list[int]:
    """Today's regular emails skipped as provisional whose forecast of tomorrow is settled now."""
    schedules = [schedule for schedule in schedules if time_is_over(schedule, now)]
    if not schedules:
        return []
    skipped = NotificationDelivery.objects.filter(
        SKIPPED_AS_PROVISIONAL,
        schedule__in=schedules,
        scheduled_for__gt=now - timedelta(days=1),
        scheduled_for__gte=F("schedule__effective_from"),
        region_revision=F("schedule__region__approved_revision"),
    ).select_related("schedule__region")
    if cutoff is not None:
        skipped = skipped.filter(scheduled_for__gt=cutoff)
    reopened = isolate(
        [
            delivery
            for delivery in skipped.order_by("pk")
            if now <= update_windows(delivery.schedule, slot_days(delivery)[1])[-1].cutoff_at
        ],
        partial(_reopen, now=now),
        logger=logger,
        event="notification_reopen_failed",
        name=lambda delivery: f"delivery:{delivery.pk}",
        back_off=lambda delivery: _deferrals.defer(delivery.schedule_id, now),
    )
    return [pk for pk in reopened if pk is not None]


def _reopen(delivery: NotificationDelivery, now: datetime) -> int | None:
    schedule = delivery.schedule
    plant = report_plant(delivery)
    if plant is None or record_too_short(delivery, plant.pk, now):
        return None
    with transaction.atomic():
        Tenant.objects.select_for_update().get(pk=schedule.region.tenant_id)
        region = Region.objects.select_for_update().filter(pk=schedule.region_id).first()
        current = ReminderSchedule.objects.filter(pk=schedule.pk, enabled=True).first()
        if (
            region is None
            or current is None
            or region.approved_revision != delivery.region_revision
        ):
            return None
        current.region = region
        opens = sending_since(current, now)
        if opens is None or delivery.scheduled_for < opens:
            return None
        reopened = NotificationDelivery.objects.filter(
            SKIPPED_AS_PROVISIONAL, pk=delivery.pk
        ).update(status=NotificationDeliveryStatus.PENDING, last_error="", available_at=now)
    return delivery.pk if reopened else None
