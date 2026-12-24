from datetime import datetime

from pyracast.background.clock import Clock
from pyracast.notifications.models import NotificationDelivery
from pyracast.notifications.preparation import outages_readable
from pyracast.notifications.update_delivery import WAITING


class UnreadOutages:
    """When this process last could not read the outages. A regular email that was due by then
    looks first, within a short limit, instead of waiting for the same tables in full; one due
    later reads them as usual."""

    def __init__(self) -> None:
        self._found_at: datetime | None = None

    def found_by(self, delivery: NotificationDelivery, clock: Clock) -> bool:
        if outages_readable(delivery, clock.now()):
            return False
        self._found_at = clock.now()
        return True

    def met_by(self, delivery_id: int, clock: Clock) -> bool:
        if self._found_at is None:
            return False
        delivery = (
            NotificationDelivery.objects.select_related("schedule__region")
            .defer("prepared_message")
            .filter(pk=delivery_id, gate="", status__in=WAITING, available_at__lte=self._found_at)
            .first()
        )
        return delivery is not None and not outages_readable(delivery, clock.now())
