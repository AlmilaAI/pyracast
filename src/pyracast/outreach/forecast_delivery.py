"""The operator ends a plant's forecasts at its next midnight and brings them back at once; a
recorded yes brings them back too. Locks: the operator, workspaces, the recipient limit, plants."""

from collections.abc import Collection
from datetime import datetime, timedelta
from typing import cast
from zoneinfo import ZoneInfo

from django.contrib.auth.models import User
from django.db import transaction
from django.utils import formats, timezone, translation
from django.utils.translation import gettext as _

from pyracast.accounts.authorization import Platform, lock_platform_operator
from pyracast.accounts.models import Language, Tenant
from pyracast.errors import ConflictError, ErrorCode, ForbiddenError
from pyracast.notifications.forecast_delivery import resume_delivery, send_todays_email
from pyracast.notifications.formats import long_day
from pyracast.notifications.models import ReminderSchedule
from pyracast.notifications.operations import recipient_limit
from pyracast.outreach.models import Offer
from pyracast.outreach.offers import accepted_offer_from, istanbul_day, regions_of
from pyracast.outreach.people import Firm, regions_mailing_their_firm, team
from pyracast.regions.audit import record_audit
from pyracast.regions.delivery import next_midnight
from pyracast.regions.models import AuditAction, Region


def _operator(access: Platform) -> User:
    operator = lock_platform_operator(access.user.pk)
    if operator is None:
        raise ForbiddenError(ErrorCode.PLATFORM_ADMIN_REQUIRED)
    return operator


def _locked(region_ids: Collection[int]) -> tuple[list[Region], int]:
    regions = Region.objects.active().filter(pk__in=region_ids).order_by("pk")
    tenant_ids = set(regions.values_list("tenant_id", flat=True))
    list(Tenant.objects.select_for_update().filter(pk__in=tenant_ids).order_by("pk"))
    limit = recipient_limit(lock=True)
    return list(regions.select_for_update(of=("self",)).select_related("tenant")), limit


def reaches_its_firm(region: Region) -> bool:
    """Somebody of the firm gets the emails or opens the pages, not only ourselves."""
    return bool(
        regions_mailing_their_firm([region.pk]) or team(Firm(region.tenant.name, region.tenant_id))
    )


@transaction.atomic
def turn_off_tonight(access: Platform, region_id: int, asked_by: str) -> None:
    operator = _operator(access)
    (region,), _limit = _locked([region_id])
    if region.delivery_ends_at is not None:
        return
    if not reaches_its_firm(region):
        raise ConflictError(ErrorCode.CONFLICT, _("These forecasts reach nobody of the firm."))
    ends_at = next_midnight(region, timezone.now())
    first_day_off = ends_at.astimezone(ZoneInfo(region.timezone)).date()
    if offer := accepted_offer_from(region, first_day_off):
        raise ConflictError(
            ErrorCode.CONFLICT,
            _("Offer %(number)s is accepted until %(day)s. Record its end first.")
            % {"number": offer.number, "day": formats.date_format(offer.ends_on, "j F Y")},
        )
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
    _turn_on(_operator(access), [region_id])


def turn_on_for_accepted(operator: User, offer: Offer) -> None:
    """Call it in the transaction that records the yes, before the day's lock: a stop that is
    being pressed is waited for here, or finds the acceptance."""
    over = offer.ends_on < istanbul_day(timezone.now())
    if not over and (region_ids := regions_of(offer)):
        _turn_on(operator, region_ids)


def last_email_letter(region: Region, plant_name: str) -> str:
    """What the operator sends by hand, in the language of the plant's emails, while the last day
    with an email is today."""
    ends_at = cast(datetime, region.delivery_ends_at)
    day = ends_at.astimezone(ZoneInfo(region.timezone)).date() - timedelta(days=1)
    schedule = ReminderSchedule.objects.filter(region=region).first()
    with translation.override(schedule.language if schedule else Language.TR):
        return _(
            "Understood, thank you. The last forecast email for %(plant)s comes on %(day)s. Your "
            "sign-in, past days and files stay open; no data is deleted. If you want to start "
            "again, just write."
        ) % {"plant": plant_name, "day": long_day(day)}


def _turn_on(operator: User, region_ids: Collection[int]) -> None:
    regions, limit = _locked(region_ids)
    now = timezone.now()
    for region in regions:
        if region.delivery_ends_at is None:
            continue
        if resume_delivery(region, now):
            send_todays_email(region, limit, now)
        record_audit(
            AuditAction.DELIVERY_RESUMED, actor=operator, region=region, revision=region.revision
        )
