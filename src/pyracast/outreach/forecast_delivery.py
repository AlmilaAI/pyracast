"""The operator ends a plant's forecasts at its next midnight and brings them back at once; a
recorded yes brings them back too. Locks: the operator, the workspace, the plant."""

from collections.abc import Collection
from datetime import date, datetime
from typing import cast
from zoneinfo import ZoneInfo

from django.contrib.auth.models import User
from django.db import transaction
from django.db.models import OuterRef, Q, Subquery
from django.utils import formats, timezone, translation
from django.utils.translation import gettext as _

from pyracast.accounts.authorization import Platform, lock_platform_operator
from pyracast.accounts.models import Tenant
from pyracast.errors import ConflictError, ErrorCode, ForbiddenError
from pyracast.notifications.forecast_delivery import resume_delivery
from pyracast.notifications.formats import long_day
from pyracast.notifications.models import ReminderSchedule
from pyracast.notifications.regular_plan import first_slot
from pyracast.orchestration.models import RestoreHold
from pyracast.outreach.last_mail import close_open_day, open_day
from pyracast.outreach.models import LastMailDay, LastMailDayEnd, Offer, OfferState
from pyracast.outreach.offers import accepted_offers_from, istanbul_day, regions_of
from pyracast.outreach.people import Firm, regions_mailing_their_firm, team
from pyracast.plants.models import Plant
from pyracast.regions.audit import record_audit
from pyracast.regions.delivery import last_delivered_day, next_midnight
from pyracast.regions.models import AuditAction, AuditEvent, Region


def _operator(access: Platform) -> User:
    operator = lock_platform_operator(access.user.pk)
    if operator is None:
        raise ForbiddenError(ErrorCode.PLATFORM_ADMIN_REQUIRED)
    return operator


def _locked(region_ids: Collection[int]) -> list[Region]:
    """In the recycle bin too, as a plant may come back from there after its firm said yes; none
    once its deletion has begun."""
    found = Region.objects.filter(pk__in=region_ids, purge_started_at=None)
    # Rows that only refer to the workspace, as a new offer does, never wait for this lock.
    tenants = Tenant.objects.filter(pk__in=found.values("tenant_id")).order_by("pk")
    list(tenants.select_for_update(no_key=True))
    return list(found.select_for_update(of=("self",)).select_related("tenant").order_by("pk"))


def reaches_its_firm(region: Region) -> bool:
    """Somebody of the firm gets the emails or opens the pages, not only ourselves."""
    return bool(
        regions_mailing_their_firm([region.pk]) or team(Firm(region.tenant.name, region.tenant_id))
    )


@transaction.atomic
def turn_off_tonight(access: Platform, region_id: int, asked_by: str) -> None:
    operator = _operator(access)
    (region,) = _locked([region_id])
    if region.delivery_ends_at is None:
        end_tonight(operator, region, asked_by)


def end_tonight(operator: User, region: Region, asked_by: str) -> None:
    """Call it under the plant's lock. At once while a restored database is held: the stop it
    forgot had begun before."""
    if not reaches_its_firm(region):
        raise ConflictError(ErrorCode.CONFLICT, _("These forecasts reach nobody of the firm."))
    now = timezone.now()
    held = RestoreHold.objects.filter(lifted_at__isnull=True).exists()
    ends_at = now if held else next_midnight(region, now)
    first_day_off = ends_at.astimezone(ZoneInfo(region.timezone)).date()
    if offers := accepted_offers_from(region, first_day_off):
        offer = max(offers, key=lambda each: each.covered_until)
        raise ConflictError(
            ErrorCode.CONFLICT,
            _(
                "This plant has an accepted offer until %(day)s (%(number)s). If the company "
                "leaves earlier, record its end on the offer's page first."
            )
            % {"number": offer.number, "day": formats.date_format(offer.covered_until, "j F Y")},
        )
    close_open_day(region, LastMailDayEnd.STOPPED, now)
    region.delivery_ends_at = ends_at
    region.save(update_fields=["delivery_ends_at"])
    record_audit(
        AuditAction.DELIVERY_ENDED,
        actor=operator,
        region=region,
        revision=region.revision,
        details={"asked_by": asked_by},
    )


@transaction.atomic
def turn_on_again(access: Platform, region_id: int) -> None:
    turn_on(_operator(access), region_id)


def turn_on_for_accepted(operator: User, offer: Offer) -> None:
    """Call it in the transaction that records the yes, before the day's lock: a stop that is
    being pressed is waited for here, or finds the acceptance. Its last mail day falls away."""
    if offer.ends_on < istanbul_day(timezone.now()):
        return
    region_ids = regions_of(offer)
    if len(region_ids) == 1:
        turn_on(operator, region_ids[0], accepted=True)


