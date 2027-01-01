"""Keeps the older runs of ECMWF's models and WeatherNext over the country, one read at a time
behind all other work, and gives new points their past from ECMWF's."""

import logging
import zlib
from collections.abc import Callable, Collection
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from math import prod

from django.conf import settings
from django.db import close_old_connections, transaction
from django.db.models import DateTimeField, Exists, Max, Q, QuerySet, SmallIntegerField, Value
from django.utils import timezone
from dramatiq import Actor

from pyracast.accounts.models import ServiceCursor
from pyracast.background.deadlines import DISPATCH_RESERVATION
from pyracast.background.failures import queue_full
from pyracast.hosted_weather.plan import (
    NAMED_PURCHASE_CYCLES,
    NAMED_RUN_LOOKBACK,
    HistoryItem,
)
from pyracast.openmeteo.client import OpenMeteoError
from pyracast.openmeteo.public_store.child import HeldSteps
from pyracast.openmeteo.public_store.objects import unreadable
from pyracast.openmeteo.series import Model, Point
from pyracast.plants.past_start import first_day_with_weather
from pyracast.update_clock import QUIET_BEFORE, past_days_rest

from .archive import (
    archived_runs,
    days_beyond_a_year,
    held_boxes,
    rest_of_the_archive,
)
from .collection import only_reading
from .country import COUNTRY_ROADS, COUNTRY_SOURCES, in_country, steps_around
from .models import CountryRun, WeatherNextBox, WeatherNextRenewal
from .reading.child import MOST_SECONDS, ReadRun, read_apart
from .reading.weathernext_files import BOX_SHAPE
from .runs import (
    DAY,
    FIRST_WEATHERNEXT_FILE,
    HISTORY_DAYS,
    HOSTED_MODELS,
    Road,
    Run,
    Source,
    weathernext_runs,
)
from .values import ValuesError, digest, unpacked

logger = logging.getLogger(__name__)
# The provider's public store gives the runs of its last 80 days point by point.
COPY_AFTER = timedelta(days=70)
READ_SECONDS = 90.0
LONGEST_READING = timedelta(seconds=MOST_SECONDS)
FIRST_RETRY = timedelta(minutes=10)
LONGEST_RETRY = timedelta(days=7)
# 14 hours after the first, both archives asked each time: past days are then calculated without
# the run, as without any other that is missing. It is still asked for, in case it comes.
COUNTS_AS_MISSING_AFTER = 5
OLDER_WEATHER_UNREAD = "older_weather_unread"
# A bad run is followed by the next day's, and the store still has a run for ten days after its
# turn.
_UNREAD_FOR = timedelta(days=3)
_SOURCES = {HOSTED_MODELS[source]: source for source in COUNTRY_SOURCES}
# An archived WeatherNext run holds the one place for reading up to a minute, so it stays clear of
# the hours in which a live run may still change a plan: 08:20 to 15:30 in Istanbul.
_PLANS_FROM_UTC, _PLANS_UNTIL_UTC = time(5, 20), time(12, 30)
# How long to rest since the last run was read, or None while other work goes first.
type Pause = Callable[[datetime, Source], timedelta | None]


def wanted_runs(now: datetime) -> list[Run]:
    """Those that a point opened now needs and the store will soon have lost, newest first."""
    last = (now - COPY_AFTER).astimezone(UTC).date()
    first = max(
        first_day_with_weather() - NAMED_RUN_LOOKBACK,
        now.astimezone(UTC).date()
        - (HISTORY_DAYS + days_beyond_a_year(now)) * DAY
        - NAMED_RUN_LOOKBACK,
    )
    return [
        Run(source, datetime.combine(last - back * DAY, time(cycle), UTC))
        for back in range((last - first).days + 1)
        for cycle, models in reversed(NAMED_PURCHASE_CYCLES)
        for source in COUNTRY_SOURCES
        if HOSTED_MODELS[source] in models
    ]


def _unread(source: Source) -> dict[str, str | int]:
    """The mark of a source of which a reading began and no run has been kept since."""
    return {"scope": f"{OLDER_WEATHER_UNREAD}:{int(source)}", "workspace_id": 0}


