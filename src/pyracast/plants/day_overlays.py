from collections.abc import Collection, Iterator, Mapping
from dataclasses import replace
from datetime import date, datetime, timedelta

from pyracast.local_time import local_day_bounds
from pyracast.plants.capacity import plant_capacity
from pyracast.plants.compared_hours import actual_interval_decimal
from pyracast.plants.false_zeros import false_zero_spans
from pyracast.plants.incident_forecasts import (
    FalseZeros,
    IncidentEvidence,
    KnownOutages,
    known_outages,
)
from pyracast.plants.incident_policy import producing_line
from pyracast.plants.intervals import overlaps_any
from pyracast.plants.meter_outages import meter_outages
from pyracast.plants.models import ObservationQuality, Plant
from pyracast.plants.production import (
    NativeProductionDay,
    NativeSlot,
    native_production_days,
    plant_today,
)
from pyracast.stored_data import DamagedStoredDataError

_HOUR = timedelta(hours=1)
type Overlays = tuple[IncidentEvidence, ...]


def known_by_day(
    plant: Plant,
    days: Collection[date],
    known_at: datetime,
    production: Mapping[date, NativeProductionDay],
) -> tuple[dict[date, Overlays], KnownOutages]:
    """Full stops, unknown-effect records and partial losses over `days`. Where `production` is
    read, a planned stop covers only the hours in which the plant did not produce; one that the
    system expected keeps all of them."""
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
    if not any(row.planned and not row.called for row in known.stops):
        return known
    today = plant_today(plant, known_at)
    zone = plant.region.timezone
    start, _ = local_day_bounds(today, zone)
    if today not in production and any(
        row.planned and row.overlaps(start, known_at) for row in known.stops
    ):
        [current] = native_production_days(plant, today, today, known_at).days
        production = {**production, today: current}
    stops = meter_outages(
        plant.pk, known.stops, known_at, zone, losses=known.losses or ()
    ).answered_by(
        (
            (slot.starts_at, slot.ends_at, slot.effective["energy_mwh"])
            for day in production.values()
            for slot in day.slots
            if slot.ends_at <= known_at
            and slot.effective is not None
            and slot.effective["quality"] != "invalid"
        ),
        keep_called=True,
    )
    return KnownOutages(stops, known.losses, known.orders)


def without_false_zeros(
    plant: Plant,
    production: Mapping[date, NativeProductionDay],
    runs: Collection[FalseZeros],
    overlays: Mapping[date, Overlays],
    losses: Overlays,
) -> Mapping[date, NativeProductionDay]:
    """The days with every false zero marked invalid, by whole hours as the forecast leaves them
    out. A recorded outage and a curtailed mark outweigh the answer."""
    if not runs or not production:
        return production
    zone = plant.region.timezone
    energy = {
        hour: float(measured)
        for day, row in production.items()
        for hour in hours_of_day(day, zone)
        if (measured := actual_interval_decimal(row.slots, hour, hour + _HOUR)[0]) is not None
    }
    line = producing_line(plant_capacity(plant)[1], losses, zone)
    spans = false_zero_spans(runs, line, energy)

    def misread(day: date, slot: NativeSlot) -> bool:
        day_start, _ = local_day_bounds(day, zone)
        hour = day_start + (slot.starts_at - day_start) // _HOUR * _HOUR
        return overlaps_any(spans, hour, max(hour + _HOUR, slot.ends_at)) and not any(
            row.overlaps(slot.starts_at, slot.ends_at) for row in overlays.get(day, ())
        )

    return {
        day: replace(
            row,
            slots=tuple(_invalid(slot) if misread(day, slot) else slot for slot in row.slots),
        )
        for day, row in production.items()
    }


def hours_of_day(day: date, zone: str) -> Iterator[datetime]:
    start, end = local_day_bounds(day, zone)
    return (start + index * _HOUR for index in range((end - start) // _HOUR))


def _invalid(slot: NativeSlot) -> NativeSlot:
    if slot.effective is None or slot.effective["quality"] == ObservationQuality.CURTAILED:
        return slot
    return replace(slot, effective={**slot.effective, "quality": ObservationQuality.INVALID})
