from datetime import datetime

from django.db import transaction
from django.db.models import Exists, OuterRef, Q

from pyracast.notifications.cancellation import OPEN
from pyracast.notifications.models import DeliveryRecipient, NotificationDelivery
from pyracast.notifications.recipients import delivery_recipient_count


@transaction.atomic
def trim_rendered_mail(cutoff: datetime, limit: int) -> int:
    recipients = DeliveryRecipient.objects.filter(delivery_id=OuterRef("pk"))
    deliveries = list(
        NotificationDelivery.objects.select_for_update(skip_locked=True)
        .exclude(OPEN)
        .filter(Q(prepared_message__isnull=False) | Q(Exists(recipients)), scheduled_for__lt=cutoff)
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
    DeliveryRecipient.objects.filter(delivery_id__in=[row.pk for row in deliveries]).delete()
    return len(deliveries)
