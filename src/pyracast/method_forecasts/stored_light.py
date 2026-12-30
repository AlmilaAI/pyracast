"""Read-only access to stored satellite GHI observations for stop verification."""

from collections import defaultdict
from collections.abc import Mapping
from datetime import date, datetime, timedelta
from statistics import median
from zoneinfo import ZoneInfo

from pyracast.hosted_weather.satellite_light import light_days, light_hours
from pyracast.openmeteo.satellite import HOUR, LIGHT_DELAY
from pyracast.openmeteo.series import Point


def stored_satellite_light(
    latitude: float, longitude: float, first_utc: date, last_utc: date
) -> dict[datetime, tuple[float | None, ...]]:
    """Read stored satellite GHI observations per UTC hour without making network requests."""
    utc_days = [
        first_utc + timedelta(days=offset) for offset in range((last_utc - first_utc).days + 1)
    ]
    rows = light_days(Point(latitude, longitude), utc_days)
    hours: dict[datetime, tuple[float | None, ...]] = {}
    for row in rows.values():
        hours.update(light_hours(row))
    return hours


def stored_light_of_days(
    latitude: float, longitude: float, zone: str, first: date, last: date, known_at: datetime
) -> Mapping[date, float]:
    """W m-2 h of each local day that a satellite saw: the sum of its hours, each the median of
    the satellites that saw it. An hour counts from when a live forecast could have had it: a row
    says only when it was last fetched, which for old days is long after."""
    days: defaultdict[date, float] = defaultdict(float)
    hours = stored_satellite_light(latitude, longitude, first - timedelta(days=1), last)
    for start, seen in hours.items():
        known = [value for value in seen if value is not None]
        if known and start + HOUR + LIGHT_DELAY <= known_at:
            days[start.astimezone(ZoneInfo(zone)).date()] += median(known)
    return days
