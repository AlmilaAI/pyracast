"""Read-only access to stored satellite GHI observations for stop verification."""

from datetime import date, datetime, timedelta

from pyracast.hosted_weather.satellite_light import light_days, light_hours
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
