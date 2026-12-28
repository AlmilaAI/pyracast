from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime
from typing import Any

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


def _light(day: date, lat: float, lon: float, cache: Sun) -> tuple[float, float] | None:
    key = day, lat, lon
    if key not in cache:
        start, end = local_day_bounds(day, str(TIMEZONE))
        light = daylight_window(day, str(TIMEZONE), lat, lon)
        cache[key] = None
        if end - start == 24 * HOUR and light.sunrise and light.sunset:
            cache[key] = (light.sunrise - start) / HOUR, (light.sunset - start) / HOUR
    return cache[key]


def _intervals(hours: Hours) -> list[list[str | int]]:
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


def excluded_starts(inputs: Mapping[str, Any]) -> frozenset[datetime]:
    pin = inputs.get("provisional_clock") or {}
    return frozenset(start for start, _ in _hours(pin.get("applied") or ()))


@dataclass(frozen=True)
class ClockMask:
    pin: Mapping[str, Any]
    suspect: Hours

    @classmethod
    def recorded(cls, pin: Mapping[str, Any]) -> ClockMask:
        return cls(pin, _hours(pin["suspect"]))

    def excludes(self, row: Measurement) -> bool:
        return (
            not self.pin.get("fallback")
            and row.source == _RT
            and row.snapshot is not None
            and (row.starts_at.astimezone(UTC), row.snapshot.pk) in self.suspect
        )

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
        return {**self.pin, "applied": _intervals(removed), "since": first}


def _solar(row: Row | None) -> bool:
    return (
        row is not None and row.storage.present is False and row.other_generation.present is False
    )


def clock_mask(
    paired: PairedReadings | None,
    rows: Sequence[Row],
    lat: float,
    lon: float,
    through: date,
    cutoff: datetime,
    cache: Sun,
) -> ClockMask | None:
    if (
        not paired
        or not paired.identity
        or not -90 <= lat <= 90
        or not -180 <= lon <= 180
        or not paired.hours.get(_RT)
        or not paired.hours.get(_SETTLEMENT)
    ):
        return None
    identity = paired.identity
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
        if not _solar(installed):
            continue
        light = _light(day, lat, lon, cache)
        if light is None:
            continue
        for kind in kinds:
            if (kind, day) in paired.invalid:
                kinds[kind] = [float("nan")]
        boundary = max(
            (r.first_day for r in rows if r.first_day <= day and not _solar(r)),
            default=date.min,
        )
        periods[boundary][day] = clock.assess(kinds.get(_RT, []), kinds.get(_SETTLEMENT, []), light)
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
    if not _solar(current) or any(
        not _solar(r) and since and since < r.first_day <= through for r in rows
    ):
        since = None
    if not suspect:
        return None
    intervals = frozenset(
        (stamp, pk)
        for stamp, (_, pk) in paired.hours[_RT].items()
        if stamp.astimezone(TIMEZONE).date() in suspect
    )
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
        "suspect": _intervals(intervals),
        "fallback": False,
    }
    return ClockMask(pin, intervals)
