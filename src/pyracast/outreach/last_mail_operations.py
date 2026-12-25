"""What the platform operator does with a plant's last mail day: name it, tell the firm, stop the
forecasts on it. Nothing here runs by itself. Locks as in forecast_delivery.py."""

from datetime import date, datetime, timedelta

from django.contrib.auth.models import User
from django.db import transaction
from django.utils import formats, timezone
from django.utils.translation import gettext as _

from pyracast.accounts.authorization import Platform
from pyracast.errors import ConflictError, DomainError, ErrorCode
from pyracast.json_transforms import KT
from pyracast.notifications.models import (
    NotificationDelivery,
    NotificationDeliveryStatus,
    ReminderSchedule,
)
from pyracast.notifications.regular_plan import due_slots
from pyracast.notifications.reminder_slot import regular_deliveries
from pyracast.outreach.departure import last_day_from
from pyracast.outreach.forecast_delivery import (
    _locked,
    _operator,
    end_tonight,
    turn_on,
)
from pyracast.outreach.last_mail import LastMailState, close, open_day
from pyracast.outreach.models import (
    NOTICE,
    UNSETTLED,
    LastMailDay,
    LastMailDayEnd,
    Offer,
)
from pyracast.outreach.offers import accepted_offers_from, open_offers, regions_of
from pyracast.outreach.people import Firm, regions_mailing_their_firm, team
from pyracast.plants.capacity import local_day
from pyracast.plants.method_outlook import has_settled_forecast
from pyracast.plants.models import Plant
from pyracast.regions.delivery import delivery_is_on, last_delivered_day
from pyracast.regions.models import Region

TRIAL_LENGTH = timedelta(days=30)
LONGEST = timedelta(days=92)


def _refuse(message: str, field: str | None = None) -> DomainError:
    return DomainError(ErrorCode.INVALID_REQUEST, message, status=409, field=field)


def _refuse_an_old_page() -> ConflictError:
    return ConflictError(
        ErrorCode.CONFLICT,
        _("The last mail day changed after you opened this page. Look at it again."),
    )


def _no_mail_to_the_firm(region: Region) -> str:
    if regions_mailing_their_firm([region.pk]):
        return ""
    mails = ReminderSchedule.objects.filter(region=region, enabled=True).exists()
    if not mails and team(Firm(region.tenant.name, region.tenant_id)):
        return _("The forecast emails of this plant are off. Turn them on first.")
    return _("Only we receive this plant's emails. Add a person of the firm first.")


def trial_refusal(region: Region, plant: Plant, now: datetime) -> str:
    """Why this plant gets no trial now; empty when it may."""
    if region.delivery_ends_at is not None:
        return _("Its forecasts are off or end tonight. Turn them on from the plant's page.")
    if open_day(region) is not None:
        return _("This plant already has a last mail day.")
    if not has_settled_forecast(plant.pk, now):
        return _("This plant has no forecast yet. Give the trial once the first one is there.")
    if refusal := _no_mail_to_the_firm(region):
        return refusal
    if offers := accepted_offers_from(region, local_day(now, region.timezone)):
        return _("Offer %(number)s is accepted for this plant; it needs no trial.") % {
            "number": offers[0].number
        }
    return ""


def tell_refusal(region: Region, now: datetime) -> str:
    """Why the firm is not told of an end now; empty when it may be."""
    if region.delivery_ends_at is not None:
        return _("Its forecasts are off or end tonight. Turn them on from the plant's page.")
    # A firm that turned its emails off after its day was named is told by hand all the same.
    if open_day(region) is None and (refusal := _no_mail_to_the_firm(region)):
        return refusal
    for offer in accepted_offers_from(region, local_day(now, region.timezone)):
        if offer.ended_on is None:
            return _(
                "This plant has an accepted offer until %(day)s (%(number)s). If the company "
                "leaves earlier, record its end on the offer's page first."
            ) % {"number": offer.number, "day": formats.date_format(offer.ends_on, "j F Y")}
    return ""


