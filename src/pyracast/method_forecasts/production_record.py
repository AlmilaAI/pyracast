import logging
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from enum import Enum
from itertools import groupby
from zoneinfo import ZoneInfo

from pyracast.background.failures import log_failure
from pyracast.db import limited_transaction
from pyracast.incidents.evidence import select_incidents
from pyracast.metering.code_state import is_operator_hold
from pyracast.metering.models import EpiasConnection
from pyracast.plants.measurements import latest_provider_day
from pyracast.plants.models import (
    MeasurementBasis,
    ObservationQuality,
    Plant,
    PlantConfiguration,
    ProductionObservation,
)
from pyracast.plants.observations import effective_entries, manual_observation_scope
from pyracast.plants.production import plant_today

# From this age the forecast is measurably weaker; the summer months lose it sooner.
OLD_RECORD_AGE = timedelta(days=14)
OLD_RECORD_AGE_IN_SUMMER = timedelta(days=10)
SUMMER_MONTHS = range(6, 10)
READ_LIMIT = timedelta(seconds=2)

logger = logging.getLogger(__name__)


class RecordSource(Enum):
    METER = "meter"
    UPLOAD = "upload"
    UNREAD = "unread"


@dataclass(frozen=True, slots=True)
class ProductionRecord:
    """`old_day` is the day of the newest reading, once a newer file is worth asking for."""

    source: RecordSource
    old_day: date | None = None


METERED = ProductionRecord(RecordSource.METER)
UNREAD = ProductionRecord(RecordSource.UNREAD)


def production_record(plant: Plant, now: datetime) -> ProductionRecord:
    """Call it outside a transaction: a read that fails or takes too long gives `UNREAD`."""
    try:
        with limited_transaction(READ_LIMIT):
            return _read_record(plant, now)
    except Exception as error:
        log_failure(logger, "old_production_read_failed", error, plant_id=plant.pk)
        return UNREAD


def production_record_payload(plant: Plant, now: datetime) -> dict[str, object]:
    record = production_record(plant, now)
    return {
        "production_by_upload": record.source is RecordSource.UPLOAD,
        "old_production_day": record.old_day,
    }


def _read_record(plant: Plant, now: datetime) -> ProductionRecord:
    """A plant that never uploaded a usable reading counts as metered, its connection ended or
    not."""
    configuration = plant.current_configuration
    if configuration is None:
        return METERED
    connection = _meter_connection(plant, configuration)
    if connection is not None and (connection.enabled or is_operator_hold(connection)):
        return METERED
    newest = _newest_uploaded_day(plant, configuration, now)
    if newest is None:
        return METERED
    today = plant_today(plant, now)
    if connection is not None and _is_old(newest, today):
        newest = latest_provider_day(plant, newest, now) or newest
    asked = _is_old(newest, today) and not _stands_still(plant, now)
    return ProductionRecord(RecordSource.UPLOAD, newest if asked else None)


def _meter_connection(plant: Plant, configuration: PlantConfiguration) -> EpiasConnection | None:
    if configuration.measurement_basis != MeasurementBasis.NET_EXPORT:
        return None
    return EpiasConnection.objects.filter(plant=plant).first()


def _newest_uploaded_day(
    plant: Plant, configuration: PlantConfiguration, now: datetime
) -> date | None:
    entries = (
        ProductionObservation.objects.filter(
            manual_observation_scope(plant.pk, configuration.measurement_basis),
            is_current=True,
            is_reverted=False,
            ends_at__lte=now,
        )
        .only("code_run", "starts_at", "ends_at", "quality", "is_reverted")
        .order_by("-starts_at")
    )
    timezone = ZoneInfo(plant.region.timezone)
    days = groupby(entries.iterator(500), lambda row: row.starts_at.astimezone(timezone).date())
    return next(
        (
            day
            for day, rows in days
            if any(row.quality != ObservationQuality.INVALID for row in effective_entries(rows))
        ),
        None,
    )


def _is_old(newest: date, today: date) -> bool:
    # A record that grew old in September stays old in October, until a newer file arrives.
    summer_limit = newest + OLD_RECORD_AGE_IN_SUMMER
    in_summer = summer_limit.month in SUMMER_MONTHS or today.month in SUMMER_MONTHS
    return today >= (summer_limit if in_summer else newest + OLD_RECORD_AGE)


def _stands_still(plant: Plant, now: datetime) -> bool:
    return any(
        incident.stops_plant
        for incident in select_incidents(plant.pk, now, now + timedelta(minutes=1), now)
    )
