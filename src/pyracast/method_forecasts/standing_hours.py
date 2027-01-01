"""Hours at zero that a plant's forecast does not learn from."""

from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from pyracast.incidents.evidence import ProvenStop, proven_stops
from pyracast.openmeteo.satellite import HOUR
from pyracast.outage_engine.stops import Span
from pyracast.plants.capacity import Row, in_force, local_day
from pyracast.plants.false_zeros import ExplainedZeros, producing_hours, without_whole_hours
from pyracast.plants.measurements import Measurement
from pyracast.plants.standing import ProducingLine

from .clock_evidence import ClockMask


@dataclass(frozen=True, slots=True)
class LeftOut:
    stood: tuple[Span, ...] = ()
    false_zeros: tuple[ExplainedZeros, ...] = ()
    clock: ClockMask | None = None

    def split(
        self, rows: Sequence[Measurement]
    ) -> tuple[tuple[Measurement, ...], tuple[Measurement, ...]]:
        """The rows without a stop, and those that a stop leaves out."""
        standing = hours_touched(self.spans)
        return (
            tuple(row for row in rows if row.starts_at not in standing),
            tuple(row for row in rows if row.starts_at in standing),
        )

    def learning(self, rows: Sequence[Measurement]) -> tuple[Measurement, ...]:
        ordinary, stood = self.split(rows)
        return self.clock.beside_stops(stood).learning(ordinary) if self.clock else ordinary

    @property
    def spans(self) -> tuple[Span, ...]:
        return (*self.stood, *(span for zeros in self.false_zeros for span in zeros.left_out))

    @property
    def asked(self) -> tuple[Span, ...]:
        return tuple(zeros.asked for zeros in self.false_zeros)


def stood_hours(
    plant_id: int,
    installations: Sequence[Row],
    line: Callable[[], ProducingLine],
    zone: str,
    meter: Sequence[Measurement],
    start: datetime,
    end: datetime,
    known_at: datetime,
) -> tuple[Span, ...]:
    """The stops whose hours are left out: none while the plant has not produced since the last."""
    stops = [
        stop
        for stop in proven_stops(plant_id, start, end, known_at)
        if _fed_by_panels_alone(installations, stop.span, zone)
    ]
    if not stops:
        return ()
    producing = producing_hours(line(), {hour.starts_at: hour.energy_mwh for hour in meter})
    since = producing[-1] if producing else None
    if _stands_since(since, stops, meter):
        # Without the older zeros too, a plant that stands for days is forecast far too high.
        return ()
    touched = hours_touched(stop.span for stop in stops)
    corrected = [hour for hour in producing if hour in touched]
    return tuple(
        part
        for stop in stops
        if stop.decided_at <= known_at
        for part in without_whole_hours(stop.span, corrected)
    )


def _stands_since(
    last_production: datetime | None, stops: Iterable[ProvenStop], meter: Iterable[Measurement]
) -> bool:
    """Whether the meter, which holds no recorded hours, shows proven ones after it."""
    proven = {_hour_of(moment) for stop in stops for moment in stop.proven}
    return any(
        hour.starts_at in proven
        for hour in meter
        if last_production is None or hour.starts_at > last_production
    )


def _fed_by_panels_alone(installations: Sequence[Row], span: Span, zone: str) -> bool:
    day, last = (local_day(moment, zone) for moment in span)
    while day <= last:
        installed = in_force(installations, day)
        if installed is None or installed.storage.present or installed.other_generation.present:
            return False
        day += timedelta(days=1)
    return True


def _hour_of(moment: datetime) -> datetime:
    return moment.astimezone(UTC).replace(minute=0, second=0, microsecond=0)


def hours_touched(spans: Iterable[Span]) -> frozenset[datetime]:
    touched = set()
    for start, end in spans:
        hour = _hour_of(start)
        while hour < end:
            touched.add(hour)
            hour += HOUR
    return frozenset(touched)
