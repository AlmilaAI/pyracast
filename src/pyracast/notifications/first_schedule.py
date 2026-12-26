from datetime import datetime

from django.contrib.auth.models import User

from pyracast.accounts.event_mail import recipient_language
from pyracast.accounts.models import Membership
from pyracast.notifications.models import ReminderSchedule
from pyracast.notifications.operations import (
    list_refusal,
    recipient_limit,
    record_schedule_update,
)
from pyracast.notifications.recipients import (
    NO_CHOICE,
    Resolved,
    effective,
    planned_recipients,
    store_recipients,
    workspace,
)
from pyracast.regions.models import AuditAction, AuditEvent, Region


def is_first_approval(region: Region) -> bool:
    """Of an approval that is already recorded."""
    return AuditEvent.objects.filter(region=region, action=AuditAction.REGION_APPROVED).count() == 1


def start_forecast_email(approver: User, region: Region, now: datetime) -> None:
    """At a plant's first approval, switches the forecast email on for the person who added it. A
    saved schedule, also one that is off, is the workspace's own choice. `configured_by` stays
    empty until someone saves the settings."""
    if (
        region.tenant.is_internal
        or not is_first_approval(region)
        or ReminderSchedule.objects.filter(region=region).exists()
    ):
        return
    creator = (
        Membership.objects.filter(
            tenant_id=region.tenant_id,
            user__in=AuditEvent.objects.filter(
                region=region, action=AuditAction.REGION_CREATED
            ).values("actor"),
        )
        .select_related("user")
        .first()
    )
    members = workspace(region.tenant_id)
    address = next(
        (
            member.address
            for member in members.members
            if creator is not None and creator.pk in member.memberships
        ),
        None,
    )
    if creator is None or address is None:
        return
    planned = planned_recipients(members, [], [address])
    resolved = Resolved(planned, members, effective(False, planned, members, stopped=()))
    if list_refusal(resolved, recipient_limit()):
        return
    schedule = ReminderSchedule.objects.create(
        region=region,
        enabled=True,
        effective_from=now,
        language=recipient_language(creator.user),
        revision=1,
    )
    store_recipients(schedule, [], planned, selected_roles=[NO_CHOICE], stored_roles=[])
    record_schedule_update(approver, schedule, resolved)