def unread_for_days(now: datetime) -> Q:
    """The marks that have stood for days, while the source still has a run to give."""
    wanted = wanted_runs(now)
    due = {source: Q(starts_at__gte=wanted[-1].starts_at) for source in {r.source for r in wanted}}
    due[Source.WEATHERNEXT] = Q(
        starts_at__in=[run.starts_at for run in archived_runs(now) + rest_of_the_archive(now)]
    ) & ~Q(starts_at__in=WeatherNextBox.objects.values("starts_at"))
    alarm = Q(pk__in=[])
    for source, starts in due.items():
        lacking = CountryRun.objects.filter(starts, source=source, content__isnull=True)
        alarm |= Q(**_unread(source), updated_at__lte=now - _UNREAD_FOR) & Q(Exists(lacking))
    return alarm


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
    wanted = {run.starts_at for run in archived_runs(now) + rest_of_the_archive(now)}
    return OlderRuns(len(wanted & held_boxes()), len(wanted))


def ready_for_intraday(days: Collection[date], now: datetime) -> set[date]:
    runs = {weathernext_runs(day + DAY)[0].starts_at: day for day in days}
    kept = WeatherNextRenewal.objects.filter(
        starts_at__in=runs, first_seen_at__lte=now
    ).values_list("starts_at", "day")
    missing = CountryRun.objects.filter(
        source=Source.WEATHERNEXT, starts_at__in=runs, failures__gte=COUNTS_AS_MISSING_AFTER
    ).values_list("starts_at", flat=True)
    return (
        {day for start, day in runs.items() if start < FIRST_WEATHERNEXT_FILE}
        | {day for start, day in kept if runs[start] == day}
        | {runs[start] for start in missing}
    )


def _near_runs(now: datetime) -> list[Run]:
    # Yesterday is the last delivery day that the live collector has finished with.
    today = now.astimezone(UTC).date()
    return [
        weathernext_runs(today - offset * DAY)[0]
        for offset in range((today - FIRST_WEATHERNEXT_FILE.date()).days - 1)
    ]


def _next_run(now: datetime, pause: Pause) -> tuple[Run, bool] | None:
    """The run whose turn it is; none while one is on its way to a worker. WeatherNext's archive
    goes first, and ECMWF's runs use the time in which it may not be read."""
    wanted, rest = wanted_runs(now), rest_of_the_archive(now)
    columns = "source", "starts_at", "next_ask_at", "read_at"
    since = min(FIRST_WEATHERNEXT_FILE, wanted[-1].starts_at)
    never = Value(None, DateTimeField())
    boxes = WeatherNextBox.objects.filter(starts_at__gte=since).annotate(
        source=Value(0, SmallIntegerField()),
        next_ask_at=never,
        read_at=never,
    )
    renewals = WeatherNextRenewal.objects.annotate(
        source=Value(-1, SmallIntegerField()), next_ask_at=never, read_at=never
    )
    rows = CountryRun.objects.filter(starts_at__gte=since).values_list(*columns)
    kept: set[datetime] = set()
    held: set[datetime] = set()
    asked: dict[Run, tuple[datetime | None, datetime | None]] = {}
    for source, start, due, read in rows.union(
        boxes.values_list(*columns), renewals.values_list(*columns), all=True
    ):
        if source > 0:
            asked[Run(Source(source), start)] = due, read
        elif source == 0:
            held.add(start)
        else:
            kept.add(start)
    if any(due and due > now and read is None for due, read in asked.values()):
        return None
    last = max((read for _, read in asked.values() if read), default=None)

    def due_now(run: Run) -> bool:
        if run not in asked:
            return True
        at = asked[run][0]
        return at is not None and at <= now

    archive = archived_runs(now) + rest
    absent = {run for run in archive if run.starts_at not in held}
    for runs in ((run for run in archive if run in absent), iter(wanted)):
        run = next(filter(due_now, runs), None)
        if run and _has_its_turn(run, last, now, pause):
            return run, False
    if settings.PYRACAST_WEATHERNEXT_PAST != "all" or _resting(Source.WEATHERNEXT, now):
        return None
    # Both slices share the run's retry row. Finish the older archive first.
    for run in _near_runs(now):
        if run not in absent and run.starts_at not in kept and due_now(run):
            return (run, True) if _has_its_turn(run, last, now, pause) else None
    return None


