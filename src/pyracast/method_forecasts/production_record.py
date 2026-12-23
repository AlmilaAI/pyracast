from dataclasses import dataclass
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from django.db.models import Exists, OuterRef

from pyracast.forecasts.faults import DamagedStoredDataError, log_fault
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
from pyracast.plants.observations import manual_observation_scope
from pyracast.plants.production import plant_today

# From this age the forecast is measurably weaker; the summer months lose it sooner.
OLD_RECORD_AGE = timedelta(days=14)
OLD_RECORD_AGE_IN_SUMMER = timedelta(days=10)
SUMMER_MONTHS = range(6, 10)


@dataclass(frozen=True, slots=True)
class UploadedRecord:
    """`old_day` is the day of the newest reading, once a newer file is worth asking for."""

    old_day: date | None


def uploaded_record(plant: Plant, now: datetime) -> UploadedRecord | None:
    """None when the production comes by itself or no usable reading was ever uploaded."""
    configuration = plant.current_configuration
    if configuration is None or _has_automatic_meter(plant, configuration):
        return None
    newest = _newest_uploaded_day(plant, configuration, now)
    today = plant_today(plant, now)
    if newest is None:
        return None
    if not _is_old(newest, today):
        return UploadedRecord(None)
    try:
        return UploadedRecord(None if _stands_still(plant, now) else newest)
    except DamagedStoredDataError as damage:
        log_fault("plant", plant.pk, today, "old_production", damage)
        return UploadedRecord(None)


def uploaded_record_payload(plant: Plant, now: datetime) -> dict[str, object]:
    record = uploaded_record(plant, now)
    return {
        "production_by_upload": record is not None,
        "old_production_day": record.old_day if record else None,
    }


def _has_automatic_meter(plant: Plant, configuration: PlantConfiguration) -> bool:
    if configuration.measurement_basis != MeasurementBasis.NET_EXPORT:
        return False
    connection = EpiasConnection.objects.filter(plant=plant).first()
    return connection is not None and (connection.enabled or is_operator_hold(connection))


def _newest_uploaded_day(
    plant: Plant, configuration: PlantConfiguration, now: datetime
) -> date | None:
    entries = ProductionObservation.objects.filter(
        manual_observation_scope(plant.pk, configuration.measurement_basis),
        is_current=True,
        is_reverted=False,
        ends_at__lte=now,
    )
    # As in effective_entries: an entry of a later code run, whatever its quality, replaces it.
    replacements = entries.filter(
        code_run__gt=OuterRef("code_run"),
        starts_at__lt=OuterRef("ends_at"),
        ends_at__gt=OuterRef("starts_at"),
    )
    newest = (
        entries.exclude(Exists(replacements))
        .exclude(quality=ObservationQuality.INVALID)
        .order_by("-starts_at")
        .values_list("starts_at", flat=True)
        .first()
    )
    return newest.astimezone(ZoneInfo(plant.region.timezone)).date() if newest else None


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
