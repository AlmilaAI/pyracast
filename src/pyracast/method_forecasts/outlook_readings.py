import logging
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta

from pyracast.background.failures import limited_read
from pyracast.incidents.evidence import every_false_zeros
from pyracast.local_time import local_day_bounds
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
from pyracast.plants.compared_hours import actual_interval_evidence
from pyracast.plants.day_overlays import without_false_zeros
from pyracast.plants.history import OutlookReadings
from pyracast.plants.incident_forecasts import KnownOutages
from pyracast.plants.issue_choice import Chosen
from pyracast.plants.models import MethodIssue, Plant
from pyracast.plants.production import native_production_days, plant_today

UNAVAILABLE = OutlookReadings(unavailable=True)
HOUR = timedelta(hours=1)

logger = logging.getLogger(__name__)


def _today_actual_hours(
    plant: Plant, day: date, now: datetime, issue: MethodIssue, known: KnownOutages
) -> tuple[dict[str, object], ...]:
    current = issue.configuration_id == plant.current_configuration_id
    (day_row,) = native_production_days(
        plant, day, day, now, configuration=issue.configuration if current else None
    ).days
    if all(slot.effective is None for slot in day_row.slots):
        return ()
    runs = every_false_zeros(plant.pk, now)
    overlays = {day: known.stops}
    day_row = without_false_zeros(plant, {day: day_row}, runs, overlays, known.losses or ())[day]
    norm_slots = tuple(
        replace(
            slot,
            starts_at=slot.starts_at.astimezone(UTC),
            ends_at=slot.ends_at.astimezone(UTC),
        )
        for slot in day_row.slots
    )
    day_start, day_end = local_day_bounds(day, plant.region.timezone)
    cursor = day_start.astimezone(UTC)
    end_utc = day_end.astimezone(UTC)
    now_utc = now.astimezone(UTC)
    hours: list[dict[str, object]] = []
    while cursor < end_utc:
        next_hour = cursor + HOUR
        if next_hour <= now_utc:
            actual, provisional, _ = actual_interval_evidence(norm_slots, cursor, next_hour)
            if actual is not None:
                hours.append(
                    {
                        "start": cursor,
                        "end": next_hour,
                        "energy_mwh": float(actual),
                        "provisional": provisional,
                    }
                )
        cursor = next_hour
    return tuple(hours)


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
            actual_hours=_today_actual_hours(plant, target_date, now, issue, shown.known)
            if target_date == plant_today(plant, now)
            else (),
        )

    return limited_read(
        read,
        UNAVAILABLE,
        limit=READ_LIMIT,
        logger=logger,
        event="outlook_readings_failed",
        plant_id=plant.pk,
    )
