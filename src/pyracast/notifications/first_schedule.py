from collections.abc import Iterator
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum

from django.contrib.auth.models import User
from django.db.models import QuerySet

from pyracast.accounts.event_mail import reachable_administrators, recipient_language
from pyracast.accounts.models import Membership
from pyracast.notifications.eligibility import awaits_first_approval
from pyracast.notifications.models import ReminderRecipient, ReminderSchedule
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
from pyracast.outreach.people import own_address
from pyracast.regions.models import AuditAction, AuditEvent, Region


def is_first_approval(region: Region) -> bool:
    """Of an approval that is already recorded."""
    return AuditEvent.objects.filter(region=region, action=AuditAction.REGION_APPROVED).count() == 1


class FirstReader(StrEnum):
    CREATOR = "creator"
    ADMINISTRATOR = "administrator"


@dataclass(frozen=True)
class FirstEmail:
    reader: FirstReader
    user: User
    recipients: Resolved


def _creators(region: Region) -> QuerySet[Membership]:
    """Empty for a plant we added for the company in a support visit."""
    return Membership.objects.filter(
        tenant_id=region.tenant_id,
        user__in=AuditEvent.objects.filter(region=region, action=AuditAction.REGION_CREATED).values(
            "actor"
        ),
    ).select_related("user")


def _readers(region: Region) -> Iterator[tuple[FirstReader, Membership]]:
    for creator in _creators(region):
        yield FirstReader.CREATOR, creator
    for administrator in reachable_administrators(region.tenant_id):
        if not own_address(administrator.user.email):
            yield FirstReader.ADMINISTRATOR, administrator


def first_email(region: Region) -> FirstEmail | None:
    """Whom the plant's first approval switches the forecast email on for: the member who added
    it, else the company's own administrator; `None` for nobody. A saved schedule, also one that
    is off, is the workspace's own choice."""
    if region.tenant.is_internal or ReminderSchedule.objects.filter(region=region).exists():
        return None
    members = workspace(region.tenant_id)
    for reader, membership in _readers(region):
        for member in members.members:
            if membership.pk not in member.memberships:
                continue
            planned = planned_recipients(members, [], [member.address])
            recipients = Resolved(planned, members, effective(False, planned, members, stopped=()))
            if not list_refusal(recipients, recipient_limit()):
                return FirstEmail(reader, membership.user, recipients)
    return None


def nobody_to_mail(region: Region) -> bool:
    """A company's plant whose first approval would leave the forecast email off."""
    return (
        not region.tenant.is_internal
        and awaits_first_approval(region)
        and not ReminderSchedule.objects.filter(region=region).exists()
        and first_email(region) is None
    )


def mails_its_creator(schedule: ReminderSchedule) -> bool:
    return ReminderRecipient.objects.filter(
        schedule=schedule, ties__membership_id__in=[row.pk for row in _creators(schedule.region)]
    ).exists()


def start_forecast_email(approver: User, region: Region, now: datetime) -> None:
    """`configured_by` stays empty until someone saves the settings."""
    if not is_first_approval(region) or (start := first_email(region)) is None:
        return
    schedule = ReminderSchedule.objects.create(
        region=region,
        enabled=True,
        effective_from=now,
        language=recipient_language(start.user),
        revision=1,
    )
    store_recipients(
        schedule, [], start.recipients.explicit, selected_roles=[NO_CHOICE], stored_roles=[]
    )
    record_schedule_update(approver, schedule, start.recipients)
