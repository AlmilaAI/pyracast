"""WeatherNext's runs from before its live ones: which are kept, and from when they are read."""

from collections.abc import Collection
from datetime import UTC, date, datetime

from django.conf import settings

from pyracast.plants.past_start import back_to_learning

from .models import WeatherNextBox
from .runs import (
    DAY,
    FIRST_ARCHIVED_DAY,
    FIRST_BID_DAY,
    FIRST_WEATHERNEXT_DAY,
    FIRST_WEATHERNEXT_FILE,
    HISTORY_DAYS,
    WEATHERNEXT_LIVE_FROM,
    Run,
    bid_run,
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
    return _without_a_box(archived_runs(now), boxes)


def _without_a_box(runs: list[Run], boxes: Collection[datetime] | None = None) -> list[Run]:
    """`boxes` are the starts of the ones that are held, where known."""
    if boxes is None:
        boxes = set(
            WeatherNextBox.objects.filter(
                starts_at__in=[run.starts_at for run in runs]
            ).values_list("starts_at", flat=True)
        )
    return [run for run in runs if run.starts_at not in boxes]


def rest_of_the_archive(now: datetime) -> list[Run]:
    """What the first past days need beside it, newest first: the runs of 00 UTC for the decisions
    of the market, and the dawn runs of the months before it, from which they learn."""
    last = min(FIRST_BID_DAY - DAY, now.astimezone(UTC).date())
    days = (last - back * DAY for back in range((last - FIRST_WEATHERNEXT_FILE.date()).days))
    return [
        run
        for day in days
        for run in (bid_run(day), *([weathernext_runs(day)[0]] if day < FIRST_ARCHIVED_DAY else ()))
        if run.starts_at >= FIRST_WEATHERNEXT_FILE
    ]


def missing_from_the_rest(now: datetime) -> list[Run]:
    return _without_a_box(rest_of_the_archive(now))


def rest_to_cut(now: datetime) -> frozenset[Run]:
    """The rest, once its own value of the switch is set and it is whole."""
    if settings.PYRACAST_WEATHERNEXT_PAST != "all" or missing_from_the_rest(now):
        return frozenset()
    return frozenset(rest_of_the_archive(now))


def first_weathernext_day(now: datetime, *, boxes: Collection[datetime] | None = None) -> date:
    """The first day whose run forecasts read. The archive opens with its switch, and only whole:
    a day calculated on a part of its history would keep that estimate."""
    if settings.PYRACAST_WEATHERNEXT_PAST and not missing_archived_runs(now, boxes=boxes):
        return FIRST_ARCHIVED_DAY
    return FIRST_WEATHERNEXT_DAY
