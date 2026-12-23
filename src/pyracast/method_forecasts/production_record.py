import logging
from datetime import date, datetime, timedelta
from itertools import groupby
from zoneinfo import ZoneInfo

from pyracast.background.failures import log_failure
from pyracast.db import limited_transaction
from pyracast.incidents.evidence import select_incidents
from pyracast.metering.code_state import is_operator_hold
from pyracast.metering.models import EpiasConnection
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


def old_production_day(plant: Plant, now: datetime) -> date | None:
    """The day of the plant's newest production reading, once a newer file is worth asking for.
    Call it outside a transaction: a read that fails or takes too long costs only the day."""
    try:
        with limited_transaction(READ_LIMIT):
            return _old_day(plant, now)
    except Exception as error:
        log_failure(logger, "old_production_read_failed", error, plant_id=plant.pk)
        return None


def _old_day(plant: Plant, now: datetime) -> date | None:
    configuration = plant.current_configuration
    if configuration is None or _has_automatic_meter(plant, configuration):
        return None
    newest = _newest_uploaded_day(plant, configuration, now)
    if newest is None or not _is_old(newest, plant_today(plant, now)) or _stands_still(plant, now):
        return None
    return newest


def _has_automatic_meter(plant: Plant, configuration: PlantConfiguration) -> bool:
    if configuration.measurement_basis != MeasurementBasis.NET_EXPORT:
        return False
    connection = EpiasConnection.objects.filter(plant=plant).first()
    return connection is not None and (connection.enabled or is_operator_hold(connection))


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
