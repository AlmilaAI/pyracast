from collections.abc import Iterable, Mapping
from contextlib import AbstractContextManager
from datetime import datetime
from math import isfinite
from typing import Any, cast

from django.db.models import QuerySet

from pyracast.connections.contracts import ProviderData
from pyracast.errors import BusyError, ErrorCode
from pyracast.forecasts.models import ForecastSnapshot
from pyracast.intervals import NormalizedInterval
from pyracast.irradiance import SourceKind
from pyracast.stored_data import decoding


def covering_ids(
    coverages: Iterable[tuple[int, datetime | None, datetime | None]],
    start: datetime,
    end: datetime,
) -> list[int]:
    """Identifiers, in the given order, of the coverages that each still cover part of the day."""
    remaining = [(start, end)]
    identifiers = []
    for identifier, coverage_start, coverage_end in coverages:
        left, right = cast(datetime, coverage_start), cast(datetime, coverage_end)
        if not any(left < stop and right > begin for begin, stop in remaining):
            continue
        identifiers.append(identifier)
        remaining = [
            piece
            for begin, stop in remaining
            for piece in ((begin, min(stop, left)), (max(begin, right), stop))
            if piece[0] < piece[1]
        ]
        if not remaining:
            break
    return identifiers


def with_normalization(snapshots: QuerySet[ForecastSnapshot]) -> QuerySet[ForecastSnapshot]:
    """The snapshots with the capacity normalization and lineage their provenance names."""
    lineage = "capacity_normalization__source_snapshot"
    return snapshots.select_related(f"{lineage}__job").defer(
        f"{lineage}__raw_payload", f"{lineage}__normalized_intervals"
    )


def covering_snapshots(
    snapshots: QuerySet[ForecastSnapshot], start: datetime, end: datetime
) -> list[ForecastSnapshot]:
    identifiers = covering_ids(
        snapshots.values_list("pk", "coverage_start", "coverage_end"), start, end
    )
    selected = list(snapshots.filter(pk__in=identifiers))
    if {snapshot.pk for snapshot in selected} != set(identifiers):
        raise BusyError(ErrorCode.FORECAST_SOURCES_CHANGED)
    return selected


def snapshot_row(row: object, snapshot_id: int) -> AbstractContextManager[None]:
    """The decoding of one interval row; a composed row names the snapshot it came from."""
    source = row.get("source_snapshot_id") if isinstance(row, dict) else None
    return decoding("forecast_snapshot", source if isinstance(source, int) else snapshot_id)


def snapshot_rows(snapshot: ForecastSnapshot) -> tuple[dict[str, Any], ...]:
    """The stored interval rows of a snapshot, every one an interval of positive duration with
    aware bounds and a power a float represents or none."""
    with decoding("forecast_snapshot", snapshot.pk):
        rows = snapshot.normalized_intervals
        if not isinstance(rows, list):
            raise TypeError("Stored intervals are not an array.")
        for row in rows:
            _decoded_row(NormalizedInterval.from_row(row))
        return tuple(rows)


def _decoded_row(interval: NormalizedInterval) -> None:
    if interval.end <= interval.start:
        raise ValueError("A stored interval has no duration.")
    if interval.power_kw is not None and not isfinite(float(interval.power_kw)):
        raise ValueError("A stored power is not finite.")


def stored_intervals(
    snapshot: ForecastSnapshot, rows: Iterable[object] | None = None
) -> tuple[NormalizedInterval, ...]:
    with decoding("forecast_snapshot", snapshot.pk):
        source = snapshot_rows(snapshot) if rows is None else rows
        return tuple(_stored_interval(row, snapshot.pk) for row in source)


def _stored_interval(row: object, snapshot_id: int) -> NormalizedInterval:
    with snapshot_row(row, snapshot_id):
        return NormalizedInterval.from_row(row)


def snapshot_data(
    snapshot: ForecastSnapshot, *, intervals: Iterable[Mapping[str, object]] | None = None
) -> ProviderData:
    return ProviderData(
        raw_payload=snapshot.raw_payload,
        intervals=stored_intervals(snapshot, intervals),
        issued_at=snapshot.issued_at,
        collected_at=snapshot.collected_at,
        source_kind=cast(SourceKind, snapshot.source_kind),
    )
