"""Until a plant's first settled forecast its daily email waits: for days of production, for us or
for a step of its workspace administrator."""

from dataclasses import dataclass
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from django.db.models import Exists, OuterRef, Q, QuerySet

from pyracast.method_forecasts.readiness import (
    ForecastReason,
    ForecastReasonActor,
    ForecastWaitCode,
    ProductionDataRemedy,
    build_history_progress,
    forecast_reasons_for_state,
    plant_readiness,
)
from pyracast.notifications.delivery_ends import MAY_HAVE_ARRIVED
from pyracast.notifications.models import NotificationDelivery, ReminderSchedule
from pyracast.notifications.reminder_slot import holds_first_email
from pyracast.plants.issue_choice import current_forward_days
from pyracast.plants.method_outlook import SETTLED_RECORD_DAYS, provisional_record_days
from pyracast.plants.models import Plant
from pyracast.regions.models import active_region

LONGER_FILE = ForecastReason(
    ForecastWaitCode.GATHERING_HISTORY,
    ForecastReasonActor.WORKSPACE_ADMIN,
    remedy=ProductionDataRemedy.PRODUCTION_FILE,
)


@dataclass(frozen=True, slots=True)
class FirstEmailWait:
    reasons: tuple[ForecastReason, ...]
    # The earliest day; a day without usable production moves it.
    starts_on: date | None


def without_an_email_yet() -> QuerySet[ReminderSchedule]:
    left = NotificationDelivery.objects.filter(MAY_HAVE_ARRIVED, schedule=OuterRef("pk"))
    return ReminderSchedule.objects.filter(~Exists(left))


def asked_on(tenant_id: int, day: date) -> QuerySet[ReminderSchedule]:
    return (
        ReminderSchedule.objects.filter(
            Q(step_asked_on=day) | Q(step_asked_again_on=day),
            active_region("region__"),
            enabled=True,
            region__tenant_id=tenant_id,
        )
        .select_related("region")
        .order_by("pk")
    )


def first_email_wait(plant: Plant, now: datetime) -> FirstEmailWait | None:
    """`None` once nothing but the send time holds the email."""
    today = now.astimezone(ZoneInfo(plant.region.timezone)).date()
    tomorrow = today + timedelta(days=1)
    chosen = current_forward_days(plant.pk, tomorrow, tomorrow, known_by=now, slot_until=now).get(
        tomorrow
    )
    if not holds_first_email(chosen, plant.pk, now):
        return None
    state = plant_readiness(plant, now=now, target_date=tomorrow)
    if state is None:
        return FirstEmailWait((), None)
    reasons = forecast_reasons_for_state(state)
    record_days = (
        provisional_record_days(chosen.issue, chosen.version) if chosen and chosen.issue else None
    )
    if state.production_comes_by_file:
        # No day adds itself to a file.
        short = record_days is not None and not reasons and not state.has_confirmed_file
        return FirstEmailWait((LONGER_FILE,) if short else reasons, None)
    if any(reason.code != ForecastWaitCode.GATHERING_HISTORY for reason in reasons):
        return FirstEmailWait(reasons, None)
    starts_on = None
    if record_days is not None:
        starts_on = _settled_by(today, record_days)
    elif state.stored_progress is not None:
        progress = build_history_progress(state.stored_progress)
        starts_on = _settled_by(progress.as_of, progress.meter_days)
    return FirstEmailWait(reasons, starts_on and max(starts_on, tomorrow))


def _settled_by(counted_on: date, record_days: int) -> date | None:
    """A day adds at most one to the counted days. A count without a day says nothing yet: the
    meter's past days may still be on their way."""
    if not 0 < record_days < SETTLED_RECORD_DAYS:
        return None
    return counted_on + timedelta(days=SETTLED_RECORD_DAYS - record_days)
