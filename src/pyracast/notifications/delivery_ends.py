from collections.abc import Iterable
from datetime import datetime, timedelta

from django.db.models import Q

from pyracast.notifications.models import (
    PAUSED_DELIVERY_ERRORS,
    NotificationDelivery,
    NotificationDeliveryError,
    NotificationDeliveryStatus,
)

OPEN_STATUSES = (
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


def outages_unchecked(now: datetime) -> Q:
    """The last day's emails that left with the outages their forecast was issued with, while
    nobody has read the outages since."""
    return MAY_HAVE_ARRIVED & Q(
        scheduled_for__gt=now - timedelta(days=1),
        tomorrow_served_minutes__isnull=False,
        tomorrow_overlay_revision_ids__isnull=True,
    )


def latest_update(updates: Iterable[NotificationDelivery]) -> NotificationDelivery | None:
    """Of one gate's updates the open one, otherwise the newest."""
    return max(updates, key=lambda row: (row.status in OPEN_STATUSES, row.pk), default=None)


def holds_gate(update: NotificationDelivery) -> bool:
    """Open, or skipped on purpose. After any other end, also a skip for its recipient list,
    the gate takes a newer change."""
    if update.status == NotificationDeliveryStatus.SKIPPED:
        return update.last_error not in PAUSED_DELIVERY_ERRORS
    return update.status in OPEN_STATUSES


def last_told_of_today(mail: NotificationDelivery) -> NotificationDelivery | None:
    """The email itself or the last one before it that carried today's forecast."""
    while (
        mail.today_issue_id is None
        or mail.today_overlay_revision_ids is None
        or mail.today_served_minutes is None
    ):
        if mail.predecessor_id is None:
            return None
        mail = NotificationDelivery.objects.defer("prepared_message").get(pk=mail.predecessor_id)
    return mail


def superseded(delivery: NotificationDelivery) -> bool:
    """A later update went out in its place or holds its gate, so a late refusal ends it."""
    return NotificationDelivery.objects.filter(
        Q(transmit_started_at__isnull=False) | Q(gate=delivery.gate, status__in=OPEN_STATUSES),
        predecessor_id=delivery.pk,
    ).exists()
