from datetime import datetime
from enum import IntEnum
from typing import TYPE_CHECKING, TypedDict

from django.db.models import BigIntegerField, Case, Exists, F, OuterRef, Q, QuerySet, Subquery, When
from django.db.models.functions import Cast

from pyracast.accounts.models import (
    EVENT_MAIL,
    PLANT_NOTICE_MAIL,
    ROLE_MAIL,
    WAITING_ACCOUNT_MAIL,
    OutboundMail,
    OutboundMailStatus,
    Tenant,
    WorkspaceAdminChange,
)
from pyracast.accounts.models import (
    OutboundMailKind as Kind,
)
from pyracast.background.lease import claimable
from pyracast.json_transforms import KT
from pyracast.notifications.models import (
    NotificationDelivery,
    NotificationDeliveryStatus,
    ReminderSchedule,
)
from pyracast.plants.models import Plant
from pyracast.regions.models import AuditEvent, active_region

if TYPE_CHECKING:
    from django_stubs_ext import WithAnnotations


class MailScope(TypedDict):
    workspace_key: int | None
    region_key: int | None
    internal_mail: bool


type ScopedMail = WithAnnotations[OutboundMail, MailScope]


WORKSPACE_KINDS = (*EVENT_MAIL, Kind.WORKSPACE_INVITATION)
# A subject distinguishes plant links from changes to a personal sign-in provider.
LINK_KINDS = (Kind.ACCOUNT_CONNECTED, Kind.ACCOUNT_DISCONNECTED)
LINK_MAIL = Q(kind__in=LINK_KINDS, context__has_key="subject_id")
WORKSPACE_MAIL = Q(kind__in=WORKSPACE_KINDS) | LINK_MAIL
WAITING_OUTBOUND = (OutboundMailStatus.PENDING, OutboundMailStatus.RETRY)


class MailTier(IntEnum):
    """Single send order for every mail on the operational mailbox, lowest number first."""

    WAITING_ACCOUNT = 1
    CUSTOMER_FORECAST = 2
    PERSONAL_MAIL = 3
    CUSTOMER_NOTICE = 4
    INTERNAL_FORECAST = 5
    INTERNAL_NOTICE = 6


def mail_tier(kind: str, *, internal: bool = False, installer: bool = False) -> MailTier:
    if kind in WAITING_ACCOUNT_MAIL:
        return MailTier.WAITING_ACCOUNT
    if kind not in WORKSPACE_KINDS and not installer:
        return MailTier.PERSONAL_MAIL
    return MailTier.INTERNAL_NOTICE if internal else MailTier.CUSTOMER_NOTICE


def due_outbound(now: datetime) -> Q:
    return Q(status__in=WAITING_OUTBOUND, available_at__lte=now) | claimable(
        OutboundMailStatus.SENDING, now
    )


def scoped_mail() -> QuerySet[ScopedMail]:
    subject = OuterRef("event_key")
    # Intent subjects are immutable ids. A deleted subject still has to be settled by the worker.
    return (
        OutboundMail.objects.alias(event_key=Cast(KT("context__subject_id"), BigIntegerField()))
        .annotate(
            region_key=Case(
                When(
                    kind__in=PLANT_NOTICE_MAIL,
                    then=Subquery(
                        AuditEvent.objects.filter(pk=OuterRef("audit_event_id")).values("region_id")
                    ),
                ),
                When(
                    kind=Kind.ZERO_PRICE_HOURS,
                    then=Subquery(Plant.objects.filter(pk=subject).values("region_id")),
                ),
                output_field=BigIntegerField(),
            ),
            workspace_key=Case(
                When(LINK_MAIL, then=Cast(KT("context__provider"), BigIntegerField())),
                When(kind=Kind.WORKSPACE_INVITATION, then=F("invitation__tenant_id")),
                When(kind__in=PLANT_NOTICE_MAIL, then=F("tenant_id")),
                When(
                    kind__in=ROLE_MAIL,
                    then=Subquery(
                        WorkspaceAdminChange.objects.filter(pk=subject).values("tenant_id")
                    ),
                ),
                When(
                    kind=Kind.ZERO_PRICE_HOURS,
                    then=Subquery(Plant.objects.filter(pk=subject).values("region__tenant_id")),
                ),
                When(
                    kind__in=(Kind.FIRST_EMAIL_STEP, Kind.ADDRESS_UNREACHABLE), then=F("event_key")
                ),
                When(
                    kind__in=(Kind.FORECAST_RECIPIENT_STOPPED, Kind.FORECAST_STOP_CONFIRMATION),
                    then=Subquery(
                        ReminderSchedule.objects.filter(pk=subject).values("region__tenant_id")
                    ),
                ),
                output_field=BigIntegerField(),
            ),
        )
        .annotate(
            internal_mail=Exists(
                Tenant.objects.filter(pk=OuterRef("workspace_key"), is_internal=True)
            )
        )
    )


def reminders(now: datetime, *, internal: bool) -> QuerySet[NotificationDelivery]:
    return NotificationDelivery.objects.filter(
        active_region("schedule__region__"),
        Q(status__in=(NotificationDeliveryStatus.PENDING, NotificationDeliveryStatus.RETRY))
        | claimable(NotificationDeliveryStatus.SENDING, now),
        available_at__lte=now,
        schedule__region__tenant__is_internal=internal,
    )


def protected_mail_due(now: datetime) -> bool:
    return scoped_mail().filter(due_outbound(now), internal_mail=False).exists()


def preceding_work_due(tier: MailTier, now: datetime) -> bool:
    """Whether a higher tier on the operational mailbox must leave ahead of `tier`."""
    if tier <= MailTier.CUSTOMER_FORECAST:
        return False
    if tier in (MailTier.PERSONAL_MAIL, MailTier.CUSTOMER_NOTICE):
        return reminders(now, internal=False).exists()
    return protected_mail_due(now) or reminders(now, internal=False).exists()
