from datetime import timedelta

from django.contrib.admin.models import CHANGE, LogEntry
from django.contrib.auth.models import User
from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import PermissionDenied
from django.db.models import Model
from django.utils.translation import gettext as _

from pyracast.accounts.authorization import lock_platform_operator
from pyracast.accounts.support import has_live_support_visit
from pyracast.errors import ConflictError, DomainError, ErrorCode

CONTROL_REASON_MAX_LENGTH = 500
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


def audit_market_control(operator: User, resource: Model, public_name: str, message: str) -> None:
    LogEntry.objects.create(
        user=operator,
        content_type=ContentType.objects.get_for_model(resource),
        object_id=str(resource.pk),
        object_repr=public_name,
        action_flag=CHANGE,
        change_message=message,
    )
