from collections.abc import Collection, Mapping
from datetime import date, datetime

from pyracast.local_time import local_day_bounds
from pyracast.plants.incident_forecasts import (
    IncidentEvidence,
    KnownOutages,
    known_outages,
)
from pyracast.plants.meter_outages import meter_outages
from pyracast.plants.models import Plant
from pyracast.plants.production import NativeProductionDay, native_production_days, plant_today
from pyracast.stored_data import DamagedStoredDataError

type Overlays = tuple[IncidentEvidence, ...]


def known_by_day(
    plant: Plant,
    days: Collection[date],
    known_at: datetime,
    production: Mapping[date, NativeProductionDay],
) -> tuple[dict[date, Overlays], KnownOutages]:
    """Full stops, unknown-effect records and partial losses over `days`. Where `production` is
    read, a planned stop covers only the hours in which the plant did not produce."""
    zone = plant.region.timezone
    start = local_day_bounds(min(days), zone)[0]
    end = local_day_bounds(max(days), zone)[1]
    try:
        known = known_outages(plant.pk, min(known_at, start), end, known_at)
    except DamagedStoredDataError:
        # An outage retired before the requested day affects only the optional trial.
        if known_at >= start:
            raise
        known = known_outages(plant.pk, start, end, known_at)
    answered = answered_outages(plant, known, known_at, production)
    overlays = {
        day: tuple(row for row in answered.stops if row.overlaps(*local_day_bounds(day, zone)))
        for day in (days if answered.stops else ())
    }
    return (
        {day: rows for day, rows in overlays.items() if rows},
        answered,
    )


def answered_outages(
    plant: Plant,
    known: KnownOutages,
    known_at: datetime,
    production: Mapping[date, NativeProductionDay],
) -> KnownOutages:
    if not any(row.planned for row in known.stops):
        return known
    today = plant_today(plant, known_at)
    zone = plant.region.timezone
    start, _ = local_day_bounds(today, zone)
    if today not in production and any(
        row.planned and row.overlaps(start, known_at) for row in known.stops
    ):
        [current] = native_production_days(plant, today, today, known_at).days
        production = {**production, today: current}
    stops = meter_outages(plant.pk, known.stops, known_at, zone).answered_by(
        (slot.starts_at, slot.ends_at, slot.effective["energy_mwh"])
        for day in production.values()
        for slot in day.slots
        if slot.ends_at <= known_at
        and slot.effective is not None
        and slot.effective["quality"] != "invalid"
    )
    return KnownOutages(stops, known.losses, known.orders)
