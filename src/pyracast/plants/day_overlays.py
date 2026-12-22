from collections.abc import Collection, Iterator, Mapping, Sequence
from dataclasses import replace
from datetime import date, datetime

from pyracast.incidents.evidence import IncidentEvidence
from pyracast.irradiance import local_day_bounds
from pyracast.plants.incident_forecasts import overlay_records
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
    read, a planned stop covers only the time the plant did not produce."""
    if not days:
        return {}
    zone = plant.region.timezone
    records = overlay_records(
        plant.pk,
        local_day_bounds(min(days), zone)[0],
        local_day_bounds(max(days), zone)[1],
        known_at,
    )
    overlays: dict[date, Overlays] = {}
    for day in days if records else ():
        bounds = local_day_bounds(day, zone)
        rows = tuple(row for row in records if row.overlaps(*bounds))
        if day in production:
            rows = _stood_still(rows, production[day], bounds)
        if rows:
            overlays[day] = rows
    return overlays


def past_day_overlays(plant: Plant, day: date, known_at: datetime) -> Overlays:
    bounds = local_day_bounds(day, plant.region.timezone)
    records = overlay_records(plant.pk, *bounds, known_at)
    if not any(row.planned for row in records):
        return records
    [production] = native_production_days(plant, day, day, known_at).days
    return _stood_still(records, production, bounds)


def _stood_still(
    rows: Overlays, production: NativeProductionDay, bounds: tuple[datetime, datetime]
) -> Overlays:
    produced = [
        (slot.starts_at, slot.ends_at)
        for slot in production.slots
        if slot.effective is not None and slot.effective["quality"] == "valid"
    ]
    return tuple(
        part
        for row in rows
        for part in (_outside(row, produced) if row.planned else (row,))
        if part.overlaps(*bounds)
    )


def _outside(
    row: IncidentEvidence, produced: Sequence[tuple[datetime, datetime]]
) -> Iterator[IncidentEvidence]:
    resumes_at = row.starts_at
    for start, end in produced:
        if not row.overlaps(start, end):
            continue
        if start > resumes_at:
            yield replace(row, starts_at=resumes_at, ends_at=start)
        resumes_at = end
    if row.ends_at is None or resumes_at < row.ends_at:
        yield replace(row, starts_at=resumes_at)
