from django.db import transaction
from django.utils import timezone
from django.utils.translation import gettext as _

from pyracast.errors import ConflictError, ErrorCode
from pyracast.metering.collection_models import (
    OPEN,
    CheckReason,
    CollectionState,
    MeterCollection,
    MeterIncident,
    MeterPeriod,
    MeterRequirement,
    MeterSubscription,
    RequirementState,
)
from pyracast.metering.market_controls import (
    RECHECK_WAIT,
    audit_market_control,
    locked_market_operator,
    validate_control_reason,
)
from pyracast.metering.requirements import account_repair, reopen_collection


def _public_name(feed: MeterCollection) -> str:
    return f"{feed.eic} {feed.source_kind} {feed.provider_plant_id}"


@transaction.atomic
def set_collection_active(
    operator_id: int, collection_id: int, *, active: bool, expected_version: int, reason: str
) -> None:
    operator = locked_market_operator(operator_id)
    reason = validate_control_reason(reason)
    feed = MeterCollection.objects.select_for_update().get(pk=collection_id)
    if feed.state_version != expected_version:
        raise ConflictError(
            ErrorCode.CONFLICT,
            _("This feed changed before your action was saved. Reload and try again."),
        )
    if feed.status == CollectionState.BLOCKED_DIRECTORY:
        raise ConflictError(ErrorCode.CONFLICT, _("This feed is paused."))
    if active == (feed.status == CollectionState.ACTIVE):
        raise ConflictError(
            ErrorCode.CONFLICT,
            _("Collection is already active.") if active else _("Collection is already stopped."),
        )
    now = timezone.now()
    if active:
        reopen_collection(feed, now)
    else:
        if MeterSubscription.objects.filter(collection=feed, active=True).exists():
            raise ConflictError(
                ErrorCode.CONFLICT,
                _("This feed still serves an active plant and cannot be stopped."),
            )
        feed.status = CollectionState.STOPPED
        feed.stopped_at = now
        feed.stopped_reason = reason
        feed.state_version += 1
        feed.save()
        pending = MeterRequirement.objects.filter(
            period__collection=feed, status=RequirementState.PENDING
        )
        for req in pending.filter(reason=CheckReason.REPAIR).select_related(
            "period", "period__collection"
        ):
            account_repair(req, now)
        pending.update(status=RequirementState.SUPERSEDED, dispatched_at=None)
    action = "Reopened" if active else "Stopped"
    audit_market_control(operator, feed, _public_name(feed), f"{action} collection. {reason}")


@transaction.atomic
def recheck_incident(operator_id: int, incident_id: int) -> bool:
    operator = locked_market_operator(operator_id)
    hint = MeterIncident.objects.get(pk=incident_id)
    feed = MeterCollection.objects.select_for_update().get(pk=hint.collection_id)
    if feed.status != CollectionState.ACTIVE:
        raise ConflictError(ErrorCode.CONFLICT, _("This feed is paused."))
    if hint.period_id is None:
        raise ConflictError(
            ErrorCode.CONFLICT, _("Directory incidents have no meter period to check.")
        )
    period = MeterPeriod.objects.select_for_update().get(pk=hint.period_id, collection=feed)
    checks = MeterRequirement.objects.filter(period=period)
    pending = checks.filter(status__in=OPEN).exists()
    incident = MeterIncident.objects.select_for_update().get(pk=incident_id)
    if incident.resolved_at is not None:
        raise ConflictError(ErrorCode.CONFLICT, _("This incident is already resolved."))
    previous = checks.filter(reason=CheckReason.INCIDENT)
    now = timezone.now()
    if pending or previous.filter(scheduled_for__gt=now - RECHECK_WAIT).exists():
        return False
    checks.create(
        period=period,
        check_key=f"incident:{incident.pk}:recheck:{previous.count() + 1}",
        reason=CheckReason.INCIDENT,
        scheduled_for=now,
        available_at=now,
    )
    audit_market_control(
        operator, feed, _public_name(feed), f"Requested a check for incident {incident.pk}."
    )
    return True
