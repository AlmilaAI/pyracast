import logging
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from enum import Enum
from itertools import groupby
from zoneinfo import ZoneInfo

from django.db.models import Exists, OuterRef, QuerySet

from pyracast.background.failures import limited_read
from pyracast.incidents.evidence import select_incidents
from pyracast.metering.code_state import is_operator_hold
from pyracast.metering.models import EpiasConnection
from pyracast.method_forecasts.readiness import confirmed_open_imports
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
    return limited_read(
        lambda: _read_record(plant, now),
        UNREAD,
        limit=READ_LIMIT,
        logger=logger,
        event="old_production_read_failed",
        plant_id=plant.pk,
    )


def old_upload_days(plants: QuerySet[Plant], now: datetime) -> dict[Plant, date]:
    """The plants whose mail calls the record old. Plants with a live meter cost no read each."""
    live_meter = EpiasConnection.objects.filter(plant_id=OuterRef("pk"), enabled=True)
    others = plants.exclude(
        Exists(live_meter),
        current_configuration__measurement_basis=MeasurementBasis.NET_EXPORT,
    ).select_related("region", "current_configuration")
    records = {plant: production_record(plant, now) for plant in others}
    return {plant: record.old_day for plant, record in records.items() if record.old_day}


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
    asked = (
        _is_old(newest, today)
        and not _stands_still(plant, now)
        and not confirmed_open_imports().filter(plant=plant).exists()
    )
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