def _after_the_offers(region: Region, day: date, today: date) -> date:
    """`day`, or the first later one on which no offer may still be accepted or still covers."""
    waiting = [offer.last_day + timedelta(days=1) for offer in open_offers(region, today)]
    covering = [offer.covered_until for offer in accepted_offers_from(region, today)]
    return last_day_from(max([day, *waiting, *covering]))


def first_told_day(region: Region, row: LastMailDay | None, now: datetime) -> date:
    """The last mail day the firm would read if it were told now."""
    today = local_day(now, region.timezone)
    return _after_the_offers(region, max(today + NOTICE, row.day if row else today), today)


def _open(
    plant: Plant,
    day: date,
    operator: User,
    now: datetime,
    *,
    trial: bool,
    told_on: date | None = None,
) -> LastMailDay:
    return LastMailDay.objects.create(
        plant=plant,
        day=day,
        trial=trial,
        set_by=operator,
        set_at=now,
        told_on=told_on,
        told_by=operator if told_on else None,
    )


def _move(row: LastMailDay, day: date, operator: User, now: datetime) -> LastMailDay:
    close(row, LastMailDayEnd.MOVED, now)
    return _open(row.plant, day, operator, now, trial=row.trial)


def _refuse_too_far(day: date, today: date) -> None:
    if not today + NOTICE <= day <= today + LONGEST:
        raise _refuse(
            _("Choose a day between %(first)s and %(last)s.")
            % {
                "first": formats.date_format(today + NOTICE, "j F Y"),
                "last": formats.date_format(today + LONGEST, "j F Y"),
            },
            "day",
        )


@transaction.atomic
def give_trial(access: Platform, region_id: int, day: date) -> LastMailDay:
    operator = _operator(access)
    (region,) = _locked([region_id])
    now = timezone.now()
    plant = Plant.objects.get(region=region)
    if refusal := trial_refusal(region, plant, now):
        raise _refuse(refusal)
    today = local_day(now, region.timezone)
    _refuse_too_far(day, today)
    return _open(plant, _after_the_offers(region, day, today), operator, now, trial=True)


def _seen_day(region: Region, seen: date | None) -> LastMailDay:
    row = open_day(region)
    if row is None or row.day != seen:
        raise _refuse_an_old_page()
    return row


@transaction.atomic
def give_more_time(access: Platform, region_id: int, seen: date, day: date) -> LastMailDay:
    operator = _operator(access)
    (region,) = _locked([region_id])
    row = _seen_day(region, seen)
    now = timezone.now()
    today = local_day(now, region.timezone)
    _refuse_too_far(day, today)
    if day <= row.day:
        raise _refuse(
            _("Choose a day after %(day)s.") % {"day": formats.date_format(row.day, "j F Y")},
            "day",
        )
    return _move(row, _after_the_offers(region, day, today), operator, now)


@transaction.atomic
def withdraw(access: Platform, region_id: int, seen: date) -> None:
    """Nothing ends any more; a firm that was told reads so until the day it was told."""
    _operator(access)
    (region,) = _locked([region_id])
    close(_seen_day(region, seen), LastMailDayEnd.WITHDRAWN, timezone.now())


@transaction.atomic
def tell(access: Platform, region_id: int, seen: date | None, told: date) -> LastMailDay:
    """`told` is the day in the text the operator sent; another one is never recorded."""
    operator = _operator(access)
    (region,) = _locked([region_id])
    now = timezone.now()
    if refusal := tell_refusal(region, now):
        raise _refuse(refusal)
    row = open_day(region)
    if (row.day if row else None) != seen or first_told_day(region, row, now) != told:
        raise _refuse_an_old_page()
    today = local_day(now, region.timezone)
    if row is None:
        return _open(
            Plant.objects.get(region=region), told, operator, now, trial=False, told_on=today
        )
    if row.told_on is not None:
        return row
    if row.day != told:
        row = _move(row, told, operator, now)
    row.told_on, row.told_by = today, operator
    row.save(update_fields=["told_on", "told_by"])
    return row


