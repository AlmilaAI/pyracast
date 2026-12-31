"""Keeps the older runs of ECMWF's models over the country, one read at a time behind all other
work, and gives new points their past from them."""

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
from pyracast.openmeteo.series import Model, Point
from pyracast.update_clock import QUIET_BEFORE, past_days_rest

from .collection import only_reading
from .country import COUNTRY_ROADS, COUNTRY_SOURCES, in_country, steps_around
from .models import CountryRun
from .reading.child import ReadRun, read_apart
from .runs import DAY, HISTORY_DAYS, HOSTED_MODELS, Road, Run, Source
from .values import digest

logger = logging.getLogger(__name__)
# The provider's public store gives the runs of its last 80 days point by point.
COPY_AFTER = timedelta(days=70)
READ_SECONDS = 90.0
FIRST_RETRY = timedelta(minutes=10)
LONGEST_RETRY = timedelta(days=7)
_SOURCES = {HOSTED_MODELS[source]: source for source in COUNTRY_SOURCES}
# How long to rest since the last run was read, or None while other work goes first.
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


def _next_run(now: datetime) -> tuple[Run, datetime | None] | None:
    """The run whose turn it is, and when the last one was read or failed; none while one is on
    its way to a worker."""
    wanted = wanted_runs(now)
    rows = CountryRun.objects.filter(starts_at__gte=wanted[-1].starts_at).values_list(
        "source", "starts_at", "next_ask_at", "read_at"
    )
    asked = {Run(Source(source), starts_at): (due, read) for source, starts_at, due, read in rows}
    if any(due and due > now and read is None for due, read in asked.values()):
        return None
    last = max((read for _, read in asked.values() if read), default=None)
    for run in wanted:
        if run not in asked or ((due := asked[run][0]) and due <= now):
            return run, last
    return None


def _resting(now: datetime) -> bool:
    """From 08:20 to 10:00 in Istanbul nothing is read beside the daily email."""
    return past_days_rest(now) or past_days_rest(now + QUIET_BEFORE)


def _has_its_turn(run: Run, last: datetime | None, now: datetime, pause: Pause) -> bool:
    if _resting(now) or (rest := pause(now, run.source)) is None:
        return False
    return last is None or now >= last + rest


def dispatch_country_run(actor: Actor[[int], None], *, now: datetime, pause: Pause) -> int:
    """Sends the next run to a worker. A failure stays here, as no forecast waits for these runs."""
    try:
        return _dispatch(actor, now, pause)
    except Exception as error:
        logger.warning("country_run_not_sent error_type=%s", type(error).__name__)
        close_old_connections()
        return 0


def _dispatch(actor: Actor[[int], None], now: datetime, pause: Pause) -> int:
    # The one question of a cycle in which the copy is whole.
    if _resting(now) or (found := _next_run(now)) is None:
        return 0
    run, last = found
    if not _has_its_turn(run, last, now, pause) or queue_full(actor, logger):
        return 0
    CountryRun.objects.bulk_create(
        [CountryRun(source=run.source, starts_at=run.starts_at, next_ask_at=now)],
        ignore_conflicts=True,
    )
    _missing(run).update(next_ask_at=now + DISPATCH_RESERVATION, read_at=None)
    actor.send(run.job)
    return 1


def _missing(run: Run) -> QuerySet[CountryRun]:
    return CountryRun.objects.filter(
        source=run.source, starts_at=run.starts_at, content__isnull=True
    )


def deliver_country_run(job: int, *, pause: Pause) -> None:
    """Reads one run. What may go first is asked again here, as its message may have waited; a run
    put off for that has not failed. A second message for a run that failed does nothing."""
    run = Run.of_job(job)
    on_its_way = _missing(run).filter(read_at=None)
    with only_reading() as free:
        now = timezone.now()
        if not on_its_way.exists():
            return
        last = CountryRun.objects.aggregate(at=Max("read_at"))["at"]
        if not free or not _has_its_turn(run, last, now, pause):
            on_its_way.update(next_ask_at=now)
            return
        for road in COUNTRY_ROADS:
            try:
                answer = read_apart(run, road, (), seconds=READ_SECONDS)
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


def _keep(run: Run, road: Road, answer: ReadRun) -> None:
    # A run that is held is never replaced.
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
        now = timezone.now()
        _missing(run).update(failures=row.failures + 1, next_ask_at=now + wait, read_at=now)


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
