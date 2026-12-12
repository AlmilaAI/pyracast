from collections.abc import Sequence
from datetime import datetime
from functools import reduce
from operator import or_

from django.db.models import Exists, OuterRef, Q, QuerySet

from pyracast.plants.models import ProductionObservation


def observation_heads(
    *, cutoff: datetime, observation_id_cutoff: int | None = None
) -> QuerySet[ProductionObservation]:
    eligible = ProductionObservation.objects.filter(created_at__lte=cutoff)
    if observation_id_cutoff is not None:
        eligible = eligible.filter(pk__lte=observation_id_cutoff)
    # Current-head metadata enforces live uniqueness; historical replay uses only
    # revisions available at the pinned timestamp and ID watermark.
    return eligible.filter(~Exists(eligible.filter(supersedes_id=OuterRef("pk"))))


def run_values(heads: Sequence[ProductionObservation], run: int) -> list[ProductionObservation]:
    """Non-reverted heads of `run`, plus (when `run > 0`) non-reverted run-0 heads at intervals
    not overlapped by any non-reverted head of `run`."""
    live = [row for row in heads if row.code_run == run and not row.is_reverted]
    if run == 0:
        return live
    fallback = [
        row
        for row in heads
        if row.code_run == 0
        and not row.is_reverted
        and not any(
            other.starts_at < row.ends_at and other.ends_at > row.starts_at for other in live
        )
    ]
    return sorted([*live, *fallback], key=lambda row: (row.starts_at, row.pk or 0))


def boundary_overlap_filter(
    run0_rows: Sequence[ProductionObservation], start: datetime, end: datetime
) -> Q | None:
    """Overlap predicate for active-run heads outside `[start, end)` that intersect a candidate
    run-0 fallback interval straddling either boundary."""
    if not run0_rows:
        return None
    parts: list[Q] = []
    min_start = min(row.starts_at for row in run0_rows)
    max_end = max(row.ends_at for row in run0_rows)
    if min_start < start:
        parts.append(Q(ends_at__lte=start, ends_at__gt=min_start))
    if max_end > end:
        parts.append(Q(starts_at__gte=end, starts_at__lt=max_end))
    return reduce(or_, parts) if parts else None
