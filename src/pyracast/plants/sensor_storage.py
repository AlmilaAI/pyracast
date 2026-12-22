from collections.abc import Sequence
from datetime import datetime, timedelta

from pyracast.plants.models import PlantSensorReading, ProductionImportJob, SensorQuantity
from pyracast.plants.production_import_writes import ensure_production_import
from pyracast.plants.sensor_readings import SensorReading, SensorSeries

_QUARTER = timedelta(minutes=15)
_LONGEST_INTERVAL = timedelta(hours=1)


def sensor_readings(
    plant_id: int, quantity: SensorQuantity, start: datetime, end: datetime
) -> list[PlantSensorReading]:
    """Readings that start in the span, marked ones included; an absent interval has no reading."""
    return list(
        PlantSensorReading.objects.filter(
            plant_id=plant_id, quantity=quantity, starts_at__gte=start, starts_at__lt=end
        ).order_by("starts_at")
    )


def _quarters(starts_at: datetime, minutes: int) -> set[datetime]:
    return {starts_at + i * _QUARTER for i in range(minutes // 15)}


def replace_readings(
    job: ProductionImportJob, series: SensorSeries, readings: Sequence[SensorReading]
) -> None:
    """Save readings of a file and drop the stored ones they overlap; the caller locks the plant."""
    quantity, minutes = series.column.quantity, series.interval_minutes
    covered = {q for r in readings for q in _quarters(r.starts_at, minutes)}
    stored = PlantSensorReading.objects.filter(
        plant_id=job.plant_id,
        quantity=quantity,
        starts_at__gt=readings[0].starts_at - _LONGEST_INTERVAL,
        starts_at__lte=max(covered),
    ).values_list("pk", "starts_at", "interval_minutes")
    replaced = [pk for pk, start, length in stored if covered & _quarters(start, length)]
    PlantSensorReading.objects.filter(pk__in=replaced).delete()
    production_import = ensure_production_import(job)
    PlantSensorReading.objects.bulk_create(
        PlantSensorReading(
            plant_id=job.plant_id,
            production_import=production_import,
            quantity=quantity,
            plane=series.column.plane,
            starts_at=reading.starts_at,
            interval_minutes=minutes,
            value=reading.value,
            mark=reading.mark,
        )
        for reading in readings
    )
