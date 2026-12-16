from datetime import datetime
from typing import TYPE_CHECKING, TypedDict

from django.db.models import BigIntegerField, Case, Exists, F, OuterRef, Q, QuerySet, Subquery, When
from django.db.models.functions import Cast

from pyracast.accounts.models import (
    EVENT_MAIL,
    OutboundMail,
    Tenant,
    WorkspaceAdminChange,
)
from pyracast.accounts.models import (
    OutboundMailKind as Kind,
)
from pyracast.background.lease import claimable
from pyracast.json_transforms import KT
from pyracast.notifications.models import NotificationDelivery, NotificationDeliveryStatus
from pyracast.regions.models import AuditEvent, Region, active_region

if TYPE_CHECKING:
    from django_stubs_ext import WithAnnotations


class MailScope(TypedDict):
    workspace_key: int | None
    region_key: int | None
    internal_mail: bool


type ScopedMail = WithAnnotations[OutboundMail, MailScope]


WORKSPACE_KINDS = (*EVENT_MAIL, Kind.WORKSPACE_INVITATION)


def scoped_mail() -> QuerySet[ScopedMail]:
    subject = OuterRef("event_key")
    # Intent subjects are immutable ids. A deleted subject still has to be settled by the worker.
    return (
        OutboundMail.objects.alias(event_key=Cast(KT("context__subject_id"), BigIntegerField()))
        .annotate(
            region_key=Case(
                When(kind=Kind.PURGE_WARNING, then=F("event_key")),
                When(
                    kind__in=(Kind.PLANT_APPROVED, Kind.PLANT_REJECTED, Kind.PLANT_SUSPENDED),
                    then=Subquery(AuditEvent.objects.filter(pk=subject).values("region_id")),
                ),
                output_field=BigIntegerField(),
            ),
            workspace_key=Case(
                When(kind=Kind.WORKSPACE_INVITATION, then=F("invitation__tenant_id")),
                When(
                    kind=Kind.PURGE_WARNING,
                    then=Subquery(Region.objects.filter(pk=subject).values("tenant_id")),
                ),
                When(
                    kind__in=(Kind.WORKSPACE_ADMIN_ASSIGNED, Kind.WORKSPACE_ADMIN_RELEASED),
                    then=Subquery(
                        WorkspaceAdminChange.objects.filter(pk=subject).values("tenant_id")
                    ),
                ),
                When(
                    kind__in=EVENT_MAIL,
                    then=Subquery(
                        AuditEvent.objects.filter(pk=subject).values("region__tenant_id")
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
