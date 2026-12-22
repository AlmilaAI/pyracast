from collections.abc import Collection, Iterable, Mapping
from datetime import date, datetime

from pyracast.irradiance import local_day_bounds
from pyracast.plants.incident_forecasts import IncidentEvidence, overlay_records
from pyracast.plants.meter_outages import meter_outages
from pyracast.plants.models import Plant
from pyracast.plants.production import NativeProductionDay, native_production_days

type Overlays = tuple[IncidentEvidence, ...]


def overlays_by_day(
    plant: Plant,
    days: Collection[date],
    known_at: datetime,
    production: Mapping[date, NativeProductionDay],
) -> dict[date, Overlays]:
    """Full stops and records of unknown effect on each day that has one. Where `production` is
    read, a planned stop covers only the hours in which the plant did not produce."""
    if not days:
        return {}
    zone = plant.region.timezone
    records = overlay_records(
        plant.pk,
        local_day_bounds(min(days), zone)[0],
        local_day_bounds(max(days), zone)[1],
        known_at,
    )
    records = _answered(plant, records, known_at, production.values())
    overlays = {
        day: tuple(row for row in records if row.overlaps(*local_day_bounds(day, zone)))
        for day in (days if records else ())
    }
    return {day: rows for day, rows in overlays.items() if rows}


def past_day_overlays(plant: Plant, day: date, known_at: datetime) -> Overlays:
    bounds = local_day_bounds(day, plant.region.timezone)
    records = overlay_records(plant.pk, *bounds, known_at)
    if not any(row.planned for row in records):
        return records
    production = native_production_days(plant, day, day, known_at).days
    return tuple(
        row for row in _answered(plant, records, known_at, production) if row.overlaps(*bounds)
    )


def _answered(
    plant: Plant, records: Overlays, known_at: datetime, production: Iterable[NativeProductionDay]
) -> Overlays:
    return meter_outages(plant.pk, records, known_at, plant.region.timezone).answered_by(
        (slot.starts_at, slot.ends_at, slot.effective["energy_mwh"])
        for day in production
        for slot in day.slots
        if slot.effective is not None and slot.effective["quality"] != "invalid"
    )
