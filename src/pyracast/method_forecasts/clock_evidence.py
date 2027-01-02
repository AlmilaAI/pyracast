from bisect import bisect_left
from collections import defaultdict
from collections.abc import Collection, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime
from typing import Any, cast

from pyracast.epias import TIMEZONE
from pyracast.local_time import local_day_bounds
from pyracast.plants.capacity import Row, in_force
from pyracast.plants.measurements import Measurement, PairedReadings
from pyracast.solar import daylight_window

from . import provisional_clock as clock
from .gate import HOUR

_RT = "realtime_generation"
_SETTLEMENT = "settlement_injection"
type Sun = dict[tuple[date, float, float], tuple[float, float] | None]
type Hours = frozenset[tuple[datetime, int]]
# MWh by the start of the hour and the snapshot that read it.
type Energies = Mapping[tuple[datetime, int], float]


def _market_day(moment: datetime) -> date:
    return moment.astimezone(TIMEZONE).date()


def daylight_of(day: date, lat: float, lon: float, cache: Sun) -> tuple[float, float] | None:
    key = day, lat, lon
    if key not in cache:
        start, end = local_day_bounds(day, str(TIMEZONE))
        light = daylight_window(day, str(TIMEZONE), lat, lon)
        cache[key] = None
        if end - start == 24 * HOUR and light.sunrise and light.sunset:
            cache[key] = (light.sunrise - start) / HOUR, (light.sunset - start) / HOUR
    return cache[key]


def intervals_of(hours: Hours) -> list[list[str | int]]:
    spans: list[list[str | int]] = []
    for start, pk in sorted(hours):
        end = (start + HOUR).isoformat()
        if spans and spans[-1][1:] == [start.isoformat(), pk]:
            spans[-1][1] = end
        else:
            spans.append([start.isoformat(), end, pk])
    return spans


def _hours(spans: Sequence[tuple[str, str, int]]) -> Hours:
    result = set()
    for left, right, pk in spans:
        start, end = datetime.fromisoformat(left), datetime.fromisoformat(right)
        if (
            start.tzinfo is None
            or end.tzinfo is None
            or not 0 < (end - start) / HOUR <= 24
            or (end - start) % HOUR
        ):
            raise ValueError("Invalid provisional interval")
        while start < end:
            result.add((start, pk))
            start += HOUR
    return frozenset(result)


def encoded(energies: Energies) -> list[list[Any]]:
    return [
        [left, right, pk, [energies[hour] for hour in sorted(_hours([(left, right, pk)]))]]
        for left, right, pk in cast(list[tuple[str, str, int]], intervals_of(frozenset(energies)))
    ]


def _energies(spans: Sequence[tuple[str, str, int, Sequence[float]]]) -> Energies:
    return {
        hour: energy
        for left, right, pk, values in spans
        for hour, energy in zip(sorted(_hours([(left, right, pk)])), values, strict=True)
    }


def excluded_starts(inputs: Mapping[str, Any]) -> frozenset[datetime]:
    pin = inputs.get("provisional_clock") or {}
    return frozenset(start for start, _ in _hours(pin.get("applied") or ()))


def effect(inputs: Mapping[str, Any]) -> tuple[object, ...]:
    """What was done to the readings, whatever evidence it rests on."""
    pin = inputs.get("provisional_clock") or {}
    return excluded_starts(inputs), pin.get("mapping"), pin.get("days")


@dataclass(frozen=True)
class ClockMask:
    """The hours of the provider that a forecast does not learn from, and those that it learns
    in the terms of the settled ones. A person's own entries belong to no snapshot and stand."""

    pin: Mapping[str, Any]
    suspect: Hours
    energies: Energies = field(default_factory=dict)
    # Hours at which the live clock shows a stop and the settled one does not.
    produced: tuple[Measurement, ...] = ()

    @classmethod
    def recorded(cls, pin: Mapping[str, Any]) -> ClockMask:
        return cls(pin, _hours(pin["suspect"]), _energies(pin.get("readings") or ()))

    def _hour(self, row: Measurement) -> tuple[datetime, int] | None:
        if self.pin.get("fallback") or row.snapshot is None:
            return None
        return row.starts_at.astimezone(UTC), row.snapshot.pk

    def excludes(self, row: Measurement) -> bool:
        return self._hour(row) in self.suspect

    def beside_stops(self, stood: Iterable[Measurement]) -> ClockMask:
        """With those of the rows left out for a stop that are learnt in settled terms."""
        return replace(
            self, produced=tuple(row for row in stood if self._hour(row) in self.energies)
        )

    def learning(self, rows: Sequence[Measurement]) -> tuple[Measurement, ...]:
        if self.produced:
            held = {row.starts_at for row in rows}
            added = (row for row in self.produced if row.starts_at not in held)
            rows = sorted((*rows, *added), key=lambda row: row.starts_at)
        return tuple(self._as_learnt(row) for row in rows if not self.excludes(row))

    def _as_learnt(self, row: Measurement) -> Measurement:
        hour = self._hour(row)
        if hour is None or hour not in self.energies:
            return row
        return replace(row, energy_mwh=self.energies[hour])

    def filed(self, rows: Sequence[Measurement]) -> tuple[Measurement, ...]:
        """The rows of the last day as it is judged: in settled terms where they are learnt so.
        A day that is left out as a whole keeps its rows, which then name the reason."""
        if not self.energies:
            return tuple(rows)
        learnt = self.learning(rows)
        days = {_market_day(row.starts_at) for row in learnt}
        whole = (row for row in rows if self.excludes(row))
        return (*learnt, *(row for row in whole if _market_day(row.starts_at) not in days))

    def applied(self, rows: Sequence[Measurement]) -> dict[str, object]:
        removed = frozenset(
            (r.starts_at.astimezone(UTC), r.snapshot.pk)
            for r in rows
            if r.snapshot is not None and self.excludes(r)
        )
        since = self.pin["episode"]
        first = min(
            (
                s.astimezone(TIMEZONE).date().isoformat()
                for s, _ in removed
                if since and s.astimezone(TIMEZONE).date().isoformat() >= since
            ),
            default=None,
        )
        return {**self.pin, "applied": intervals_of(removed), "since": first}


