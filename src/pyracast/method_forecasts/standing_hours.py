"""Hours at zero that a plant's forecast does not learn from."""

from bisect import bisect_left
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from itertools import groupby

from pyracast.epias import TIMEZONE
from pyracast.incidents.evidence import ProvenStop, proven_stops
from pyracast.openmeteo.satellite import HOUR
from pyracast.outage_engine.stops import Span
from pyracast.plants.capacity import Row, in_force, local_day, meters_only_panels
from pyracast.plants.false_zeros import ExplainedZeros, producing_hours, without_whole_hours
from pyracast.plants.intervals import merge_spans
from pyracast.plants.measurements import Measurement
from pyracast.plants.standing import ProducingLine, rated_power_mw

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
        if not standing:
            return tuple(rows), ()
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


@dataclass(frozen=True, slots=True)
class Interruptions:
    # Each change switches the exclusions on or off from that reading day, inclusive.
    changes: tuple[date, ...]
    zeros: tuple[datetime, ...]

    def applies_before(self, end: date) -> bool:
        return bisect_left(self.changes, end) % 2 == 1

    def before(self, end: date) -> list[Span]:
        if not self.applies_before(end):
            return []
        return merge_spans((hour, hour + HOUR) for hour in self.zeros if hour.date() < end)


def interruptions(
    installations: Sequence[Row], meter: Sequence[Measurement], omitted: Iterable[Span]
) -> Interruptions:
    """Use ordered, complete UTC hours from an Istanbul meter."""
    ignored = hours_touched(omitted)
    interrupted: list[date] = []
    zeros: list[datetime] = []
    changes: list[date] = []
    repeated = running = False
    good_days = 0
    # Istanbul's 06:00 to 18:00 hours all fall on the same UTC date. Convert once per day.
    for day, group in groupby(meter, lambda row: row.starts_at.date()):
        installed = in_force(installations, day)
        if installed is None or not meters_only_panels(installed):
            continue
        ac = rated_power_mw(installed)
        offset = 12 - datetime.combine(day, time(12), TIMEZONE).astimezone(UTC).hour
        readings = {
            row.starts_at.hour + offset: row
            for row in group
            if 6 <= row.starts_at.hour + offset < 19 and row.starts_at not in ignored
        }
        noon = [row.energy_mwh for h, row in readings.items() if 10 <= h < 15]
        good_days += sum(row.energy_mwh > 0.02 * ac for row in readings.values()) >= 6
        if noon.count(0) >= 4:
            running = False
            # Output beside the zeros distinguishes a midday interruption from a silent day.
            if any(row.energy_mwh >= 0.1 * ac for row in readings.values()):
                interrupted.append(day)
                repeated |= len(interrupted) >= 3 and (day - interrupted[-3]).days < 7
                zeros.extend(row.starts_at for row in readings.values() if row.energy_mwh == 0)
        elif sum(mwh >= 0.5 * ac for mwh in noon) >= 4:
            running = True
        # Forget zeros only after sustained production. Keeping them while stopped avoids
        # forecasting a full day of output throughout a prolonged stoppage.
        if (running and repeated and good_days >= 7) != bool(len(changes) % 2):
            changes.append(day)
    return Interruptions(tuple(changes), tuple(zeros))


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