def _resting(source: Source, now: datetime) -> bool:
    """From 08:20 to 10:00 in Istanbul nothing is read beside the daily email."""
    if source == Source.WEATHERNEXT:
        # None starts that its longest time could carry into those hours.
        clocks = (at.astimezone(UTC).time() for at in (now, now + LONGEST_READING))
        return any(_PLANS_FROM_UTC <= clock < _PLANS_UNTIL_UTC for clock in clocks)
    return past_days_rest(now) or past_days_rest(now + QUIET_BEFORE)


def _has_its_turn(run: Run, last: datetime | None, now: datetime, pause: Pause) -> bool:
    if _resting(run.source, now) or (rest := pause(now, run.source)) is None:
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
    if all(_resting(source, now) for source in (Source.IFS, Source.WEATHERNEXT)):
        return 0
    if (choice := _next_run(now, pause)) is None or queue_full(actor, logger):
        return 0
    run, near = choice
    CountryRun.objects.bulk_create(
        [CountryRun(source=run.source, starts_at=run.starts_at, next_ask_at=now)],
        ignore_conflicts=True,
    )
    # A worker may have written a longer wait since the choice.
    reserved = (
        _missing(run)
        .filter(next_ask_at__lte=now)
        .update(next_ask_at=now + DISPATCH_RESERVATION, read_at=None)
    )
    if reserved:
        actor.send(-run.job if near else run.job)
    return reserved


def _missing(run: Run) -> QuerySet[CountryRun]:
    return CountryRun.objects.filter(
        source=run.source, starts_at=run.starts_at, content__isnull=True
    )


def deliver_country_run(job: int, *, pause: Pause) -> None:
    """Reads one run. What may go first is asked again here, as its message may have waited; a run
    put off for that has not failed. A second message for a run that failed does nothing."""
    near = job < 0
    run = Run.of_job(abs(job))
    archived = run.source == Source.WEATHERNEXT
    on_its_way = _missing(run).filter(read_at=None)
    with only_reading() as free:
        now = timezone.now()
        boxes = WeatherNextRenewal if near else WeatherNextBox
        if archived and boxes.objects.filter(starts_at=run.starts_at).exists():
            _missing(run).delete()
            return
        if not on_its_way.exists():
            return
        last = CountryRun.objects.aggregate(at=Max("read_at"))["at"]
        if not free or not _has_its_turn(run, last, now, pause):
            on_its_way.update(next_ask_at=now)
            return
        # Before the reading, as a worker that is killed in it leaves no failure.
        ServiceCursor.objects.get_or_create(**_unread(run.source), defaults={"updated_at": now})
        for road in (Road.GOOGLE,) if archived else COUNTRY_ROADS:
            try:
                answer = _read(run, road, near=near)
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


def _read(run: Run, road: Road, *, near: bool) -> ReadRun:
    if near:
        answer = read_apart(run, road, (), seconds=MOST_SECONDS, day=run.day - DAY)
        if not answer.renewal or len(answer.renewal.values) != 4 * prod(BOX_SHAPE):
            raise unreadable()
        return answer
    if run.source != Source.WEATHERNEXT:
        return read_apart(run, road, (), seconds=READ_SECONDS)
    answer = read_apart(run, road, (), seconds=MOST_SECONDS)
    try:
        unpacked(answer.content, BOX_SHAPE, 1)
    except ValuesError as error:
        raise unreadable() from error
    return answer


