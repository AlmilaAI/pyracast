from datetime import datetime

from django.db import transaction
from django.db.models import Exists, OuterRef, Q, QuerySet

from pyracast.accounts.models import Tenant
from pyracast.notifications.cancellation import OPEN
from pyracast.notifications.models import (
    DeliveryRecipient,
    MailReturn,
    NotificationDelivery,
    UnreachableAddress,
)
from pyracast.notifications.recipients import delivery_recipient_count
from pyracast.notifications.unreachable import forget_unlisted, unlisted_workspaces


def trim_rendered_mail(cutoff: datetime, limit: int) -> int:
    recipients = DeliveryRecipient.objects.filter(delivery_id=OuterRef("pk"))
    due = NotificationDelivery.objects.exclude(OPEN).filter(
        Q(prepared_message__isnull=False) | Q(Exists(recipients)), scheduled_for__lt=cutoff
    )
    return _trim(due, limit) if due.exists() else 0


@transaction.atomic
def _trim(due: QuerySet[NotificationDelivery], limit: int) -> int:
    deliveries = list(
        due.select_for_update(skip_locked=True)
        .only(
            "last_error",
            "update_decision_reason",
            "transmit_started_at",
            "recipient_count",
        )
        .prefetch_related("recipient_rows")
        .order_by("scheduled_for", "pk")[:limit]
    )
    for delivery in deliveries:
        if delivery.recipient_count is None:
            delivery.recipient_count = delivery_recipient_count(delivery)
        delivery.prepared_message = None
    NotificationDelivery.objects.bulk_update(deliveries, ("recipient_count", "prepared_message"))
    ids = [row.pk for row in deliveries]
    # The open entry of an address keeps what its returns said.
    MailReturn.objects.filter(delivery_id__in=ids).delete()
    DeliveryRecipient.objects.filter(delivery_id__in=ids).delete()
    return len(deliveries)


def purge_closed_unreachable(cutoff: datetime, limit: int) -> int:
    due = UnreachableAddress.objects.filter(closed_at__lt=cutoff).order_by("closed_at", "pk")
    ids = list(due.values_list("pk", flat=True)[:limit])
    if ids:
        UnreachableAddress.objects.filter(pk__in=ids).delete()
    return len(ids)


def close_unlisted_addresses(now: datetime, limit: int) -> int:
    """A typed address goes with the last plant that listed it, whose purge holds no lock of the
    workspace, and any address that nobody uses with the last of its emails."""
    tenant_ids = list(unlisted_workspaces()[:limit])
    for tenant_id in tenant_ids:
        with transaction.atomic():
            Tenant.objects.select_for_update().filter(pk=tenant_id).first()
            forget_unlisted(tenant_id, now)
    return len(tenant_ids)
