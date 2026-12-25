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
from pyracast.method_forecasts.readiness import (
    files_not_counted_yet,
    forecast_wait_reasons,
    shown_forecast_reasons,
)
from pyracast.plants.history import OutlookReadings
from pyracast.plants.issue_choice import Chosen
from pyracast.plants.models import Plant

UNAVAILABLE = OutlookReadings(unavailable=True)

logger = logging.getLogger(__name__)


def outlook_readings(
    plant: Plant, now: datetime, target_date: date, shown: Chosen | None, *, coming: bool
) -> OutlookReadings:
    """Call it outside a transaction: once a read fails or takes too long, no other is tried."""
    issue = shown.issue if shown else None
    if issue is None and not coming:
        return OutlookReadings()
    record = production_record(plant, now) if coming and issue else METERED
    if record.source is RecordSource.UNREAD:
        return UNAVAILABLE

    def read() -> OutlookReadings:
        if shown is None or issue is None:
            return OutlookReadings(forecast_reasons=forecast_wait_reasons(plant, now, target_date))
        by_upload = record.source is RecordSource.UPLOAD
        return OutlookReadings(
            latest_usable_day=safe_latest_usable_production_day(issue, shown.version),
            production_by_upload=by_upload,
            has_confirmed_file=by_upload
            and files_not_counted_yet(now).filter(plant=plant).exists(),
            old_production_day=record.old_day,
            forecast_reasons=shown_forecast_reasons(issue, shown.version) if coming else (),
        )

    return limited_read(
        read,
        UNAVAILABLE,
        limit=READ_LIMIT,
        logger=logger,
        event="outlook_readings_failed",
        plant_id=plant.pk,
    )
