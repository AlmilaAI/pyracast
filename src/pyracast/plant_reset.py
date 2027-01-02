"""Empties a plant of an internal workspace, which then starts again like a newly approved one."""

from dataclasses import astuple

from django.contrib.admin.models import CHANGE, LogEntry
from django.contrib.contenttypes.models import ContentType
from django.db import transaction
from django.db.models import Max, QuerySet
from django.utils import timezone
from django.utils.translation import gettext as _

from pyracast.accounts.authorization import Platform, lock_platform_operator
from pyracast.accounts.mail_authority import platform_recipient_keys
from pyracast.accounts.models import OutboundMail, OutboundMailKind
from pyracast.errors import ConflictError, ErrorCode, ForbiddenError
from pyracast.metering.scheduler import ensure_region_metering
from pyracast.method_forecasts.runtime import lock_plant_for_forecast
from pyracast.notifications.models import DeliveryRecipient, NotificationDelivery, ReminderSchedule
from pyracast.notifications.recipients import recipient_keys, workspace
from pyracast.outreach.models import COMMITTED, Offer, OutreachMail
from pyracast.outreach.offers import regions_of
from pyracast.plants.models import Plant
from pyracast.regions.models import RegionStatus
from pyracast.trash import empty_plant, plant_records

RESET = "Emptied test plant: "


def _resets(plant: Plant) -> QuerySet[LogEntry]:
    return LogEntry.objects.filter(
        content_type=ContentType.objects.get_for_model(Plant),
        object_id=str(plant.pk),
        change_message__startswith=RESET,
    )


def last_reset(plant: Plant) -> int:
    """Names the state a page was opened on, so a second press empties nothing."""
    return _resets(plant).aggregate(last=Max("pk"))["last"] or 0


def _wrote_to_outsiders(plant: Plant) -> bool:
    """The emails of an internal workspace go to platform administrators, who are no members."""
    forecasts = DeliveryRecipient.objects.filter(
        delivery__schedule__region=plant.region_id,
        delivery__transmit_started_at__isnull=False,
        paused=False,
    ).values_list("address", flat=True)
    questions = OutboundMail.objects.filter(
        kind=OutboundMailKind.ZERO_PRICE_HOURS,
        context__subject_id=str(plant.pk),
        transmit_started_at__isnull=False,
    ).values_list("recipient", flat=True)
    written = {*forecasts, *questions}
    team = workspace(plant.region.tenant_id)
    keys = recipient_keys(address for address in written if not team.holders(address))
    return bool(keys - platform_recipient_keys(keys))


def reset_refusal(plant: Plant) -> str:
    if plant.region.status != RegionStatus.APPROVED or not plant.region.tenant.is_internal:
        return _("Only an approved plant of an internal workspace can be emptied.")
    offers = Offer.objects.select_related("mail", "plant")
    if any(plant.region_id in regions_of(offer) for offer in offers):
        return _("There is an offer for this plant.")
    if OutreachMail.objects.filter(comparison__plant=plant, status__in=COMMITTED).exists():
        return _("A comparison of this plant was sent to a company.")
    if NotificationDelivery.objects.filter(
        schedule__region_id=plant.region_id,
        transmit_started_at__isnull=False,
        recipient_count__gt=0,
        recipient_rows__isnull=True,
    ).exists():
        return _("A previous forecast email no longer has recipient addresses to check.")
    if _wrote_to_outsiders(plant):
        return _("An email of this plant went to an address outside the workspace.")
    return ""


@transaction.atomic
def reset_plant(access: Platform, plant: Plant, seen_reset: int) -> bool:
    """False when somebody emptied the plant after the page was opened."""
    operator = lock_platform_operator(access.user.pk)
    if operator is None:
        raise ForbiddenError(ErrorCode.PLATFORM_ADMIN_REQUIRED)
    locked = lock_plant_for_forecast(plant.region.tenant_id, plant.region_id, plant.pk)
    if locked is None:
        raise ConflictError(ErrorCode.CONFLICT)
    if last_reset(locked) != seen_reset:
        return False
    if refusal := reset_refusal(locked):
        raise ConflictError(ErrorCode.CONFLICT, refusal)
    now = timezone.now()
    records = plant_records(locked)
    empty_plant(locked, now)
    # A judgement of stops or of forecasts that is running compares these before it stores.
    Plant.objects.filter(pk=locked.pk).update(
        next_stop_check_at=None,
        stops_unjudged_since=None,
        stop_judgement_due_at=None,
        stop_evidence_changed_since=None,
        forecast_updates_dirty_since=None,
        forecast_incident_revision_id=None,
        forecast_update_progress=None,
    )
    # The emails of the time before are neither due again nor missing.
    ReminderSchedule.objects.filter(region=locked.region, effective_from__lt=now).update(
        effective_from=now
    )
    ensure_region_metering(locked.region_id, now)
    LogEntry.objects.create(
        user=operator,
        content_type=ContentType.objects.get_for_model(Plant),
        object_id=str(locked.pk),
        object_repr=locked.name,
        action_flag=CHANGE,
        change_message=RESET
        + "{} production values, {} files, {} outages, {} forecast days, {} forecast emails "
        "deleted.".format(*astuple(records)),
    )
    return True
