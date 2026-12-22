"""Full stops of a plant, proven by its meter and by satellites that agree on the light."""

import enum
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta
from itertools import groupby

# Any change of the rule or of the satellites it asks changes this name.
ENGINE_VERSION = "stops-1"

# Once every satellite showed BRIGHT_WM2, a healthy plant never read as standing for an hour.
# One or two dark satellites are no proof: a storm can hold a healthy plant at zero for hours.
BRIGHT_WM2 = 200.0
BRIGHT_PROOF, BRIGHT_WITNESSES = timedelta(hours=1), 2
LIT_WM2 = 100.0
LIT_PROOF, LIT_WITNESSES = timedelta(hours=2), 3
# In weaker light a healthy plant often reads like a standing one, so the reading says nothing.
DAYLIGHT_WM2 = 50.0
DAYLIGHT_DEGREES = 15.0
ENOUGH = timedelta(hours=1)
NIGHT_DEGREES = -3.0
DAY = timedelta(days=1)

type Span = tuple[datetime, datetime]


class Output(enum.Enum):
    STANDING = enum.auto()
    PRODUCING = enum.auto()
    MISSING = enum.auto()


class Proof(enum.StrEnum):
    PROVEN = "proven"
    LIGHT_MISSING = "light_missing"
    LIGHT_DISPUTED = "light_disputed"
    CLOCK_DOUBTED = "clock_doubted"


@dataclass(frozen=True, slots=True)
class Reading:
    """One meter interval and the light each satellite saw over it, None where it saw nothing."""

    starts_at: datetime
    ends_at: datetime
    day: date
    output: Output
    light_wm2: tuple[float | None, ...]
    sun_degrees: float

    @property
    def witnesses(self) -> tuple[float, ...]:
        return tuple(value for value in self.light_wm2 if value is not None)

    @property
    def daylight(self) -> bool:
        if self.witnesses:
            return max(self.witnesses) >= DAYLIGHT_WM2
        return self.sun_degrees >= DAYLIGHT_DEGREES


@dataclass(frozen=True, slots=True)
class Stop:
    proof: Proof
    standing: tuple[Reading, ...]
    proven: tuple[Reading, ...]
    until_dusk: bool
    resumed: bool

    @property
    def starts_at(self) -> datetime:
        return self.standing[0].starts_at

    @property
    def ends_at(self) -> datetime:
        return self.standing[-1].ends_at

    @property
    def span(self) -> Span:
        return self.starts_at, self.ends_at


@dataclass(frozen=True, slots=True)
class _Stretch:
    """Standing daylight of consecutive readings, with nothing but darkness between days."""

    standing: tuple[Reading, ...]
    from_dawn: bool
    until_dusk: bool

    def goes_on_in(self, following: _Stretch) -> bool:
        return (
            self.until_dusk
            and following.from_dawn
            and following.standing[0].day == self.standing[-1].day + DAY
            and _long_enough(self.standing)
            and _long_enough(following.standing)
        )


def find_stops(readings: Sequence[Reading]) -> tuple[Stop, ...]:
    """Every stretch of standing daylight long enough to matter, proven or not, in time order."""
    seen = [_without_holes(reading) for reading in readings]
    shifted = _days_producing_at_night(seen)
    stops = []
    for stretch in _joined_over_nights(_stretches(seen)):
        proof, proven = _proof(stretch.standing)
        if proof is None:
            continue
        if shifted.intersection(reading.day for reading in stretch.standing):
            proof = Proof.CLOCK_DOUBTED
        end = stretch.standing[-1].ends_at
        resumed = any(r.starts_at >= end and r.output is Output.PRODUCING for r in seen)
        stops.append(Stop(proof, stretch.standing, proven, stretch.until_dusk, resumed))
    return tuple(stops)


def silenced(readings: Iterable[Reading], spans: Sequence[Span]) -> list[Reading]:
    """The readings as if the meter had been silent wherever they touch one of the spans."""
    return [
        replace(reading, output=Output.MISSING)
        if any(start < reading.ends_at and end > reading.starts_at for start, end in spans)
        else reading
        for reading in readings
    ]


