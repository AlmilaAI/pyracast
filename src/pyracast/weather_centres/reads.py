"""What the forecast reads of the stored runs."""

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Any

import numpy as np
from django.db.models import Count, Exists, OuterRef, Q, QuerySet

from .models import CentreRun
from .runs import Source, last_day_looked_for
from .values import Values, unpacked

# The forecast can do without any one of them, so nothing else says that one fell silent. A source
# that is no longer asked for has to leave the list.
_LIGHT = (Source.ENSEMBLE, Source.MET_OFFICE, Source.WEATHERNEXT)
_SILENT_AFTER = timedelta(days=3)


def runs_by_day(
    source: Source, first: date, last: date, known_at: datetime
) -> dict[date, CentreRun]:
    """The newest run for each day that had come by then, without the days that have none and
    without the values."""
    held = CentreRun.objects.filter(
        source=source, day__range=(first, last), gap="", published_at__lte=known_at
    )
    return {run.day: run for run in held.defer("content").order_by("starts_at")}


def newest_light_runs() -> QuerySet[CentreRun]:
    """The last run kept of each source of light; none of a source that never brought one."""
    kept = CentreRun.objects.filter(gap="")
    later = kept.filter(source=OuterRef("source"), starts_at__gt=OuterRef("starts_at"))
    return kept.filter(~Exists(later), source__in=_LIGHT)


def silent_condition(now: datetime) -> Q:
    """Of a source's last run: none is kept for the last three days."""
    return Q(day__lte=last_day_looked_for(now) - _SILENT_AFTER)


@dataclass(frozen=True)
class SourceState:
    source: Source
    last: CentreRun | None
    days: int
    days_missing: int


def source_states() -> list[SourceState]:
    """The last run of each source, the days it is held for and those without any run in time."""
    days = {
        source: (held, asked - held)
        for source, held, asked in CentreRun.objects.values("source")
        .annotate(
            held=Count("day", distinct=True, filter=Q(gap="")), asked=Count("day", distinct=True)
        )
        .values_list("source", "held", "asked")
    }
    last = {
        run.source: run
        for run in CentreRun.objects.filter(gap="")
        .defer("content", "layout")
        .order_by("source", "-starts_at")
        .distinct("source")
    }
    return [SourceState(source, last.get(source), *days.get(source, (0, 0))) for source in Source]


def _values(run: CentreRun) -> Values:
    return unpacked(bytes(run.content or b""), run.layout["shape"], run.layout["per_unit"])


def _nearest(along: Mapping[str, Any], degrees: float, *, ring: int = 0) -> slice:
    index = round((degrees - along["first"]) / along["step"])
    if not ring <= index < along["count"] - ring:
        raise ValueError("The place lies outside the stored box.")
    return slice(index - ring, index + ring + 1)


def light_at(run: CentreRun, latitude: float, longitude: float, *, ring: int = 0) -> Values:
    """W/m² at a place, the mean of its cell and the rings of cells around it.

    The other axes stay as the run's layout names them: time and member, or field and time.
    """
    rows = _nearest(run.layout["latitudes"], latitude, ring=ring)
    columns = _nearest(run.layout["longitudes"], longitude, ring=ring)
    light: Values = _values(run)[..., rows, columns].mean(axis=(-2, -1))
    return light


def same_at_every_shared_point(one: CentreRun, other: CentreRun) -> bool:
    """Of two runs that are kept by weather point; no if they share none."""
    said, held = (
        dict(zip(map(tuple, run.layout["points"]), _values(run), strict=True))
        for run in (one, other)
    )
    shared = said.keys() & held.keys()
    return bool(shared) and all(np.array_equal(said[point], held[point]) for point in shared)


def values_at_point(run: CentreRun, latitude: float, longitude: float) -> Values | None:
    """Of a run that is kept by weather point; none for one that came after the reading."""
    try:
        place = run.layout["points"].index([latitude, longitude])
    except ValueError:
        return None
    values: Values = _values(run)[place]
    return values
