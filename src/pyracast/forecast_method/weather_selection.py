from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from functools import lru_cache
from zoneinfo import ZoneInfo

import numpy as np

from .contract import Member, Site
from .sun import daylight_hours

HOUR = timedelta(hours=1)
DAY = timedelta(days=1)


@lru_cache(maxsize=1024)
def hours_on(day: date, zone: str) -> tuple[datetime, ...]:
    local = ZoneInfo(zone)
    first = datetime.combine(day, time.min, local).astimezone(UTC)
    end = datetime.combine(day + DAY, time.min, local).astimezone(UTC)
    if first.minute or end.minute:
        raise ValueError("Plant timezone must use whole-hour UTC offsets")
    return tuple(first + i * HOUR for i in range((end - first) // HOUR))


@lru_cache(maxsize=32)
def daylight_starts(site: Site, starts: tuple[datetime, ...]) -> frozenset[datetime]:
    epochs = np.array([int(start.timestamp()) for start in starts], dtype="datetime64[s]")
    return frozenset(
        start for start, sun_up in zip(starts, daylight_hours(site, epochs), strict=True) if sun_up
    )


def daylight_by_day(
    site: Site,
    days: Iterable[date],
    zone: str,
    *,
    calculate: Callable[[Site, tuple[datetime, ...]], frozenset[datetime]] = daylight_starts,
) -> dict[date, frozenset[datetime]]:
    hours = {day: hours_on(day, zone) for day in sorted(set(days))}
    if not hours:
        return {}
    light = calculate(site, tuple(start for starts in hours.values() for start in starts))
    return {day: light.intersection(starts) for day, starts in hours.items()}


@dataclass(frozen=True, slots=True)
class RunSummary:
    id: int
    member: Member
    kind: str
    first_hour: datetime
    hour_count: int
    version: int
    fetched_at: datetime
    available_at: datetime
    elevation_m: float
    sha256: str
    usable_mask: int

    def usable(self, start: datetime) -> bool:
        index = (start - self.first_hour) // HOUR
        return 0 <= index < self.hour_count and bool(self.usable_mask & (1 << index))

    def missing(self, daylight: Iterable[datetime]) -> tuple[datetime, ...]:
        return tuple(start for start in daylight if not self.usable(start))

    def complete(self, daylight: frozenset[datetime]) -> bool:
        if not daylight:
            return bool(self.usable_mask)
        mask = 0
        for start in daylight:
            index = (start - self.first_hour) // HOUR
            if not 0 <= index < self.hour_count:
                return False
            mask |= 1 << index
        return self.usable_mask & mask == mask


def newest_complete(
    rows: Iterable[RunSummary], daylight_for: Callable[[RunSummary], frozenset[datetime]]
) -> RunSummary | None:
    return max(
        (row for row in rows if row.complete(daylight_for(row))),
        key=lambda row: (row.version, row.id),
        default=None,
    )
