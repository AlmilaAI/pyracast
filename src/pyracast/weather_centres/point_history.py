import json
import logging
from collections.abc import Collection, Iterator, Mapping
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from itertools import chain
from math import fsum, isfinite

from django.db.models import Q
from django.db.models.fields.json import KeyTextTransform

from pyracast.plants.past_start import oldest_first_day
from pyracast.update_clock import morning_of

from .archive import PastRuns, days_beyond_a_year, past_runs
from .damaged_runs import EMPTIED
from .models import CentreRun
from .reading.weathernext_files import box_cell
from .reads import CAME_IN_TIME, FOR_TODAY
from .runs import (
    DAY,
    FIRST_BID_DAY,
    FIRST_WEATHERNEXT_DAY,
    Road,
    Run,
    Source,
    bid_run,
    cloud_run,
    last_look,
    weathernext_runs,
)
from .runs import HISTORY_DAYS as HISTORY_DAYS

logger = logging.getLogger(__name__)
type WeatherPoint = tuple[float, float]
POINT_SOURCES = (Source.CLOUD_LAYERS, Source.WEATHERNEXT)


def point_pairs(points: list[list[float]]) -> Iterator[WeatherPoint]:
    return ((latitude, longitude) for latitude, longitude in points)


def stored_points(run: Run, part: int, points: str | None) -> tuple[WeatherPoint, ...]:
    """None where they cannot be read, so that they are asked for again."""
    with suppress(TypeError, ValueError, OverflowError):
        pairs = tuple(point_pairs(json.loads(points or "[]")))
        # The sum refuses whatever is no number.
        if isfinite(fsum(chain.from_iterable(pairs))):
            return pairs
    logger.warning(
        "centre_run_points_unreadable source=%s run=%s part=%s",
        run.source.name,
        run.starts_at.isoformat(),
        part,
    )
    return ()


def points_in_box(points: Collection[WeatherPoint]) -> set[WeatherPoint]:
    return {point for point in points if box_cell(*point) is not None}


@dataclass
class Coverage:
    points: set[WeatherPoint] = field(default_factory=set)
    public_bid: set[WeatherPoint] = field(default_factory=set)
    in_time: set[WeatherPoint] = field(default_factory=set)
    gaps: set[WeatherPoint] = field(default_factory=set)
    archive_gap: bool = False
    last_part: int = -1


def point_coverage(
    now: datetime, *, day: date | None = None, known_by: datetime | None = None
) -> dict[Run, Coverage]:
    primary, _ = collected_points(now, day=day, known_by=known_by)
    return primary


def collected_points(
    now: datetime, *, day: date | None = None, known_by: datetime | None = None
) -> tuple[dict[Run, Coverage], dict[Run, Coverage]]:
    """The usual forecast day and the earlier one must not fill each other's gaps."""
    base = CentreRun.objects.filter(~EMPTIED, source__in=POINT_SOURCES)
    if known_by is not None:
        base = base.filter(read_at__lte=known_by)
    if day is not None:
        base = base.filter(day=day)
    else:
        days = HISTORY_DAYS + days_beyond_a_year(now)
        first = now.astimezone(UTC).date() - (days - 1) * DAY
        base = base.filter(~FOR_TODAY | Q(day__gte=morning_of(now).date()), day__gte=first)
    rows = base.annotate(
        in_time=CAME_IN_TIME, raw_points=KeyTextTransform("points", "layout")
    ).values_list(
        "source",
        "starts_at",
        "gap",
        "raw_points",
        "layout__archive_gap",
        "in_time",
        "part",
        "day",
        "road",
    )
    primary: dict[Run, Coverage] = {}
    earlier: dict[Run, Coverage] = {}
    for source, starts_at, gap, raw, archive_gap, in_time, part, target, road in rows.iterator():
        run = Run(Source(source), starts_at)
        points = stored_points(run, part, raw)
        held = primary if target == run.day else earlier
        cover = held.setdefault(run, Coverage())
        cover.last_part = max(cover.last_part, part)
        if gap:
            cover.gaps.update(points)
            cover.archive_gap |= bool(archive_gap) or raw is None
        else:
            cover.points.update(points)
            if road == Road.GOOGLE and run == bid_run(target):
                cover.public_bid.update(points)
            if in_time:
                cover.in_time.update(points)
    return primary, earlier


