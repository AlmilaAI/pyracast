import logging
from datetime import datetime
from functools import partial

from django.db import transaction
from django.db.models import Q

from pyracast.accounts.mail_intents import enqueue_mail
from pyracast.accounts.models import OutboundMailKind, Tenant
from pyracast.background.deadlines import HEARTBEAT_LAG
from pyracast.background.failures import BACK_OFF, Deferrals, isolate
from pyracast.incidents.zero_price_hours import (
    HOURS_WORTH_ASKING,
    market_tomorrow,
    tomorrows_zero_prices,
    zero_price_hours,
)
from pyracast.json_transforms import KT
from pyracast.metering.market_calendar import PRICES_FINAL
from pyracast.notifications.models import (
    ForecastUpdateGate,
    NotificationDelivery,
    NotificationDeliveryStatus,
    ReminderSchedule,
)
from pyracast.notifications.operations import recipient_limit
from pyracast.notifications.recipients import delivery_addresses, recipient_key, recipient_keys
from pyracast.notifications.scheduler import restored_cutoff
from pyracast.notifications.send_window import QUIET_PERIOD
from pyracast.notifications.zero_price_question import (
    asked_plants,
    asking_closes_at,
    mailed_the_question,
    question_recipients,
)
from pyracast.plants.models import Plant
from pyracast.plants.plan_source import MARKET_ZONE
from pyracast.regions.models import Region, active_region, approved_at_current_revision

logger = logging.getLogger(__name__)
_deferrals = Deferrals(BACK_OFF)


def ask_about_zero_prices(now: datetime) -> None:
    closes_at = asking_closes_at(now)
    if now >= closes_at or len(tomorrows_zero_prices(now)) < HOURS_WORTH_ASKING:
        return
    cutoff = restored_cutoff()
    if cutoff is not None and cutoff >= datetime.combine(
        closes_at.date(), PRICES_FINAL, MARKET_ZONE
    ):
        # The database that served before the restore may already have asked.
        return
    schedules = (
        ReminderSchedule.objects.filter(
            active_region("region__"),
            approved_at_current_revision("region__"),
            enabled=True,
            region__timezone=MARKET_ZONE.key,
        )
        .exclude(pk__in=_deferrals.active(now))
        .select_related("region__tenant")
        .order_by("pk")
    )
    isolate(
        list(schedules),
        partial(_ask, now=now, closes_at=closes_at),
        logger=logger,
        event="zero_price_question_failed",
        name=lambda schedule: f"schedule:{schedule.pk}",
        back_off=lambda schedule: _deferrals.defer(schedule.pk, now),
    )


def _ask(schedule: ReminderSchedule, *, now: datetime, closes_at: datetime) -> None:
    plant = asked_plants().filter(region_id=schedule.region_id).first()
    if (
        plant is None
        or not _unasked(schedule, plant, now, recipient_limit())
        or zero_price_hours(plant, now) is None
    ):
        return
    with transaction.atomic():
        Tenant.objects.select_for_update().get(pk=plant.region.tenant_id)
        limit = recipient_limit(lock=True)
        region = Region.objects.select_for_update().get(pk=schedule.region_id)
        current = ReminderSchedule.objects.filter(pk=schedule.pk, enabled=True).first()
        if current is None:
            return
        current.region = region
        for address in _unasked(current, plant, now, limit):
            enqueue_mail(
                OutboundMailKind.ZERO_PRICE_HOURS,
                address,
                language=current.language,
                context={"subject_id": str(plant.pk)},
                now=now,
                expires_at=closes_at,
            )


def _unasked(schedule: ReminderSchedule, plant: Plant, now: datetime, limit: int) -> list[str]:
    asked = mailed_the_question(plant.pk, asking_closes_at(now)) | _asked_by_update(schedule, now)
    return [
        address
        for address in question_recipients(schedule, limit)
        if recipient_key(address) not in asked
    ]


def _asked_by_update(schedule: ReminderSchedule, now: datetime) -> set[str]:
    """Whom an updated forecast has asked, or will ask as it is due so soon."""
    status = NotificationDeliveryStatus
    composed = Q(question__isnull=False, status__in=(status.SENDING, status.SENT, status.UNCERTAIN))
    due_soon = Q(
        status__in=(status.PENDING, status.RETRY, status.SENDING),
        # A reason means that the update waits for the regular email, which may replace it.
        update_decision_reason="",
        available_at__lte=now + QUIET_PERIOD,
        available_at__lt=asking_closes_at(now) - HEARTBEAT_LAG,
    )
    updates = (
        NotificationDelivery.objects.filter(
            schedule=schedule, gate=ForecastUpdateGate.PLAN, target_date=market_tomorrow(now)
        )
        .alias(question=KT("prepared_message__report_context__zero_price_hours"))
        .filter(composed | due_soon)
        .defer("prepared_message")
        .prefetch_related("recipient_rows")
    )
    return recipient_keys(address for update in updates for address in delivery_addresses(update))
