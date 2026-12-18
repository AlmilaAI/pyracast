from datetime import datetime, timedelta

from django.contrib.admin.models import CHANGE, LogEntry
from django.contrib.auth.models import User
from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import PermissionDenied
from django.db import models, transaction
from django.utils import timezone
from django.utils.translation import gettext as _

from pyracast.accounts.authorization import lock_platform_operator, require_platform_admin
from pyracast.accounts.support import has_live_support_visit
from pyracast.errors import ConflictError, DomainError, ErrorCode
from pyracast.metering.models import OfficialSubscription
from pyracast.metering.official_publication_models import (
    CONTROL_REASON_MAX_LENGTH as CONTROL_REASON_MAX_LENGTH,
)
from pyracast.metering.official_publication_models import (
    OPEN_REQUESTS,
    OfficialIncident,
    OfficialRequest,
    OfficialResource,
)

RECHECK_WAIT = timedelta(hours=1)


def validate_control_reason(reason: str) -> str:
    reason = reason.strip()
    if not reason:
        raise DomainError(
            ErrorCode.INVALID_REQUEST, _("Enter a reason before continuing."), field="reason"
        )
    if len(reason) > CONTROL_REASON_MAX_LENGTH:
        raise DomainError(
            ErrorCode.INVALID_REQUEST, _("Reason must be 500 characters or fewer."), field="reason"
        )
    return reason


def locked_market_operator(operator_id: int) -> User:
    operator = lock_platform_operator(operator_id)
    if operator is None:
        raise PermissionDenied
    if has_live_support_visit(operator_id):
        raise ConflictError(
            ErrorCode.CONFLICT,
            _("End the active support visit before changing shared market collection."),
        )
    return operator


def audit_market_control(
    actor: User, target: models.Model, object_repr: str, message: str
) -> LogEntry:
    return LogEntry.objects.create(
        user=actor,
        content_type=ContentType.objects.get_for_model(target),
        object_id=str(target.pk),
        object_repr=object_repr,
        action_flag=CHANGE,
        change_message=message,
    )


def _operator(actor: User) -> User:
    require_platform_admin(actor)
    operator = User.objects.select_for_update(no_key=True).get(pk=actor.pk)
    require_platform_admin(operator)
    return operator


def _resource(resource_id: int, expected_revision: int, state: str) -> OfficialResource:
    resource = OfficialResource.objects.select_for_update().get(pk=resource_id)
    if resource.revision != expected_revision or resource.state != state:
        raise ConflictError(
            ErrorCode.CONFLICT,
            _(
                "This unit's collection state changed before your action was saved. "
                "Reload and try again."
            ),
        )
    return resource


@transaction.atomic
def stop_official_resource(
    resource_id: int, *, actor: User, expected_revision: int, reason: str
) -> OfficialResource:
    operator = _operator(actor)
    resource = _resource(resource_id, expected_revision, "active")
    reason = validate_control_reason(reason)
    if OfficialSubscription.objects.filter(resource=resource, active=True).exists():
        raise ConflictError(
            ErrorCode.CONFLICT,
            _("Cannot stop collection while an active plant mapping subscribes to this unit."),
        )
    resource.state = "stopped"
    resource.stopped_at = timezone.now()
    resource.stopped_by = operator
    resource.stop_reason = reason
    resource.revision += 1
    resource.save()
    OfficialRequest.objects.filter(
        resource=resource, status__in=("pending", "awaiting_publication")
    ).exclude(purpose="recheck").update(status="superseded", finished_at=resource.stopped_at)
    audit_market_control(
        operator,
        resource,
        resource.uevcb_eic,
        f"Stopped unit collection (revision {resource.revision}): {reason}",
    )
    return resource


def reopen_locked_unit(
    resource: OfficialResource, now: datetime, actor: User | None = None, reason: str = ""
) -> None:
    resource.state = "active"
    resource.stopped_at = resource.stopped_by = None
    resource.stop_reason = ""
    resource.reopened_at = now
    resource.reopened_by = actor
    resource.reopen_reason = reason
    resource.reopen_origin = "operator" if actor else "subscriber"
    resource.revision += 1
    resource.save()
    if actor:
        audit_market_control(
            actor,
            resource,
            resource.uevcb_eic,
            f"Reopened unit collection (revision {resource.revision}): {reason}",
        )


@transaction.atomic
def reopen_official_resource(
    resource_id: int, *, actor: User, expected_revision: int, reason: str
) -> OfficialResource:
    operator = _operator(actor)
    resource = _resource(resource_id, expected_revision, "stopped")
    reopen_locked_unit(resource, timezone.now(), operator, validate_control_reason(reason))
    return resource


@transaction.atomic
def recheck_official_incident(
    incident_id: int, *, actor: User, now: datetime | None = None
) -> bool:
    operator = _operator(actor)
    now = now or timezone.now()
    incidents = OfficialIncident.objects.filter(pk=incident_id)
    resource_id = incidents.values_list("resource_id", flat=True).get()
    resource = (
        OfficialResource.objects.select_for_update().get(pk=resource_id) if resource_id else None
    )
    incident = incidents.select_for_update().get()
    if incident.status != "open" or (
        incident.last_recheck_requested_at
        and now < incident.last_recheck_requested_at + RECHECK_WAIT
    ):
        return False
    previous = incident.last_attempt.request
    requests = OfficialRequest.objects.filter(
        scope_key=incident.scope_key, status__in=OPEN_REQUESTS
    )
    requests.filter(status="awaiting_publication").update(status="superseded", finished_at=now)
    _, created = requests.get_or_create(
        scope_key=incident.scope_key,
        defaults={
            "product": incident.product,
            "resource": resource,
            "target_date": incident.target_date,
            "scope_params": previous.scope_params,
            "purpose": "recheck",
            "available_at": now,
        },
    )
    if not created:
        return False
    incident.last_recheck_requested_at = now
    incident.save(update_fields=("last_recheck_requested_at",))
    audit_market_control(
        operator,
        incident,
        resource.uevcb_eic if resource else incident.scope_key,
        f"Requested incident recheck ({incident.kind}, {incident.target_date})",
    )
    return True
