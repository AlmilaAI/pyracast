"""WeatherNext's runs from before its live ones: which are kept, and from when they are read."""

from collections.abc import Collection
from dataclasses import dataclass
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


def _first_day_of_history(now: datetime) -> date:
    days = HISTORY_DAYS + days_beyond_a_year(now)
    return now.astimezone(UTC).date() - (days - 1) * DAY


def archived_runs(now: datetime) -> list[Run]:
    """The dawn runs, newest first, of the days that history still reaches."""
    last, first = WEATHERNEXT_LIVE_FROM.date(), max(FIRST_ARCHIVED_DAY, _first_day_of_history(now))
    return [weathernext_runs(last - back * DAY)[0] for back in range((last - first).days + 1)]


def held_boxes() -> set[datetime]:
    return set(WeatherNextBox.objects.values_list("starts_at", flat=True))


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


@dataclass(frozen=True, slots=True)
class PastRuns:
    """What the past of a point may be cut from. `others` stand beside each day's dawn run and are
    only ever cut from their boxes."""

    first_dawn: date
    others: frozenset[Run]
    # Whether the switch asks for the whole archive and none of its runs is missing.
    whole: bool = False


def past_runs(now: datetime, *, boxes: Collection[datetime] | None = None) -> PastRuns:
    """The archive opens with its switch, and each part only whole: a day calculated on a part of
    its history would keep that estimate. `boxes` are the starts of the ones held, where known."""
    days = (now.astimezone(UTC).date() - FIRST_BID_DAY).days + 1
    switch = settings.PYRACAST_WEATHERNEXT_PAST
    if boxes is None:
        boxes = held_boxes() if switch or days > 0 else ()
    read_live = (bid_run(FIRST_BID_DAY + n * DAY) for n in range(days))
    others = frozenset(run for run in read_live if run.starts_at in boxes)
    if not switch or any(run.starts_at not in boxes for run in archived_runs(now)):
        return PastRuns(FIRST_WEATHERNEXT_DAY, others)
    if switch == "all":
        first = _first_day_of_history(now)
        rest = [run for run in rest_of_the_archive(now) if run.day >= first]
        if all(run.starts_at in boxes for run in rest):
            return PastRuns(FIRST_ARCHIVED_DAY, others.union(rest), whole=True)
    return PastRuns(FIRST_ARCHIVED_DAY, others)
