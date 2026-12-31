from collections.abc import Iterator, Sequence
from datetime import UTC, date, datetime, time, timedelta

from pyracast.background.clock import Clock
from pyracast.background.deadlines import LAST_REQUEST_START
from pyracast.hosted_weather.models import SatelliteLightDay, Usage
from pyracast.hosted_weather.satellite_light import (
    HOURS_A_DAY,
    every_satellite_answered,
    last_asked,
    light_days,
    note_refusal,
    only_refused,
    store_light,
)
from pyracast.openmeteo.access import Mode, configured_access
from pyracast.openmeteo.client import OpenMeteoError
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
    rows = light_days(point, utc_days)
    held = {day: row for day, row in rows.items() if not only_refused(row)}
    wanted = [
        day
        for day in utc_days
        if _first_hour_passed(day, now) and (day not in held or _may_still_come(held[day], now))
    ]
    return all(_fetch(point, batch, clock) for batch in _batches(wanted))


def ask_for_late_light(point: Point, utc_days: Sequence[date], clock: Clock) -> None:
    """Asks for each day that a satellite is still silent about whenever its age has doubled since
    it was last asked for. The first refusal ends the turn."""
    now = clock.now()
    held = light_days(point, utc_days)
    wanted = [day for day in utc_days if day not in held or _twice_as_old(held[day], now)]
    for batch in _batches(wanted):
        try:
            _fetch(point, batch, clock)
        except OpenMeteoError as error:
            # Our own limits refuse before the source is asked; that costs the days no time.
            if "provider" in error.code:
                note_refusal(point, batch, now)
            raise


def _batches(wanted: list[date]) -> Iterator[list[date]]:
    while wanted:
        batch = [day for day in wanted if day - wanted[0] < DAYS_A_REQUEST * DAY]
        yield batch
        wanted = wanted[len(batch) :]


def _fetch(point: Point, batch: Sequence[date], clock: Clock) -> bool:
    """Whether the job still had time; where no satellite light is to be had, nothing is asked."""
    access = configured_access()
    if access.mode != Mode.PAID or not satellite_area_supported(point.latitude, point.longitude):
        return True

    def within_time() -> bool:
        return clock.elapsed() < LAST_REQUEST_START.total_seconds()

    if not within_time():
        return False
    request = SatelliteRequest(
        point.latitude, point.longitude, _start_of(batch[0]), _start_of(batch[-1] + DAY)
    )
    recent = batch[0] > clock.now().date() - DAILY_DAYS
    usage = Usage.SATELLITE if recent else Usage.SATELLITE_BACKFILL
    light = fetch_light(request, access, now=clock.now, usage=usage, within_time=within_time)
    store_light(point, light, batch)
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
    return now - start >= 2 * (last_asked(row) - start) and not every_satellite_answered(row)


def purge_old_light(cutoff: datetime, limit: int) -> int:
    old = SatelliteLightDay.objects.filter(utc_date__lt=cutoff.date()).order_by("utc_date", "pk")
    deleted, _ = SatelliteLightDay.objects.filter(pk__in=old.values("pk")[:limit]).delete()
    return deleted