def panels_alone(row: Row | None) -> bool:
    return (
        row is not None and row.storage.present is False and row.other_generation.present is False
    )


def _observations(
    paired: PairedReadings,
    rows: Sequence[Row],
    lat: float,
    lon: float,
    through: date,
    cache: Sun,
) -> tuple[dict[date, dict[date, clock.Observation]], dict[date, set[int]]]:
    if (
        not paired.identity
        or not -90 <= lat <= 90
        or not -180 <= lon <= 180
        or not paired.hours.get(_RT)
        or not paired.hours.get(_SETTLEMENT)
    ):
        return {}, {}
    vectors: dict[date, dict[str, list[float]]] = defaultdict(dict)
    sources: dict[date, set[int]] = defaultdict(set)
    for kind, hours in paired.hours.items():
        for stamp, (value, pk) in sorted(hours.items()):
            day = stamp.astimezone(TIMEZONE).date()
            if day <= through:
                sources[day].add(pk)
                vectors[day].setdefault(kind, []).append(value)
    periods: dict[date, dict[date, clock.Observation]] = defaultdict(dict)
    for day, kinds in sorted(vectors.items()):
        installed = in_force(rows, day)
        if not panels_alone(installed):
            continue
        light = daylight_of(day, lat, lon, cache)
        if light is None:
            continue
        for kind in kinds:
            if (kind, day) in paired.invalid:
                kinds[kind] = [float("nan")]
        boundary = max(
            (r.first_day for r in rows if r.first_day <= day and not panels_alone(r)),
            default=date.min,
        )
        periods[boundary][day] = clock.assess(kinds.get(_RT, []), kinds.get(_SETTLEMENT, []), light)
    return periods, sources


def _suspect_hours(paired: PairedReadings, suspect: Collection[date]) -> Hours:
    return frozenset(
        (stamp, pk)
        for stamp, (_, pk) in paired.hours[_RT].items()
        if stamp.astimezone(TIMEZONE).date() in suspect
    )


def clock_groups(
    paired: PairedReadings, rows: Sequence[Row], lat: float, lon: float, dates: set[date]
) -> Iterator[tuple[list[date], Hours]]:
    """Cutoffs that can share a reading stream until a recovery reinstates an earlier day."""
    ordered = sorted(dates)
    through = ordered[-1]
    periods, _ = _observations(paired, rows, lat, lon, through, {})
    suspect: set[date] = set()
    released: dict[date, date] = {}
    for days in periods.values():
        result = clock.decision(days, through, clock.PROVEN_OFFSETS)
        suspect.update(result.suspect)
        released.update(result.released)

    # Split only if a requested cutoff saw the exclusion before its release.
    breaks = {len(ordered)}
    for day, recovery in released.items():
        end = bisect_left(ordered, recovery)
        if end and day <= ordered[end - 1]:
            breaks.add(end)
    start = 0
    for end in sorted(breaks):
        last = ordered[end - 1]
        excluded = {d for d in suspect if d <= last}
        excluded.update(d for d, recovery in released.items() if d <= last < recovery)
        yield ordered[start:end], _suspect_hours(paired, excluded) if excluded else frozenset()
        start = end


def clock_mask(
    paired: PairedReadings | None,
    rows: Sequence[Row],
    lat: float,
    lon: float,
    through: date,
    cutoff: datetime,
    cache: Sun,
) -> ClockMask | None:
    if not paired or not paired.identity:
        return None
    identity = paired.identity
    periods, sources = _observations(paired, rows, lat, lon, through, cache)
    suspect: dict[date, int] = {}
    support: dict[str, object] = {}
    since = None
    for days in periods.values():
        result = clock.decision(days, through, clock.PROVEN_OFFSETS)
        suspect.update(result.suspect)
        since = result.since
        for month, dates in result.support.items():
            support[month.isoformat()] = {
                "comparable": sum(days[d].comparable for d in dates),
                "votes": {
                    str(k): sum(days[d].vote == k for d in dates)
                    for k in sorted(
                        {days[d].vote for d in dates if days[d].vote is not None}, key=str
                    )
                },
                "pairs": [
                    [
                        d.isoformat(),
                        days[d].vote,
                        days[d].provisional_mwh,
                        days[d].settlement_mwh,
                        sorted(sources[d]),
                    ]
                    for d in dates
                ],
            }
    current = in_force(rows, through)
    if not panels_alone(current) or any(
        not panels_alone(r) and since and since < r.first_day <= through for r in rows
    ):
        since = None
    if not suspect:
        return None
    intervals = _suspect_hours(paired, suspect)
    pin = {
        "rule": clock.RULE,
        "cutoff": cutoff.isoformat(),
        "through": through.isoformat(),
        "connection": identity.connection_id,
        "period": identity.period_start,
        "rt": identity.realtime_id,
        "settlement": identity.settlement_id,
        "support": support,
        "offsets": {d.isoformat(): k for d, k in suspect.items()},
        "provisional_mwh": {
            d.isoformat(): row.provisional_mwh
            for period in periods.values()
            for d, row in period.items()
            if d in suspect
        },
        "episode": since.isoformat() if since else None,
        "suspect": intervals_of(intervals),
        "fallback": False,
    }
    return ClockMask(pin, intervals)
