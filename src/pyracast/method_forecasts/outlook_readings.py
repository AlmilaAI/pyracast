import logging
from datetime import date, datetime

from pyracast.background.failures import limited_read
from pyracast.method_forecasts.issue_basis import safe_latest_usable_production_day
from pyracast.method_forecasts.production_record import (
    METERED,
    READ_LIMIT,
    RecordSource,
    production_record,
)
from pyracast.method_forecasts.readiness import forecast_wait_reasons
from pyracast.plants.history import OutlookReadings
from pyracast.plants.issue_choice import Chosen
from pyracast.plants.models import Plant

UNAVAILABLE = OutlookReadings(unavailable=True)

logger = logging.getLogger(__name__)


def outlook_readings(
    plant: Plant, now: datetime, target_date: date, shown: Chosen | None, *, coming: bool
) -> OutlookReadings:
    """Call it outside a transaction: once a read fails or takes too long, no other is tried."""
    record = production_record(plant, now) if coming and shown else METERED
    if record.source is RecordSource.UNREAD:
        return UNAVAILABLE

    def read() -> OutlookReadings:
        if shown is None or shown.issue is None:
            reasons = forecast_wait_reasons(plant, now, target_date) if coming else ()
            return OutlookReadings(forecast_reasons=reasons)
        return OutlookReadings(
            latest_usable_day=safe_latest_usable_production_day(shown.issue, shown.version),
            production_by_upload=record.source is RecordSource.UPLOAD,
            old_production_day=record.old_day,
        )

    return limited_read(
        read,
        UNAVAILABLE,
        limit=READ_LIMIT,
        logger=logger,
        event="outlook_readings_failed",
        plant_id=plant.pk,
    )
