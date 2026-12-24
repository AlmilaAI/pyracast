"""What the forecast reads of the stored runs."""

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date
from typing import Any

from django.db.models import Count, Q

from .models import CentreRun
from .runs import Source
from .values import Values, unpacked


def runs_by_day(source: Source, first: date, last: date) -> dict[date, CentreRun]:
    """The newest run for each day, without the days that have none."""
    held = CentreRun.objects.filter(source=source, day__range=(first, last), gap="")
    return {run.day: run for run in held.order_by("starts_at")}


@dataclass(frozen=True)
class SourceState:
    source: Source
    last: CentreRun
    kept: int
    gaps: int


def source_states() -> list[SourceState]:
    """The last run of each source, how many were kept and how many never came in time."""
    counts = CentreRun.objects.values("source").annotate(
        kept=Count("pk", filter=Q(gap="")), gaps=Count("pk", filter=~Q(gap=""))
    )
    last = {
        run.source: run
        for run in CentreRun.objects.filter(gap="")
        .defer("content", "layout")
        .order_by("source", "-starts_at")
        .distinct("source")
    }
    return [
        SourceState(Source(row["source"]), last[row["source"]], row["kept"], row["gaps"])
        for row in counts.order_by("source")
        if row["source"] in last
    ]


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


def clouds_at(run: CentreRun, latitude: float, longitude: float) -> Values | None:
    """Percent by layer and instant; none for a point that came after the reading."""
    try:
        place = run.layout["points"].index([latitude, longitude])
    except ValueError:
        return None
    clouds: Values = _values(run)[place]
    return clouds