def _latest_regular_mail(schedule: ReminderSchedule, now: datetime) -> int | None:
    if slots := due_slots(schedule, now):
        return regular_deliveries(schedule, slots, now).get(slots[-1])
    # Saved settings make no earlier slot due any more; the email that left before them counts.
    regular = NotificationDelivery.objects.filter(schedule=schedule, gate="")
    return regular.order_by("-pk").values_list("pk", flat=True).first()


def _latest_mail_told(region: Region, day: date, now: datetime) -> bool:
    """A plant without emails to its firm was told by hand alone."""
    if not regions_mailing_their_firm([region.pk]):
        return True
    schedule = ReminderSchedule.objects.select_related("region").get(region=region)
    if (delivery_id := _latest_regular_mail(schedule, now)) is None:
        return False
    line = "prepared_message__report_context__last_mail"
    return (
        NotificationDelivery.objects.filter(pk=delivery_id, status=NotificationDeliveryStatus.SENT)
        .values_list(KT(f"{line}__state"), KT(f"{line}__day"))
        .first()
    ) == (LastMailState.ENDS, day.isoformat())


def stop_refusal(region: Region, row: LastMailDay, now: datetime) -> str:
    """Why the forecasts do not end tonight as told; empty when they may."""
    if row.told_on is None or row.day != local_day(now, region.timezone):
        return _("Forecasts end only on the day the company was told.")
    if not _latest_mail_told(region, row.day, now):
        return _(
            "The plant's latest forecast email has not left with this day in it. Try again once "
            "it has, or give more time."
        )
    return ""


@transaction.atomic
def stop_as_told(access: Platform, region_id: int) -> None:
    operator = _operator(access)
    (region,) = _locked([region_id])
    if region.delivery_ends_at is not None:
        return
    if (row := open_day(region)) is None:
        raise _refuse_an_old_page()
    if refusal := stop_refusal(region, row, timezone.now()):
        raise _refuse(refusal)
    end_tonight(operator, region, asked_by="")


def lock_plants(offers: list[Offer]) -> None:
    """Before the day's lock, for `follow_offer`."""
    _locked([region_ids[0] for offer in offers if len(region_ids := regions_of(offer)) == 1])


def _ending(region: Region, now: datetime) -> LastMailDay | None:
    """The row whose day still ends the forecasts, also after the stop was pressed on that day."""
    last = last_delivered_day(region)
    if last is None or not delivery_is_on(region, now):
        return open_day(region)
    stopped = LastMailDay.objects.filter(
        plant__region=region, closed_as=LastMailDayEnd.STOPPED, day=last
    )
    return stopped.order_by("-pk").first()


def follow_offer(operator: User, offer: Offer, *, open_longer: bool) -> None:
    """Call it in the transaction that lets the firm accept the offer until its last day: nobody
    stops the forecasts of a firm that may still say yes. Of an offer that fits several plants
    only the operator knows which one it is for."""
    region_ids = regions_of(offer)
    if offer.state not in UNSETTLED or len(region_ids) != 1:
        return
    now = timezone.now()
    for region in _locked(region_ids):
        if (row := _ending(region, now)) is None:
            continue
        if open_longer and row.trial and offer.starts_on <= offer.last_day:
            raise _refuse(
                _(
                    "This plant is on trial: the paid period must start after the offer's last "
                    "day, not on %(day)s. Write an offer with a later start."
                )
                % {"day": formats.date_format(offer.starts_on, "j F Y")}
            )
        day = last_day_from(offer.last_day + timedelta(days=1))
        if row.day >= day:
            continue
        if row.closed_as == "":
            _move(row, day, operator, now)
        else:
            turn_on(operator, region.pk)
            _open(row.plant, day, operator, now, trial=row.trial)
