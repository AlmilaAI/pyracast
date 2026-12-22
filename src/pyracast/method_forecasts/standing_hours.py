"""Hours at zero that a plant's forecast does not learn from."""

from collections.abc import Iterable, Iterator, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime

from pyracast.incidents.stop_decisions import DAY, FalseZeros, ProvenStop, proven_stops
from pyracast.openmeteo.satellite import HOUR
from pyracast.outage_engine.stops import Span
from pyracast.plants.capacity import Row, covering, in_force, local_day
from pyracast.plants.measurements import Measurement
from pyracast.plants.standing import produced


@dataclass(frozen=True, slots=True)
class ExplainedZeros:
    """The hours of one answered question, and those left out because the plant was running."""

    asked: Span
    left_out: tuple[Span, ...]


@dataclass(frozen=True, slots=True)
class LeftOut:
    stood: tuple[Span, ...] = ()
    false_zeros: tuple[ExplainedZeros, ...] = ()

    @property
    def spans(self) -> tuple[Span, ...]:
        return (*self.stood, *(span for zeros in self.false_zeros for span in zeros.left_out))

    @property
    def asked(self) -> tuple[Span, ...]:
        return tuple(zeros.asked for zeros in self.false_zeros)


def explained_zeros(
    zeros: FalseZeros, installations: Sequence[Row], zone: str, meter: Sequence[Measurement]
) -> ExplainedZeros:
    """What the run leaves out, whether the plant has produced since or not."""
    producing = _producing(installations, zone, meter)
    left_out = list(_without_whole_hours((zeros.asked[0], zeros.until), producing))
    if zeros.going_on and meter:
        back = next((hour for hour in producing if hour >= zeros.until), None)
        end = meter[-1].starts_at + HOUR if back is None else back
        if zeros.until < end:
            left_out.append((zeros.until, end))
    return ExplainedZeros(zeros.asked, tuple(left_out))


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
    stops = [
        stop
        for stop in proven_stops(plant_id, start, end, known_at)
        if _fed_by_panels_alone(installations, stop.span, zone)
    ]
    if not stops:
        return ()
    producing = _producing(installations, zone, meter)
    since = producing[-1] if producing else None
    if _stands_since(since, stops, meter):
        # Without the older zeros too, a plant that stands for days is forecast far too high.
        return ()
    touched = _hours_touched(stop.span for stop in stops)
    corrected = [hour for hour in producing if hour in touched]
    return tuple(
        part
        for stop in stops
        if stop.decided_at <= known_at
        for part in _without_whole_hours(stop.span, corrected)
    )


def without_hours(meter: Sequence[Measurement], stops: Iterable[Span]) -> list[Measurement]:
    standing = _hours_touched(stops)
    return [hour for hour in meter if hour.starts_at not in standing]


def _producing(
    installations: Sequence[Row], zone: str, meter: Iterable[Measurement]
) -> list[datetime]:
    return [
        hour.starts_at
        for hour in meter
        if produced(hour.energy_mwh, covering(installations, local_day(hour.starts_at, zone)))
    ]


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
        day += DAY
    return True


def _without_whole_hours(span: Span, hours: Iterable[datetime]) -> Iterator[Span]:
    """The parts of the span beside those of the hours, in time order, that lie wholly in it."""
    start, end = span
    for hour in hours:
        if start <= hour and hour + HOUR <= end:
            if start < hour:
                yield start, hour
            start = hour + HOUR
    if start < end:
        yield start, end


def _hour_of(moment: datetime) -> datetime:
    return moment.astimezone(UTC).replace(minute=0, second=0, microsecond=0)


def _hours_touched(spans: Iterable[Span]) -> frozenset[datetime]:
    touched = set()
    for start, end in spans:
        hour = _hour_of(start)
        while hour < end:
            touched.add(hour)
            hour += HOUR
    return frozenset(touched)
