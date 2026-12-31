"""Keeps the older runs of ECMWF's models and WeatherNext over the country, one read at a time
behind all other work, and gives new points their past from ECMWF's."""

import logging
import zlib
from collections.abc import Callable, Collection
from dataclasses import dataclass
from datetime import UTC, datetime, time, timedelta

from django.db import close_old_connections
from django.db.models import Max, QuerySet
from django.utils import timezone
from dramatiq import Actor

from pyracast.background.deadlines import DISPATCH_RESERVATION
from pyracast.background.failures import queue_full
from pyracast.hosted_weather.plan import (
    NAMED_PURCHASE_CYCLES,
    NAMED_RUN_LOOKBACK,
    SINGLE_RUNS_FROM,
    HistoryItem,
)
from pyracast.openmeteo.client import OpenMeteoError
from pyracast.openmeteo.public_store.child import HeldSteps
from pyracast.openmeteo.public_store.objects import unreadable
from pyracast.openmeteo.series import Model, Point
from pyracast.update_clock import QUIET_BEFORE, past_days_rest

from .archive import archived_runs, missing_archived_runs
from .collection import only_reading
from .country import COUNTRY_ROADS, COUNTRY_SOURCES, in_country, steps_around
from .models import CountryRun, WeatherNextBox
from .reading.child import MOST_SECONDS, ReadRun, read_apart
from .reading.weathernext_files import BOX_SHAPE
from .runs import (
    DAY,
    HISTORY_DAYS,
    HOSTED_MODELS,
    Road,
    Run,
    Source,
)
from .values import ValuesError, digest, unpacked

logger = logging.getLogger(__name__)
# The provider's public store gives the runs of its last 80 days point by point.
COPY_AFTER = timedelta(days=70)
READ_SECONDS = 90.0
LONGEST_READING = timedelta(seconds=MOST_SECONDS)
FIRST_RETRY = timedelta(minutes=10)
LONGEST_RETRY = timedelta(days=7)
_SOURCES = {HOSTED_MODELS[source]: source for source in COUNTRY_SOURCES}
# An archived WeatherNext run holds the one place for reading up to a minute, so it stays clear of
# the hours in which a live run may still change a plan: 08:20 to 15:30 in Istanbul.
_PLANS_FROM_UTC, _PLANS_UNTIL_UTC = time(5, 20), time(12, 30)

type Pause = Callable[[datetime, Source], timedelta | None]


def wanted_runs(now: datetime) -> list[Run]:
    """Those that a point opened now needs and the store will soon have lost, newest first."""
    last = (now - COPY_AFTER).astimezone(UTC).date()
    first = max(
        SINGLE_RUNS_FROM.date(),
        now.astimezone(UTC).date() - HISTORY_DAYS * DAY - NAMED_RUN_LOOKBACK,
    )
    return [
        Run(source, datetime.combine(last - back * DAY, time(cycle), UTC))
        for back in range((last - first).days + 1)
        for cycle, models in reversed(NAMED_PURCHASE_CYCLES)
        for source in COUNTRY_SOURCES
        if HOSTED_MODELS[source] in models
    ]


@dataclass(frozen=True, slots=True)
class OlderRuns:
    held: int
    wanted: int


def older_runs(now: datetime) -> OlderRuns:
    wanted = wanted_runs(now)
    held = CountryRun.objects.filter(
        content__isnull=False,
        starts_at__gte=wanted[-1].starts_at,
        starts_at__lte=wanted[0].starts_at,
    )
    return OlderRuns(held.count(), len(wanted))


def archive_kept(now: datetime) -> OlderRuns:
    wanted = len(archived_runs(now))
    return OlderRuns(wanted - len(missing_archived_runs(now)), wanted)


def _next_run(now: datetime) -> Run | None:
    """The archive is looked at only once no run of ECMWF is due."""
    run = None if _resting(Source.IFS, now) else _first_due(wanted_runs(now), now)
    if run is None and not _resting(Source.WEATHERNEXT, now):
        run = _first_due(missing_archived_runs(now), now)
    return run


def _first_due(runs: list[Run], now: datetime) -> Run | None:
    if not runs:
        return None
    asked = {
        Run(Source(source), starts_at): next_ask_at
        for source, starts_at, next_ask_at in CountryRun.objects.filter(
            starts_at__gte=min(run.starts_at for run in runs)
        ).values_list("source", "starts_at", "next_ask_at")
    }
    return next(
        (run for run in runs if run not in asked or ((at := asked[run]) and at <= now)), None
    )


def _resting(source: Source, now: datetime) -> bool:
    """From 08:20 to 10:00 in Istanbul nothing is read beside the daily email."""
    if source == Source.WEATHERNEXT:
        # None starts that its longest time could carry into those hours.
        clocks = (at.astimezone(UTC).time() for at in (now, now + LONGEST_READING))
        return any(_PLANS_FROM_UTC <= clock < _PLANS_UNTIL_UTC for clock in clocks)
    return past_days_rest(now) or past_days_rest(now + QUIET_BEFORE)


def dispatch_country_run(actor: Actor[[int], None], *, now: datetime, pause: Pause) -> int:
    """Sends the next run to a worker. `pause` tells how long to rest since the last one, or None
    while other work goes first. A failure stays here, as no forecast waits for these runs."""
    try:
        return _dispatch(actor, now, pause)
    except Exception as error:
        logger.warning("country_run_not_sent error_type=%s", type(error).__name__)
        close_old_connections()
        return 0


