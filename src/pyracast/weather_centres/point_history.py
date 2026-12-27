from collections.abc import Collection, Iterator, Mapping
from dataclasses import dataclass, field
from datetime import UTC, date, datetime

from django.db.models import QuerySet

from .models import CentreRun
from .reading.weathernext_files import box_cell
from .reads import CAME_IN_TIME, FOR_TODAY
from .runs import (
    DAY,
    FIRST_WEATHERNEXT_DAY,
    HISTORY_DAYS,
    Run,
    Source,
    cloud_run,
    last_look,
    weathernext_runs,
)

type WeatherPoint = tuple[float, float]
POINT_SOURCES = (Source.CLOUD_LAYERS, Source.WEATHERNEXT)


def point_pairs(points: list[list[float]]) -> Iterator[WeatherPoint]:
    return ((latitude, longitude) for latitude, longitude in points)


def points_in_box(points: Collection[WeatherPoint]) -> set[WeatherPoint]:
    return {point for point in points if box_cell(*point) is not None}


@dataclass
class Coverage:
    points: set[WeatherPoint] = field(default_factory=set)
    in_time: set[WeatherPoint] = field(default_factory=set)
    gaps: set[WeatherPoint] = field(default_factory=set)
    archive_gap: bool = False
    last_part: int = -1


def point_coverage(now: datetime, *, day: date | None = None) -> dict[Run, Coverage]:
    first = now.astimezone(UTC).date() - (HISTORY_DAYS - 1) * DAY
    base = CentreRun.objects.filter(source__in=POINT_SOURCES).exclude(FOR_TODAY)
    return _coverage(base.filter(day=day) if day is not None else base.filter(day__gte=first))


def coverage_for_today(run: Run) -> Coverage:
    """Of the hours that a run for tomorrow also has of the day before it."""
    rows = CentreRun.objects.filter(
        FOR_TODAY, source=run.source, starts_at=run.starts_at, day=run.day - DAY
    )
    return _coverage(rows).get(run, Coverage())


def _coverage(kept: QuerySet[CentreRun]) -> dict[Run, Coverage]:
    rows = kept.annotate(in_time=CAME_IN_TIME).values_list(
        "source", "starts_at", "gap", "layout__points", "layout__archive_gap", "in_time", "part"
    )
    held: dict[Run, Coverage] = {}
    for source, starts_at, gap, points, archive_gap, in_time, part in rows.iterator():
        cover = held.setdefault(Run(Source(source), starts_at), Coverage())
        cover.last_part = max(cover.last_part, part)
        if gap:
            cover.gaps.update(point_pairs(points or []))
            cover.archive_gap |= bool(archive_gap) or points is None
        else:
            cover.points.update(point_pairs(points or []))
            if in_time:
                cover.in_time.update(point_pairs(points or []))
    return held


def past_work(
    now: datetime,
    points: set[WeatherPoint],
    held: Mapping[Run, Coverage],
    *,
    boxes: Collection[datetime] | None = None,
) -> Iterator[tuple[Run, set[WeatherPoint]]]:
    today = now.astimezone(UTC).date()
    tomorrow = today + DAY
    inside = points_in_box(points)
    if boxes is not None and now >= last_look(tomorrow):
        yield from work_on_day(tomorrow, points, inside, held, boxes=boxes, clouds=False)
    for back in range(HISTORY_DAYS):
        yield from work_on_day(today - back * DAY, points, inside, held, boxes=boxes)


def work_on_day(
    day: date,
    points: set[WeatherPoint],
    inside: set[WeatherPoint],
    held: Mapping[Run, Coverage],
    *,
    boxes: Collection[datetime] | None,
    clouds: bool = True,
) -> Iterator[tuple[Run, set[WeatherPoint]]]:
    empty = Coverage()
    if clouds:
        run = cloud_run(day)
        cover = held.get(run, empty)
        if not cover.archive_gap and (missing := points - cover.points - cover.gaps):
            yield run, missing

    if day < FIRST_WEATHERNEXT_DAY or not inside:
        return
    dawn, evening = weathernext_runs(day)
    early, reserve = held.get(dawn, empty), held.get(evening, empty)
    missing = inside - early.in_time - reserve.in_time
    if not early.archive_gap:
        uncovered = missing - early.points - early.gaps
        download = boxes is not None and dawn.starts_at not in boxes
        if uncovered or download:
            yield dawn, uncovered
        missing &= early.points | early.gaps
    if not reserve.archive_gap:
        uncovered = missing - reserve.points - reserve.gaps
        download = boxes is not None and evening.starts_at not in boxes and early.archive_gap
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