@transaction.atomic
def _keep(run: Run, road: Road, answer: ReadRun) -> None:
    # A run that is held is never replaced.
    if answer.renewal:
        _, stored = WeatherNextRenewal.objects.get_or_create(
            starts_at=run.starts_at,
            day=run.day - DAY,
            defaults={
                "published_at": answer.published_at,
                "first_seen_at": answer.first_seen_at,
                "versions": answer.renewal.versions,
                "content": answer.renewal.values,
            },
        )
        _missing(run).delete()
    elif run.source == Source.WEATHERNEXT:
        _, stored = WeatherNextBox.objects.get_or_create(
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
        stored = bool(
            _missing(run).update(
                next_ask_at=None,
                road=road.value,
                published_at=answer.published_at,
                read_at=timezone.now(),
                downloaded_bytes=answer.downloaded_bytes,
                sha256=digest(answer.content),
                content=answer.content,
            )
        )
    if not stored:
        return
    missing = CountryRun.objects.filter(
        source=run.source, content__isnull=True, failures__gte=COUNTS_AS_MISSING_AFTER
    )
    if not missing.exists():
        ServiceCursor.objects.filter(**_unread(run.source)).delete()
    logger.info(
        "country_run_kept source=%s run=%s road=%s bytes=%s",
        run.source.name,
        run.starts_at.isoformat(),
        road.value,
        answer.downloaded_bytes,
    )


def _ask_later(run: Run) -> None:
    for row in _missing(run):
        now = timezone.now()
        _missing(run).update(
            failures=row.failures + 1, next_ask_at=now + _wait(row.failures), read_at=now
        )
        _say_if_missing(row)


def _wait(failures: int) -> timedelta:
    wait: timedelta = FIRST_RETRY * 4 ** min(failures, 6)
    return min(wait, LONGEST_RETRY)


def _say_if_missing(failed: CountryRun) -> None:
    """The alarm's mark stands as long as a run is missing. The log says it when one begins to be,
    also after it was held."""
    failures, was_held = failed.failures + 1, failed.next_ask_at is None
    if failures < COUNTS_AS_MISSING_AFTER:
        return
    source = Source(failed.source)
    ServiceCursor.objects.get_or_create(**_unread(source), defaults={"updated_at": timezone.now()})
    if was_held or failures == COUNTS_AS_MISSING_AFTER:
        logger.error(
            "country_run_counts_as_missing source=%s run=%s",
            source.name,
            failed.starts_at.isoformat(),
        )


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


def lost_items(point: Point, items: Collection[HistoryItem]) -> frozenset[HistoryItem]:
    """Those that the country's copy will not hold: runs that it could not read, and every run of
    a point outside the country."""
    if not in_country(point.latitude, point.longitude):
        return frozenset(items)
    if not (named := _named(point, items)):
        return frozenset()
    lost = CountryRun.objects.filter(
        content__isnull=True, failures__gte=COUNTS_AS_MISSING_AFTER
    ).values_list("source", "starts_at")
    return frozenset(named[run] for source, at in lost if (run := Run(Source(source), at)) in named)


def held_steps(
    point: Point, items: Collection[HistoryItem]
) -> dict[tuple[Model, datetime], HeldSteps]:
    """The steps around the point of each run that is held. A damaged copy counts as none and is
    read again."""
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
            if digest(content) != row.sha256:
                raise ValuesError("Stored values are not those that were read.")
            steps[named[run].model, run.starts_at] = steps_around(
                run.source, Road(row.road), content, point.latitude, point.longitude
            )
        except zlib.error, ValuesError:
            logger.error("country_run_damaged id=%s", row.pk)
            _give_up(row)
    return steps


def refuse_copied(item: HistoryItem) -> None:
    """No point can use what is held of the run, so it is read again like a damaged one."""
    for row in CountryRun.objects.filter(
        source=_SOURCES[item.model], starts_at=item.window.start, content__isnull=False
    ).defer("content"):
        logger.error("country_run_unusable id=%s", row.pk)
        _give_up(row)


def _give_up(damaged: CountryRun) -> None:
    """Reads it again at once. What is no better then waits as after a failed reading."""
    rest = _wait(damaged.failures - 1) if damaged.failures else timedelta()
    # Unless another reader did so and the run was read again meanwhile.
    given_up = CountryRun.objects.filter(
        pk=damaged.pk, read_at=damaged.read_at, content__isnull=False
    ).update(
        content=None,
        sha256="",
        road="",
        failures=damaged.failures + 1,
        next_ask_at=timezone.now() + rest,
    )
    if given_up:
        _say_if_missing(damaged)
