"""Until a plant's first settled forecast its daily email waits: for days of production, for us or
for a step of its workspace administrator."""

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from django.contrib.auth.models import User
from django.db.models import Exists, OuterRef, QuerySet

from pyracast.accounts.event_mail import reachable_administrators
from pyracast.accounts.models import OutboundMail, OutboundMailError, OutboundMailStatus
from pyracast.method_forecasts.issued_days import day_without_figures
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
from pyracast.outreach.departure import local
from pyracast.outreach.people import own_address, regions_mailing_their_firm
from pyracast.plants.method_outlook import SETTLED_RECORD_DAYS, provisional_record_days
from pyracast.plants.models import Plant
from pyracast.regions.delivery import delivery_is_on, next_midnight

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


def mailing_their_firm(schedules: QuerySet[ReminderSchedule]) -> list[ReminderSchedule]:
    """Those of customers whose forecast email is on and reaches somebody other than ourselves."""
    found = list(
        schedules.filter(region__tenant__is_internal=False)
        .select_related("region")
        .order_by("region__tenant_id", "pk")
    )
    reached = regions_mailing_their_firm([schedule.region_id for schedule in found])
    return [schedule for schedule in found if schedule.region_id in reached]


def administrators_to_ask(tenant_id: int) -> list[User]:
    return [
        member.user
        for member in reachable_administrators(tenant_id)
        if not own_address(member.user.email)
    ]


def step_mail_context(tenant_id: int, schedules: Iterable[ReminderSchedule]) -> dict[str, str]:
    return {
        "subject_id": str(tenant_id),
        "told": ",".join(str(schedule.pk) for schedule in schedules),
    }


def told_schedules(mail: OutboundMail) -> QuerySet[ReminderSchedule]:
    return ReminderSchedule.objects.filter(pk__in=map(int, mail.context["told"].split(",")))


def record_step_mail(mail: OutboundMail) -> None:
    """Counts a finished mail against the two a plant gets at most. One that surely did not leave
    counts only when its text or address was refused: it would be refused every morning."""
    if (
        mail.status not in (OutboundMailStatus.SENT, OutboundMailStatus.UNCERTAIN)
        and mail.last_error != OutboundMailError.MAIL_REJECTED
    ):
        return
    for schedule in told_schedules(mail).select_for_update().order_by("pk"):
        count_step_mail(schedule, local(mail.created_at).date())


def count_step_mail(schedule: ReminderSchedule, day: date) -> None:
    if schedule.step_asked_on is None:
        schedule.step_asked_on = day
    elif schedule.step_asked_on < day:
        schedule.step_asked_again_on = day
    schedule.save(update_fields=["step_asked_on", "step_asked_again_on"])


def first_email_wait(plant: Plant, now: datetime) -> FirstEmailWait | None:
    """`None` once nothing but the send time holds the email, and where none may follow today."""
    if not delivery_is_on(plant.region, next_midnight(plant.region, now)):
        return None
    today = now.astimezone(ZoneInfo(plant.region.timezone)).date()
    tomorrow = today + timedelta(days=1)
    chosen = day_without_figures(plant.pk, tomorrow, now)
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
