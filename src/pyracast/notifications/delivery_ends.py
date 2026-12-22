from collections.abc import Iterable

from django.db.models import Q

from pyracast.notifications.models import (
    NotificationDelivery,
    NotificationDeliveryError,
    NotificationDeliveryStatus,
)

_OPEN = (
    NotificationDeliveryStatus.PENDING,
    NotificationDeliveryStatus.RETRY,
    NotificationDeliveryStatus.SENDING,
)

# An email the reader has or may have: never sent again, and what a later one is compared with.
MAY_HAVE_ARRIVED = Q(
    status__in=(NotificationDeliveryStatus.SENT, NotificationDeliveryStatus.UNCERTAIN),
    transmit_started_at__isnull=False,
)
# The one end of a regular email that the same day can undo.
SKIPPED_AS_PROVISIONAL = Q(
    gate="",
    status=NotificationDeliveryStatus.SKIPPED,
    last_error=NotificationDeliveryError.PROVISIONAL_FORECAST,
)


def latest_update(updates: Iterable[NotificationDelivery]) -> NotificationDelivery | None:
    """Of one gate's updates the open one, otherwise the newest."""
    return max(updates, key=lambda row: (row.status in _OPEN, row.pk), default=None)


def holds_gate(update: NotificationDelivery) -> bool:
    """Open, or skipped on purpose. After any other end the gate takes a newer change."""
    return update.status in (*_OPEN, NotificationDeliveryStatus.SKIPPED)


def superseded(delivery: NotificationDelivery) -> bool:
    """A later update went out in its place or holds its gate, so a late refusal ends it."""
    return NotificationDelivery.objects.filter(
        Q(transmit_started_at__isnull=False) | Q(gate=delivery.gate, status__in=_OPEN),
        predecessor_id=delivery.pk,
    ).exists()
