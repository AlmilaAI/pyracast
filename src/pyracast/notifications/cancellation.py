from datetime import datetime

from django.db.models import Q, QuerySet

from pyracast.background.lease import RELEASED
from pyracast.notifications.models import (
    NotificationDelivery,
    NotificationDeliveryError,
    NotificationDeliveryStatus,
)
from pyracast.notifications.send_window import delivery_closed

# A known non-send of a delivery cancelled for these reasons is stored cancelled, never retried.
CANCELLING_REASONS = (
    NotificationDeliveryError.DEFINITION_TRASHED,
    NotificationDeliveryError.CANCELLED_BY_SETTINGS_CHANGE,
)
# An uncertain delivery still holding its lease can yet receive its late outcome.
OPEN = Q(
    status__in=(
        NotificationDeliveryStatus.PENDING,
        NotificationDeliveryStatus.RETRY,
        NotificationDeliveryStatus.SENDING,
    )
) | Q(status=NotificationDeliveryStatus.UNCERTAIN, lease_token__isnull=False)


def _possibly_sent(delivery: NotificationDelivery) -> bool:
    return delivery.status == NotificationDeliveryStatus.UNCERTAIN or (
        delivery.status == NotificationDeliveryStatus.SENDING
        and delivery.transmit_started_at is not None
    )


def _reached(delivery: NotificationDelivery, now: datetime) -> bool:
    # Past its local day a late refusal cannot retry: an interrupted send keeps its reason.
    return delivery.status != NotificationDeliveryStatus.UNCERTAIN or not delivery_closed(
        delivery, now
    )


def cancel_open_deliveries(
    deliveries: QuerySet[NotificationDelivery], reason: NotificationDeliveryError, now: datetime
) -> None:
    """Locks the open deliveries first and decides each on the version it holds, so an outcome
    the worker commits meanwhile, which locks only the delivery, is decided too. `now` is the
    moment of the save or the trash, never a later reading of the clock."""
    locked = [
        delivery
        for delivery in deliveries.filter(OPEN)
        .select_for_update(of=("self",))
        .select_related("schedule__region")
        .order_by("pk")
        .only(
            "pk",
            "status",
            "transmit_started_at",
            "scheduled_for",
            "gate",
            "target_date",
            "cutoff_at",
            "schedule__region__timezone",
        )
        if _reached(delivery, now)
    ]
    possibly_sent = [delivery.pk for delivery in locked if _possibly_sent(delivery)]
    unsent = [delivery.pk for delivery in locked if not _possibly_sent(delivery)]
    NotificationDelivery.objects.filter(pk__in=unsent).update(
        status=NotificationDeliveryStatus.CANCELLED, last_error=reason, **RELEASED
    )
    # Transmission may have begun: the lease stays so the late outcome still lands.
    NotificationDelivery.objects.filter(pk__in=possibly_sent).update(
        status=NotificationDeliveryStatus.UNCERTAIN, last_error=reason
    )
