from collections.abc import Sequence
from datetime import UTC, date, datetime, time, timedelta

from pyracast.background.clock import Clock
from pyracast.background.deadlines import LAST_REQUEST_START
from pyracast.hosted_weather.models import SatelliteLightDay, Usage
from pyracast.hosted_weather.satellite_light import (
    HOURS_A_DAY,
    every_satellite_answered,
    light_days,
    store_light,
)
from pyracast.openmeteo.access import Mode, configured_access
from pyracast.openmeteo.satellite import (
    HOUR,
    LIGHT_DELAY,
    MAX_HOURS,
    SatelliteRequest,
    satellite_area_supported,
)
from pyracast.openmeteo.series import Point

from .weather_requests import fetch_outage_light

fetch_light = fetch_outage_light

DAY = timedelta(days=1)
LIGHT_KEPT = timedelta(days=150)
DAYS_A_REQUEST = MAX_HOURS // HOURS_A_DAY
# Longer spans come from a file of past production and leave the paid daily reserve alone.
DAILY_DAYS = timedelta(days=7)
# A satellite that was silent about a day usually still delivers it within a few days.
LATE_LIGHT = timedelta(days=3)


def fetch_missing_light(point: Point, utc_days: Sequence[date], clock: Clock) -> bool:
    """Whether every day that has begun was asked for; the job's time may end before."""
    now = clock.now()
    held = light_days(point, utc_days)
    wanted = [
        day
        for day in utc_days
        if _first_hour_passed(day, now) and (day not in held or _may_still_come(held[day], now))
    ]
    return _fetch(point, wanted, clock)


def ask_for_late_light(point: Point, utc_days: Sequence[date], clock: Clock) -> None:
    """Ask for old days that a satellite is silent about, each time their age has doubled."""
    now = clock.now()
    held = light_days(point, utc_days)
    _fetch(
        point, [day for day in utc_days if day not in held or _twice_as_old(held[day], now)], clock
    )


def _fetch(point: Point, wanted: Sequence[date], clock: Clock) -> bool:
    access = configured_access()
    if access.mode != Mode.PAID or not satellite_area_supported(point.latitude, point.longitude):
        return True

    def within_time() -> bool:
        return clock.elapsed() < LAST_REQUEST_START.total_seconds()

    while wanted:
        if not within_time():
            return False
        batch = [day for day in wanted if day - wanted[0] < DAYS_A_REQUEST * DAY]
        request = SatelliteRequest(
            point.latitude,
            point.longitude,
            _start_of(batch[0]),
            _start_of(batch[-1] + DAY),
        )
        recent = batch[0] > clock.now().date() - DAILY_DAYS
        usage = Usage.SATELLITE if recent else Usage.SATELLITE_BACKFILL
        light = fetch_light(request, access, now=clock.now, usage=usage, within_time=within_time)
        store_light(point, light, batch)
        wanted = wanted[len(batch) :]
    return True


def _start_of(utc_day: date) -> datetime:
    return datetime.combine(utc_day, time(), UTC)


def _first_hour_passed(utc_day: date, now: datetime) -> bool:
    return _start_of(utc_day) + HOUR <= now


def _may_still_come(row: SatelliteLightDay, now: datetime) -> bool:
    return (
        row.utc_date > (now - LATE_LIGHT).date()
        and row.fetched_at <= now - LIGHT_DELAY
        and not every_satellite_answered(row)
    )


def _twice_as_old(row: SatelliteLightDay, now: datetime) -> bool:
    start = _start_of(row.utc_date)
    return now - start >= 2 * (row.fetched_at - start) and not every_satellite_answered(row)


def purge_old_light(cutoff: datetime, limit: int) -> int:
    old = SatelliteLightDay.objects.filter(utc_date__lt=cutoff.date()).order_by("utc_date", "pk")
    deleted, _ = SatelliteLightDay.objects.filter(pk__in=old.values("pk")[:limit]).delete()
    return deleted