def past_work(
    now: datetime,
    points: set[WeatherPoint],
    held: Mapping[Run, Coverage],
    *,
    boxes: Collection[datetime] | None = None,
    live: Collection[WeatherPoint] = (),
    refused: Mapping[datetime, frozenset[WeatherPoint]] | None = None,
    runs: PastRuns | None = None,
) -> Iterator[tuple[Run, set[WeatherPoint]]]:
    today = now.astimezone(UTC).date()
    tomorrow = today + DAY
    inside = points_in_box(points)
    runs = runs or past_runs(now, boxes=boxes)
    if boxes is not None and now >= last_look(tomorrow):
        yield from work_on_day(
            tomorrow,
            points,
            inside,
            held,
            runs,
            boxes=boxes,
            clouds=False,
            live=live,
            refused=refused,
        )
    if not points:
        return
    # What is learnt reads no clouds: only a day that is forecast does.
    first_clouds = oldest_first_day()
    for back in range(HISTORY_DAYS + days_beyond_a_year(now)):
        day = today - back * DAY
        yield from work_on_day(
            day, points, inside, held, runs, boxes=boxes, clouds=day >= first_clouds
        )


def work_on_day(
    day: date,
    points: set[WeatherPoint],
    inside: set[WeatherPoint],
    held: Mapping[Run, Coverage],
    runs: PastRuns,
    *,
    boxes: Collection[datetime] | None,
    clouds: bool = True,
    live: Collection[WeatherPoint] = (),
    refused: Mapping[datetime, frozenset[WeatherPoint]] | None = None,
) -> Iterator[tuple[Run, set[WeatherPoint]]]:
    empty = Coverage()
    if clouds:
        run = cloud_run(day)
        cover = held.get(run, empty)
        if not cover.archive_gap and (missing := points - cover.points - cover.gaps):
            yield run, missing

    # These are only cut from their boxes, also where the run was missing on its day. A cell that
    # one lacks stays missing.
    for run in (bid_run(day), weathernext_runs(day)[0]):
        cover = held.get(run, empty)
        uncovered = inside - cover.points - cover.gaps
        if run in runs.others and uncovered:
            yield run, uncovered

    archive = boxes if inside else None
    if day < runs.first_dawn or not (inside or live):
        return
    dawn, evening = weathernext_runs(day)
    early, reserve = held.get(dawn, empty), held.get(evening, empty)
    if day < FIRST_WEATHERNEXT_DAY:
        if not early.archive_gap and (uncovered := inside - early.points - early.gaps):
            yield dawn, uncovered
        return
    missing = inside - early.in_time - reserve.in_time
    # An in-time evening run suffices for history. Live forecasts still want dawn.
    if live:
        missing |= points_in_box(live) - early.points
    if not early.archive_gap:
        settled = early.points | early.gaps
        if refused:
            settled |= refused.get(dawn.starts_at, frozenset()) - inside
        uncovered = missing - settled
        download = archive is not None and dawn.starts_at not in archive
        if uncovered or download:
            yield dawn, uncovered
        missing &= settled
    if not reserve.archive_gap:
        uncovered = missing - reserve.points - reserve.gaps
        if refused:
            uncovered -= refused.get(evening.starts_at, frozenset()) - inside
        download = archive is not None and evening.starts_at not in archive and early.archive_gap
        if uncovered or download:
            yield evening, uncovered


def missing_history_points(now: datetime, points: set[WeatherPoint]) -> set[WeatherPoint]:
    missing: set[WeatherPoint] = set()
    if points:
        for _run, uncovered in past_work(now, points, point_coverage(now)):
            missing.update(uncovered)
            if missing == points:
                break
    return missing


def points_with_the_archive(as_of: datetime, points: set[WeatherPoint]) -> set[WeatherPoint]:
    """Those for which the whole archive was cut by then, so that none of it can change a past day
    any more."""
    # Asked once: a box that is lost meanwhile would take its run out of the work as well.
    if not points or not (runs := past_runs(as_of)).whole:
        return set()
    missing: set[WeatherPoint] = set()
    held = point_coverage(as_of, known_by=as_of)
    for run, uncovered in past_work(as_of, points, held, runs=runs):
        if run.source == Source.WEATHERNEXT and run.day < FIRST_BID_DAY:
            missing |= uncovered
    return points - missing
