"""Zeros of the meter of which a person said that the plant was running."""

from collections.abc import Collection, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta

from pyracast.irradiance import local_day_bounds
from pyracast.plants.capacity import Row, in_force, local_day, plant_capacity
from pyracast.plants.compared_hours import actual_interval_decimal
from pyracast.plants.day_overlays import Overlays
from pyracast.plants.incident_forecasts import FalseZeros
from pyracast.plants.intervals import Span, merge_spans, overlaps_any
from pyracast.plants.models import ObservationQuality, Plant
from pyracast.plants.production import NativeProductionDay, NativeSlot
from pyracast.plants.standing import produced

_HOUR = timedelta(hours=1)


@dataclass(frozen=True, slots=True)
class ExplainedZeros:
    """The hours of one answered question, and those left out because the plant was running."""

    asked: Span
    left_out: tuple[Span, ...]


def explained_zeros(
    zeros: FalseZeros, installations: Sequence[Row], zone: str, energy_mwh: Mapping[datetime, float]
) -> ExplainedZeros:
    """What the run leaves out of the metered hours, whether the plant has produced since or not."""
    producing = producing_hours(installations, zone, energy_mwh)
    left_out = list(without_whole_hours((zeros.asked[0], zeros.until), producing))
    if zeros.going_on and energy_mwh:
        back = next((hour for hour in producing if hour >= zeros.until), None)
        end = max(energy_mwh) + _HOUR if back is None else back
        if zeros.until < end:
            left_out.append((zeros.until, end))
    return ExplainedZeros(zeros.asked, tuple(left_out))


def false_zero_spans(
    runs: Iterable[FalseZeros],
    installations: Sequence[Row],
    zone: str,
    energy_mwh: Mapping[datetime, float],
) -> list[Span]:
    return merge_spans(
        span
        for zeros in runs
        for span in explained_zeros(zeros, installations, zone, energy_mwh).left_out
    )


def producing_hours(
    installations: Sequence[Row], zone: str, energy_mwh: Mapping[datetime, float]
) -> list[datetime]:
    return [
        hour
        for hour, energy in sorted(energy_mwh.items())
        if produced(energy, in_force(installations, local_day(hour, zone)))
    ]


def without_whole_hours(span: Span, hours: Iterable[datetime]) -> Iterator[Span]:
    """The parts of the span beside those of the hours, in time order, that lie wholly in it."""
    start, end = span
    for hour in hours:
        if start <= hour and hour + _HOUR <= end:
            if start < hour:
                yield start, hour
            start = hour + _HOUR
    if start < end:
        yield start, end


def without_false_zeros(
    plant: Plant,
    production: Mapping[date, NativeProductionDay],
    runs: Collection[FalseZeros],
    overlays: Mapping[date, Overlays],
) -> Mapping[date, NativeProductionDay]:
    """The days with every false zero marked invalid, by whole hours as the forecast leaves them
    out. A recorded outage and a curtailed mark outweigh the answer."""
    if not runs or not production:
        return production
    zone = plant.region.timezone
    energy = {
        hour: float(measured)
        for day, row in production.items()
        for hour in _hours_of(day, zone)
        if (measured := actual_interval_decimal(row.slots, hour, hour + _HOUR)[0]) is not None
    }
    spans = false_zero_spans(runs, plant_capacity(plant)[1], zone, energy)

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


def _hours_of(day: date, zone: str) -> Iterator[datetime]:
    start, end = local_day_bounds(day, zone)
    return (start + index * _HOUR for index in range((end - start) // _HOUR))


def _invalid(slot: NativeSlot) -> NativeSlot:
    if slot.effective is None or slot.effective["quality"] == ObservationQuality.CURTAILED:
        return slot
    return replace(slot, effective={**slot.effective, "quality": ObservationQuality.INVALID})
