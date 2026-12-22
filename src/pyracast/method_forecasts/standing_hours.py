"""Hours of proven stops, which a plant that runs again leaves out of what its forecast learns."""

from collections.abc import Iterable, Sequence
from datetime import UTC, datetime

from pyracast.incidents.stop_decisions import proven_stops
from pyracast.openmeteo.satellite import HOUR
from pyracast.outage_engine.stops import Span
from pyracast.plants.capacity import Row, covering, in_force, local_day
from pyracast.plants.measurements import Measurement
from pyracast.plants.standing import produced


def stood_hours(
    plant_id: int,
    installations: Sequence[Row],
    zone: str,
    meter: Sequence[Measurement],
    start: datetime,
    end: datetime,
    known_at: datetime,
) -> tuple[Span, ...]:
    """The stops whose hours are left out: none while the plant has not produced since the last."""
    stops = tuple(
        stop
        for stop in proven_stops(plant_id, start, end, known_at)
        if all(_fed_by_panels_alone(installations, moment, zone) for moment in stop)
    )
    standing = _hours_touched(stops)
    for hour in reversed(meter):
        if produced(hour.energy_mwh, covering(installations, local_day(hour.starts_at, zone))):
            return stops
        if hour.starts_at in standing:
            # Without the older zeros too, a plant that stands for days is forecast far too high.
            return ()
    return stops


def without_hours(meter: Sequence[Measurement], stops: Iterable[Span]) -> list[Measurement]:
    standing = _hours_touched(stops)
    return [hour for hour in meter if hour.starts_at not in standing]


def _fed_by_panels_alone(installations: Sequence[Row], moment: datetime, zone: str) -> bool:
    installed = in_force(installations, local_day(moment, zone))
    return (
        installed is not None
        and not installed.storage.present
        and not installed.other_generation.present
    )


def _hours_touched(spans: Iterable[Span]) -> frozenset[datetime]:
    touched = set()
    for start, end in spans:
        hour = start.astimezone(UTC).replace(minute=0, second=0, microsecond=0)
        while hour < end:
            touched.add(hour)
            hour += HOUR
    return frozenset(touched)