def turn_on_for_later_end(operator: User, offer: Offer) -> None:
    """Call it under the plant's lock once the early end of an accepted offer is recorded: a stop
    or a last mail day before the last day the offer now covers falls away."""
    region_ids = regions_of(offer)
    if offer.covered_until < istanbul_day(timezone.now()) or len(region_ids) != 1:
        return
    for region in _locked(region_ids):
        row = open_day(region)
        last = last_delivered_day(region) or (row.day if row else None)
        if last is not None and last < offer.covered_until:
            turn_on(operator, region.pk, accepted=True)


def turn_on(operator: User, region_id: int, *, accepted: bool = False) -> None:
    """Call it in the transaction of what brings the forecasts back."""
    for region in _locked([region_id]):
        if accepted:
            close_open_day(region, LastMailDayEnd.ACCEPTED, timezone.now())
        if region.delivery_ends_at is None:
            continue
        resume_delivery(region, timezone.now())
        record_audit(
            AuditAction.DELIVERY_RESUMED, actor=operator, region=region, revision=region.revision
        )


def ending_plants_to_choose_from(offer: Offer) -> list[Region]:
    """An accepted offer that fits several plants turned none on and closed no last mail day: only
    the operator knows which of them it is for."""
    if offer.state != OfferState.ACCEPTED or offer.covered_until < istanbul_day(timezone.now()):
        return []
    region_ids = regions_of(offer)
    if len(region_ids) < 2:
        return []
    ending = LastMailDay.objects.filter(closed_as="").values("plant__region_id")
    regions = Region.objects.filter(
        Q(delivery_ends_at__isnull=False) | Q(pk__in=ending), pk__in=region_ids
    )
    return list(regions.select_related("tenant").order_by("pk"))


def turned_on_by_a_restore(after: datetime) -> list[Plant]:
    """By a restore after this moment. Only a restore undoes a recorded stop without recording
    it, so a stop from before an earlier restore is that one's."""
    latest = AuditEvent.objects.filter(
        region=OuterRef("region"),
        action__in=(AuditAction.DELIVERY_ENDED, AuditAction.DELIVERY_RESUMED),
    ).order_by("-pk")
    earlier = RestoreHold.objects.filter(restored_at__lte=after).order_by("-restored_at").first()
    if earlier is not None:
        latest = latest.filter(created_at__gt=earlier.restored_at)
    plants = (
        Plant.objects.active()
        .alias(latest=Subquery(latest.values("action")[:1]))
        .filter(region__delivery_ends_at=None, latest=AuditAction.DELIVERY_ENDED)
    )
    return list(plants.select_related("region__tenant").order_by("region__tenant__name", "name"))


def _schedule_to_the_firm(region: Region) -> ReminderSchedule | None:
    """`None` where no email reaches the firm, so none may be promised."""
    if not regions_mailing_their_firm([region.pk]):
        return None
    return ReminderSchedule.objects.select_related("region").get(region=region)


def first_email_at(region: Region, now: datetime) -> datetime | None:
    """When the firm's first email leaves if the forecasts are turned on now."""
    schedule = _schedule_to_the_firm(region)
    return first_slot(schedule, now) if schedule else None


def last_email_letter(region: Region, plant_name: str) -> str:
    """What the operator sends by hand after a stop, in the language of the plant's emails, while
    the last day with an email is today."""
    if (schedule := _schedule_to_the_firm(region)) is None:
        return ""
    day = cast(date, last_delivered_day(region))
    with translation.override(schedule.language):
        return _(
            "Understood, thank you. The last forecast email for %(plant)s comes on %(day)s. Your "
            "sign-in, past days and files stay open; no data is deleted. If you want to start "
            "again, just write."
        ) % {"plant": plant_name, "day": long_day(day)}


def back_again_letter(region: Region, now: datetime) -> str:
    """What the operator sends by hand after turning the forecasts on, until the first email."""
    delivery = AuditEvent.objects.filter(
        region=region, action__in=(AuditAction.DELIVERY_ENDED, AuditAction.DELIVERY_RESUMED)
    )
    latest = delivery.order_by("pk").last()
    if latest is None or latest.action != AuditAction.DELIVERY_RESUMED:
        return ""
    schedule = _schedule_to_the_firm(region)
    if schedule is None or (first := first_slot(schedule, latest.created_at)) <= now:
        return ""
    zone = ZoneInfo(region.timezone)
    today = first.astimezone(zone).date() == now.astimezone(zone).date()
    with translation.override(schedule.language):
        letter = (
            _(
                "Forecasts are on again. Tomorrow's hours are on the Forecast page; the email "
                "comes from today at %(time)s."
            )
            if today
            else _(
                "Forecasts are on again. Tomorrow's hours are on the Forecast page; the email "
                "comes from tomorrow at %(time)s."
            )
        )
        return letter % {"time": f"{schedule.send_time:%H:%M}"}
