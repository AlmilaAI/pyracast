from dataclasses import dataclass
from datetime import datetime, timedelta

from django.db.models import Count, DateTimeField, ExpressionWrapper, F, Min, Model, Q, QuerySet
from django.db.models.functions import Coalesce

from pyracast.accounts.models import OutboundMail, OutboundMailStatus
from pyracast.notifications import jobs, outbox
from pyracast.notifications.models import NotificationDelivery, NotificationDeliveryStatus


@dataclass(frozen=True, slots=True)
class TransmittingMail:
    count: int
    # The oldest transmit marker, or the claim of a mail not yet marked.
    since: datetime | None


def transmitting_mail(now: datetime) -> TransmittingMail:
    """Mail a restart could cut, by its state alone: marked as being transmitted, or on a live
    lease whose sender may still mark it. A sender checks its lease under the row lock before it
    marks, so an unmarked mail past its lease can no longer begin; an uncertain mail is already
    stored as not known whether sent."""
    found = [
        _in_flight(
            NotificationDelivery.objects.all(),
            NotificationDeliveryStatus.SENDING,
            jobs.LEASE_DURATION,
            now,
        ),
        _in_flight(
            OutboundMail.objects.all(), OutboundMailStatus.SENDING, outbox.LEASE_DURATION, now
        ),
    ]
    begun = [since for _, since in found if since is not None]
    return TransmittingMail(sum(count for count, _ in found), min(begun, default=None))


def _in_flight[Row: Model](
    rows: QuerySet[Row], sending: str, lease: timedelta, now: datetime
) -> tuple[int, datetime | None]:
    claimed = ExpressionWrapper(F("lease_expires_at") - lease, output_field=DateTimeField())
    found = rows.filter(
        Q(transmit_started_at__isnull=False) | Q(lease_expires_at__gt=now), status=sending
    ).aggregate(count=Count("pk"), since=Min(Coalesce("transmit_started_at", claimed)))
    return found["count"], found["since"]
