from collections.abc import Iterable
from datetime import date, datetime, time
from zoneinfo import ZoneInfo

from django.db.models import Q, QuerySet
from django.utils.translation import gettext as _

from pyracast.accounts.mail_authority import platform_recipient_keys
from pyracast.accounts.models import (
    OutboundMail,
    OutboundMailError,
    OutboundMailKind,
    OutboundMailStatus,
)
from pyracast.change_requests.zero_price_hours import (
    ZeroPriceHours,
    market_tomorrow,
    zero_price_hours,
)
from pyracast.notifications.delivery_ends import MAY_HAVE_ARRIVED
from pyracast.notifications.formats import energy_number
from pyracast.notifications.models import ForecastUpdateGate, NotificationDelivery, ReminderSchedule
from pyracast.notifications.operations import recipient_refusal
from pyracast.notifications.recipients import (
    delivery_addresses,
    effective_recipients,
    recipient_key,
    recipient_keys,
)
from pyracast.plants.capacity import with_latest_capacity
from pyracast.plants.display_units import DisplayUnits
from pyracast.plants.models import Plant
from pyracast.plants.plan_source import MARKET_ZONE
from pyracast.plants.regime import with_latest_regime

# Later than this the plant has too little time to change the plan it files by 15:30.
LAST_ASKED = time(15)
CARRIES_QUESTION = Q(prepared_message__report_context__zero_price_hours__isnull=False)


def asking_closes_at(now: datetime) -> datetime:
    return datetime.combine(now.astimezone(MARKET_ZONE).date(), LAST_ASKED, MARKET_ZONE)


def asked_plants() -> QuerySet[Plant]:
    return with_latest_regime(
        with_latest_capacity(
            Plant.objects.active().select_related("region__tenant", "current_configuration")
        )
    )


def mailed_the_question(plant_id: int, closes_at: datetime) -> set[str]:
    """Whom an email of its own asked; one that ended unsent may be written again."""
    return recipient_keys(
        OutboundMail.objects.filter(
            kind=OutboundMailKind.ZERO_PRICE_HOURS,
            context__subject_id=str(plant_id),
            expires_at=closes_at,
        )
        .exclude(
            status=OutboundMailStatus.SKIPPED,
            last_error__in=(
                OutboundMailError.SUBJECT_UNAVAILABLE,
                OutboundMailError.RECIPIENT_UNAVAILABLE,
            ),
        )
        .values_list("recipient", flat=True)
    )


def plan_updates(schedule_id: int, day: date) -> QuerySet[NotificationDelivery]:
    """The day's updated forecasts before its plan is due."""
    return (
        NotificationDelivery.objects.filter(
            schedule_id=schedule_id, gate=ForecastUpdateGate.PLAN, target_date=day
        )
        .defer("prepared_message")
        .prefetch_related("recipient_rows")
    )


def addressed(updates: Iterable[NotificationDelivery]) -> set[str]:
    return recipient_keys(address for update in updates for address in delivery_addresses(update))


def _already_asked(delivery: NotificationDelivery, plant_id: int, now: datetime) -> bool:
    earlier = (
        plan_updates(delivery.schedule_id, market_tomorrow(now))
        .filter(MAY_HAVE_ARRIVED, CARRIES_QUESTION)
        .exclude(pk=delivery.pk)
    )
    asked = mailed_the_question(plant_id, asking_closes_at(now)) | addressed(earlier)
    return bool(asked & recipient_keys(delivery_addresses(delivery)))


def question_for_update(
    delivery: NotificationDelivery, plant: Plant, now: datetime
) -> ZeroPriceHours | None:
    """The question an updated forecast carries, so that it needs no email of its own."""
    if (
        delivery.gate != ForecastUpdateGate.PLAN
        or now >= asking_closes_at(now)
        or _already_asked(delivery, plant.pk, now)
    ):
        return None
    return zero_price_hours(plant, now, by_mail=True)


def question_recipients(schedule: ReminderSchedule, limit: int) -> list[str]:
    addresses = effective_recipients(schedule)
    if recipient_refusal(addresses, limit):
        return []
    if not schedule.region.tenant.is_internal:
        return addresses
    allowed = platform_recipient_keys(recipient_keys(addresses))
    return [address for address in addresses if recipient_key(address) in allowed]


def question_headline(question: ZeroPriceHours) -> str:
    return _("The price is zero in %(count)d hours tomorrow") % {"count": question.hours}


def question_advice(question: ZeroPriceHours, units: DisplayUnits, timezone: str) -> str:
    zone = ZoneInfo(timezone)
    number = energy_number(question.energy_mwh, scale=units.scale, decimals=units.summary_decimals)
    return _(
        "The price is zero tomorrow %(hours)s; %(energy)s is expected. If the plant will stop, "
        "add a planned outage; otherwise the forecast stays the same."
    ) % {
        "hours": ", ".join(
            f"{start.astimezone(zone):%H:%M}\u2013{end.astimezone(zone):%H:%M}"
            for start, end in question.periods
        ),
        "energy": f"{number} {units.energy}",
    }


def question_action() -> str:
    return _("Add planned outage")
