from collections.abc import Collection, Sequence
from datetime import datetime
from math import isfinite
from typing import Any

from django.db.models import Q, QuerySet

from pyracast.connections.models import SiteBinding
from pyracast.forecasts.faults import decoding
from pyracast.forecasts.models import (
    CollectionEndpoint,
    CollectionJobStatus,
    ForecastSnapshot,
    SnapshotSourceKind,
)
from pyracast.forecasts.sources import covering_snapshots, with_normalization
from pyracast.solar import Daylight, daylight_energy_windows


def completed_actual_intervals(
    intervals: Sequence[dict[str, Any]], elapsed_cutoff: datetime
) -> tuple[dict[str, Any], ...]:
    """Composed rows, each naming its snapshot, whose native interval ended by the cutoff."""
    rows: list[dict[str, Any]] = []
    for row in sorted(intervals, key=lambda item: datetime.fromisoformat(item["start"])):
        with decoding("forecast_snapshot", row["source_snapshot_id"]):
            native_end = _native_end(row)
        power = row.get("power_kw")
        if (
            native_end <= elapsed_cutoff
            and not isinstance(power, bool)
            and isinstance(power, int | float)
            and isfinite(power)
            and power >= 0
        ):
            rows.append(row)
    return tuple(rows)


def _native_end(row: dict[str, Any]) -> datetime:
    start, end = (datetime.fromisoformat(row[key]) for key in ("start", "end"))
    native_start = datetime.fromisoformat(row.get("original_start", row["start"]))
    native_end = datetime.fromisoformat(row.get("original_end", row["end"]))
    if (
        native_start.utcoffset() is None
        or native_end.utcoffset() is None
        or not native_start <= start < end <= native_end
    ):
        raise ValueError("Native estimated-actual bounds must contain their saved interval")
    return native_end


def _covers(
    rows: tuple[dict[str, Any], ...], windows: tuple[tuple[datetime, datetime], ...]
) -> bool:
    for left, right in windows:
        cursor = left
        for row in rows:
            start, end = (datetime.fromisoformat(row[key]) for key in ("start", "end"))
            if start <= cursor < end:
                cursor = end
            if cursor >= right:
                break
        if cursor < right:
            return False
    return bool(windows)


def actual_coverage_complete(
    daylight: Daylight,
    start: datetime,
    end: datetime,
    rows: tuple[dict[str, Any], ...],
) -> bool:
    windows = daylight.windows or ((start, end),)
    native_windows = daylight_energy_windows(
        daylight,
        (
            (
                datetime.fromisoformat(row.get("original_start", row["start"])),
                datetime.fromisoformat(row.get("original_end", row["end"])),
            )
            for row in rows
        ),
    )
    required = (*windows, *((max(start, left), min(end, right)) for left, right in native_windows))
    return _covers(rows, required)


def native_actual_queryset(
    bindings: Collection[SiteBinding],
    start: datetime,
    end: datetime,
    knowledge_cutoff: datetime,
) -> QuerySet[ForecastSnapshot]:
    return (
        with_normalization(ForecastSnapshot.objects.select_related("job", "binding"))
        .filter(
            binding__in=bindings,
            source_kind=SnapshotSourceKind.ESTIMATED_ACTUALS,
            job__endpoint=CollectionEndpoint.ESTIMATED_ACTUALS,
            job__reference_import__isnull=True,
            job__status=CollectionJobStatus.SUCCEEDED,
            coverage_start__lt=end,
            coverage_end__gt=start,
        )
        .filter(_actuals_available_by(knowledge_cutoff))
        .defer("raw_payload")
        .order_by("-collected_at", "-available_at", "-pk")
    )


def native_actual_snapshots(
    binding: SiteBinding,
    start: datetime,
    end: datetime,
    knowledge_cutoff: datetime,
) -> list[ForecastSnapshot]:
    return covering_snapshots(
        native_actual_queryset((binding,), start, end, knowledge_cutoff),
        start,
        end,
    )


def _actuals_available_by(cutoff: datetime) -> Q:
    return Q(collected_at__lte=cutoff, available_at__lte=cutoff) & (
        Q(issued_at__isnull=True) | Q(issued_at__lte=cutoff)
    )