def _dispatch(actor: Actor[[int], None], now: datetime, pause: Pause) -> int:
    if (run := _next_run(now)) is None or (rest := pause(now, run.source)) is None:
        return 0
    last = CountryRun.objects.aggregate(at=Max("read_at"))["at"]
    if (last is not None and now < last + rest) or queue_full(actor, logger):
        return 0
    CountryRun.objects.bulk_create(
        [CountryRun(source=run.source, starts_at=run.starts_at, next_ask_at=now)],
        ignore_conflicts=True,
    )
    if (
        not _missing(run)
        .filter(next_ask_at__lte=now)
        .update(next_ask_at=now + DISPATCH_RESERVATION)
    ):
        return 0
    actor.send(run.job)
    return 1


def _missing(run: Run) -> QuerySet[CountryRun]:
    return CountryRun.objects.filter(
        source=run.source, starts_at=run.starts_at, content__isnull=True
    )


def deliver_country_run(job: int, *, pause: Pause) -> None:
    """Reads one run. What may go first is asked again here, as its message may have waited; a run
    put off for that has not failed."""
    run = Run.of_job(job)
    archived = run.source == Source.WEATHERNEXT
    with only_reading() as free:
        now = timezone.now()
        if archived and WeatherNextBox.objects.filter(starts_at=run.starts_at).exists():
            _missing(run).delete()
            return
        if not _missing(run).exists():
            return
        if not free or _resting(run.source, now) or pause(now, run.source) is None:
            _missing(run).update(next_ask_at=now)
            return
        for road in (Road.GOOGLE,) if archived else COUNTRY_ROADS:
            try:
                answer = _read(run, road)
            except OpenMeteoError as error:
                logger.info(
                    "country_run_not_read source=%s run=%s road=%s reason=%s status=%s",
                    run.source.name,
                    run.starts_at.isoformat(),
                    road.value,
                    error.code,
                    error.status_code,
                )
            else:
                _keep(run, road, answer)
                return
        _ask_later(run)


def _read(run: Run, road: Road) -> ReadRun:
    if run.source != Source.WEATHERNEXT:
        return read_apart(run, road, (), seconds=READ_SECONDS)
    answer = read_apart(run, road, (), seconds=MOST_SECONDS)
    try:
        unpacked(answer.content, BOX_SHAPE, 1)
    except ValuesError as error:
        raise unreadable() from error
    return answer


def _keep(run: Run, road: Road, answer: ReadRun) -> None:
    # A run that is held is never replaced.
    if run.source == Source.WEATHERNEXT:
        WeatherNextBox.objects.get_or_create(
            starts_at=run.starts_at,
            defaults={
                "published_at": answer.published_at,
                "first_seen_at": answer.first_seen_at,
                "downloaded_bytes": answer.downloaded_bytes,
                "content": answer.content,
            },
        )
        _missing(run).delete()
    else:
        _missing(run).update(
            next_ask_at=None,
            road=road.value,
            published_at=answer.published_at,
            read_at=timezone.now(),
            downloaded_bytes=answer.downloaded_bytes,
            sha256=digest(answer.content),
            content=answer.content,
        )
    logger.info(
        "country_run_kept source=%s run=%s road=%s bytes=%s",
        run.source.name,
        run.starts_at.isoformat(),
        road.value,
        answer.downloaded_bytes,
    )


def _ask_later(run: Run) -> None:
    for row in _missing(run):
        wait = min(FIRST_RETRY * 4 ** min(row.failures, 6), LONGEST_RETRY)
        _missing(run).update(failures=row.failures + 1, next_ask_at=timezone.now() + wait)


def _named(point: Point, items: Collection[HistoryItem]) -> dict[Run, HistoryItem]:
    """Those of the items that the country's copy can hold for the point."""
    if not in_country(point.latitude, point.longitude):
        return {}
    return {
        Run(_SOURCES[item.model], item.run_time): item
        for item in items
        if item.run_time is not None and item.model in _SOURCES
    }


def held_items(point: Point, items: Collection[HistoryItem]) -> frozenset[HistoryItem]:
    """Those whose weather at the point stands in the country's copy."""
    named = _named(point, items)
    if not named:
        return frozenset()
    held = CountryRun.objects.filter(
        content__isnull=False, starts_at__gte=min(run.starts_at for run in named)
    ).values_list("source", "starts_at")
    return frozenset(named[run] for source, at in held if (run := Run(Source(source), at)) in named)


def held_steps(
    point: Point, items: Collection[HistoryItem]
) -> dict[tuple[Model, datetime], HeldSteps]:
    """The steps around the point of each run that is held. A damaged copy counts as none."""
    named = _named(point, items)
    rows = CountryRun.objects.filter(
        content__isnull=False, starts_at__in={run.starts_at for run in named}
    )
    steps = {}
    for row in rows if named else ():
        run = Run(Source(row.source), row.starts_at)
        if run not in named:
            continue
        content = bytes(row.content or b"")
        try:
            intact = digest(content) == row.sha256
        except zlib.error:
            intact = False
        if not intact:
            logger.error("country_run_damaged id=%s", row.pk)
            continue
        steps[named[run].model, run.starts_at] = steps_around(
            run.source, Road(row.road), content, point.latitude, point.longitude
        )
    return steps