def _without_holes(reading: Reading) -> Reading:
    """A satellite at zero while every other one sees a bright sky has a hole, not a dark sky."""
    lit = [value for value in reading.witnesses if value > 0]
    if not lit or len(lit) == len(reading.witnesses) or min(lit) < BRIGHT_WM2:
        return reading
    return replace(reading, light_wm2=tuple(value or None for value in reading.light_wm2))


def _days_producing_at_night(readings: Iterable[Reading]) -> frozenset[date]:
    """Days whose readings cannot stand at their true hours."""
    at_night: dict[date, timedelta] = {}
    for reading in readings:
        if reading.output is Output.PRODUCING and reading.sun_degrees < NIGHT_DEGREES:
            length = reading.ends_at - reading.starts_at
            at_night[reading.day] = at_night.get(reading.day, timedelta()) + length
    return frozenset(day for day, length in at_night.items() if length > ENOUGH)


def _stretches(readings: Iterable[Reading]) -> list[_Stretch]:
    stretches = []
    for _, rows in groupby(readings, key=lambda reading: reading.day):
        day = list(rows)
        last = max((i for i, reading in enumerate(day) if reading.daylight), default=-1)
        standing: list[Reading] = []
        from_dawn = True
        for index, reading in enumerate(day):
            if reading.output is Output.STANDING:
                if reading.daylight:
                    standing.append(reading)
            elif standing or reading.output is Output.PRODUCING or reading.daylight:
                if standing:
                    stretches.append(_Stretch(tuple(standing), from_dawn, until_dusk=False))
                    standing = []
                from_dawn = False
            if standing and index == last:
                rest = any(reading.output is Output.PRODUCING for reading in day[last + 1 :])
                stretches.append(_Stretch(tuple(standing), from_dawn, until_dusk=not rest))
                break
    return stretches


def _joined_over_nights(stretches: Iterable[_Stretch]) -> list[_Stretch]:
    joined: list[_Stretch] = []
    for stretch in stretches:
        if joined and joined[-1].goes_on_in(stretch):
            earlier = joined.pop()
            stretch = _Stretch(
                (*earlier.standing, *stretch.standing), earlier.from_dawn, stretch.until_dusk
            )
        joined.append(stretch)
    return joined


def _length(readings: Iterable[Reading]) -> timedelta:
    return sum((reading.ends_at - reading.starts_at for reading in readings), timedelta())


def _long_enough(standing: Iterable[Reading]) -> bool:
    """Whether some satellite saw a healthy plant's light over the readings for an hour."""
    lit = (reading for reading in standing if max(reading.witnesses, default=0) >= LIT_WM2)
    return _length(lit) >= ENOUGH


def _proof(standing: Sequence[Reading]) -> tuple[Proof | None, tuple[Reading, ...]]:
    bright = _seen_for(BRIGHT_PROOF, standing, BRIGHT_WM2, BRIGHT_WITNESSES)
    lit = _seen_for(LIT_PROOF, standing, LIT_WM2, LIT_WITNESSES)
    if bright or lit:
        return Proof.PROVEN, tuple(r for r in standing if r in bright or r in lit)
    if _length(r for r in standing if len(r.witnesses) < BRIGHT_WITNESSES) >= ENOUGH:
        return Proof.LIGHT_MISSING, ()
    return (Proof.LIGHT_DISPUTED if _long_enough(standing) else None), ()


def _seen_for(
    length: timedelta, standing: Iterable[Reading], light_wm2: float, witnesses: int
) -> frozenset[Reading]:
    """The unbroken parts of this length in which every satellite present saw this light."""
    parts: list[list[Reading]] = []
    going_on = False
    for reading in standing:
        seen = len(reading.witnesses) >= witnesses and min(reading.witnesses) >= light_wm2
        if seen and going_on and parts[-1][-1].ends_at == reading.starts_at:
            parts[-1].append(reading)
        elif seen:
            parts.append([reading])
        going_on = seen
    return frozenset(reading for part in parts if _length(part) >= length for reading in part)
