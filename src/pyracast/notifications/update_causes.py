import logging
from collections.abc import Collection
from datetime import date, datetime
from typing import cast

from pyracast.background.failures import limited_read
from pyracast.incidents.evidence import pinned_incidents
from pyracast.irradiance import local_day_bounds
from pyracast.method_forecasts.issued_days import PinnedDay, forward_identity, pinned_days
from pyracast.method_forecasts.production_record import READ_LIMIT
from pyracast.notifications.mail_changes import UpdateCause
from pyracast.notifications.models import NotificationDelivery
from pyracast.notifications.preparation import overlay_record_signature
from pyracast.notifications.reminder_slot import slot_days
from pyracast.notifications.update_assessment import partial_losses
from pyracast.plants.incident_forecasts import overlay_records
from pyracast.plants.issued_forecasts import capacity_rows_for_source
from pyracast.plants.models import IssueVersionReason, MethodIssueVersion, Plant

logger = logging.getLogger(__name__)
_OF_VERSION = {
    IssueVersionReason.OUTAGE_RECORD: UpdateCause.OUTAGE,
    IssueVersionReason.CAPACITY_RECORD: UpdateCause.CAPACITY,
}


def _versions_since(told: PinnedDay, current: PinnedDay) -> Collection[UpdateCause]:
    if current.version is None:
        return ()
    same = told.issue.pk == current.issue.pk
    known = told.version.version_number if same and told.version else 0
    reasons = MethodIssueVersion.objects.filter(
        issue=current.issue,
        version_number__gt=known,
        version_number__lte=current.version.version_number,
    ).values_list("reason", flat=True)
    return {_OF_VERSION[IssueVersionReason(reason)] for reason in reasons}


def _calculation_causes(
    told: PinnedDay, current: PinnedDay, bounds: tuple[datetime, datetime]
) -> set[UpdateCause]:
    causes = set(_versions_since(told, current))
    if told.issue.pk == current.issue.pk:
        return causes
    causes.add(UpdateCause.WEATHER)
    plant_id = current.issue.plant_id
    if partial_losses(plant_id, told, *bounds) != partial_losses(plant_id, current, *bounds):
        causes.add(UpdateCause.OUTAGE)
    if capacity_rows_for_source(told.issue, told.version) != capacity_rows_for_source(
        current.issue, current.version
    ):
        causes.add(UpdateCause.CAPACITY)
    return causes


def _day_causes(
    plant_id: int,
    day: date,
    told_key: tuple[int, int | None],
    told_overlays: list[int],
    bounds: tuple[datetime, datetime],
    now: datetime,
) -> set[UpdateCause]:
    identity = forward_identity(plant_id, day, now)
    if identity is None:
        return set()
    causes: set[UpdateCause] = set()
    if identity.key != told_key:
        days = pinned_days(plant_id, [told_key, identity.key])
        causes |= _calculation_causes(days[told_key], days[identity.key], bounds)
    told = pinned_incidents(plant_id, told_overlays)
    live = overlay_records(plant_id, *bounds, now)
    if overlay_record_signature(told, *bounds) != overlay_record_signature(live, *bounds):
        causes.add(UpdateCause.OUTAGE)
    return causes


def _update_causes(delivery: NotificationDelivery, now: datetime) -> tuple[UpdateCause, ...]:
    prior = NotificationDelivery.objects.defer("prepared_message").get(
        pk=cast(int, delivery.predecessor_id)
    )
    if prior.forecast_complete is not True:
        return (UpdateCause.COMPLETED,)
    plant_id = Plant.objects.values_list("pk", flat=True).get(region_id=delivery.schedule.region_id)
    zone = delivery.schedule.region.timezone
    today, tomorrow = slot_days(delivery)
    causes: set[UpdateCause] = set()
    for day, issue_id, version_id, overlays in (
        (
            today,
            prior.today_issue_id,
            prior.today_issue_version_id,
            prior.today_overlay_revision_ids,
        ),
        (
            tomorrow,
            prior.method_issue_id,
            prior.method_issue_version_id,
            prior.tomorrow_overlay_revision_ids,
        ),
    ):
        start, end = local_day_bounds(day, zone)
        if issue_id is not None and overlays is not None:
            causes |= _day_causes(
                plant_id,
                day,
                (issue_id, version_id),
                cast(list[int], overlays),
                (max(start, now), end),
                now,
            )
    return tuple(sorted(causes))


def limited_update_causes(delivery: NotificationDelivery, now: datetime) -> tuple[UpdateCause, ...]:
    """Call it before the delivery's locks. Without a cause the email leaves all the same."""
    return limited_read(
        lambda: _update_causes(delivery, now),
        (),
        limit=READ_LIMIT,
        logger=logger,
        event="notification_update_causes_failed",
        delivery_id=delivery.pk,
    )
