"""WeatherNext's runs from before its live ones: which are kept, and from when they are read."""

from collections.abc import Collection
from datetime import UTC, date, datetime

from django.conf import settings

from pyracast.plants.past_start import back_to_learning

from .models import WeatherNextBox
from .runs import (
    DAY,
    FIRST_ARCHIVED_DAY,
    FIRST_WEATHERNEXT_DAY,
    HISTORY_DAYS,
    WEATHERNEXT_LIVE_FROM,
    Run,
    weathernext_runs,
)


def days_beyond_a_year(now: datetime) -> int:
    """How far the learning of the first past day reaches back before a year of history."""
    year = now.astimezone(UTC).date() - (HISTORY_DAYS - 1) * DAY
    return (year - back_to_learning(year)).days


def archived_runs(now: datetime) -> list[Run]:
    """The dawn runs, newest first, of the days that history still reaches."""
    last = WEATHERNEXT_LIVE_FROM.date()
    days = HISTORY_DAYS + days_beyond_a_year(now)
    first = max(FIRST_ARCHIVED_DAY, now.astimezone(UTC).date() - (days - 1) * DAY)
    return [weathernext_runs(last - back * DAY)[0] for back in range((last - first).days + 1)]


def missing_archived_runs(now: datetime, *, boxes: Collection[datetime] | None = None) -> list[Run]:
    """Those without a box; `boxes` are the starts of the ones that are held, where known."""
    runs = archived_runs(now)
    if boxes is None:
        boxes = set(
            WeatherNextBox.objects.filter(
                starts_at__in=[run.starts_at for run in runs]
            ).values_list("starts_at", flat=True)
        )
    return [run for run in runs if run.starts_at not in boxes]


def first_weathernext_day(now: datetime, *, boxes: Collection[datetime] | None = None) -> date:
    """The first day whose run forecasts read. The archive opens with its switch, and only whole:
    a day calculated on a part of its history would keep that estimate."""
    if settings.PYRACAST_WEATHERNEXT_PAST and not missing_archived_runs(now, boxes=boxes):
        return FIRST_ARCHIVED_DAY
    return FIRST_WEATHERNEXT_DAY
