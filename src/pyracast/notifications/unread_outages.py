import logging
from datetime import datetime

from django.db import DatabaseError

from pyracast.background.clock import Clock
from pyracast.background.failures import log_failure
from pyracast.notifications.models import NotificationDelivery
from pyracast.notifications.preparation import read_outages
from pyracast.notifications.update_delivery import WAITING
from pyracast.stored_data import DamagedStoredDataError

logger = logging.getLogger(__name__)


class UnreadOutages:
    """When this process last could not read the outages. An email that was due by then looks
    first, within a short limit, instead of waiting for the same tables in full; one due later
    reads them as usual. A damaged record is its own plant's alone and is not remembered."""

    def __init__(self) -> None:
        self._found_at: datetime | None = None

    def found_by(self, delivery: NotificationDelivery, clock: Clock) -> bool:
        fault = _fault(delivery, clock.now())
        if isinstance(fault, DatabaseError):
            self._found_at = clock.now()
        return fault is not None

    def met_by(self, delivery_id: int, clock: Clock) -> bool:
        if self._found_at is None:
            return False
        delivery = (
            NotificationDelivery.objects.select_related("schedule__region")
            .defer("prepared_message")
            .filter(pk=delivery_id, status__in=WAITING, available_at__lte=self._found_at)
            .first()
        )
        return delivery is not None and _fault(delivery, clock.now()) is not None


def _fault(delivery: NotificationDelivery, now: datetime) -> Exception | None:
    try:
        read_outages(delivery, now)
    except (DatabaseError, DamagedStoredDataError) as error:
        log_failure(logger, "notification_outages_unreadable", error, delivery_id=delivery.pk)
        return error
    return None
