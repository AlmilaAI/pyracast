from django.db.models import QuerySet

from pyracast.background.lease import RELEASED
from pyracast.notifications.models import (
    NotificationDelivery,
    NotificationDeliveryError,
    NotificationDeliveryStatus,
)

# A known non-send of a delivery cancelled for these reasons is stored cancelled, never retried.
CANCELLING_REASONS = (NotificationDeliveryError.DEFINITION_TRASHED,)


def cancel_open_deliveries(
    deliveries: QuerySet[NotificationDelivery], reason: NotificationDeliveryError
) -> None:
    deliveries.filter(
        status__in=(NotificationDeliveryStatus.PENDING, NotificationDeliveryStatus.RETRY)
    ).update(status=NotificationDeliveryStatus.CANCELLED, last_error=reason, **RELEASED)
    sending = deliveries.filter(status=NotificationDeliveryStatus.SENDING)
    sending.filter(transmit_started_at__isnull=True).update(
        status=NotificationDeliveryStatus.CANCELLED, last_error=reason, **RELEASED
    )
    # Transmission may have begun: the row keeps its lease so the late outcome still lands.
    sending.update(status=NotificationDeliveryStatus.UNCERTAIN, last_error=reason)
