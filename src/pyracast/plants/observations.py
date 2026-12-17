from bisect import bisect_left, bisect_right
from collections.abc import Collection, Sequence
from datetime import datetime
from functools import reduce
from operator import or_

from django.db.models import Exists, OuterRef, Q, QuerySet

from pyracast.plants.models import ProductionObservation


def manual_observation_scope(
    plant_id: int,
    measurement_basis: str | Collection[str],
    code_run: int,
    *,
    unbound_floor: datetime | None = None,
) -> Q:
    basis_filter = (
        Q(measurement_basis=measurement_basis)
        if isinstance(measurement_basis, str)
        else Q(measurement_basis__in=measurement_basis)
    )
    run_filter = Q(code_run=0) if code_run == 0 else Q(code_run__in=(code_run, 0))
    if code_run and unbound_floor is not None:
        run_filter = Q(code_run=code_run) | Q(code_run=0, starts_at__gte=unbound_floor)
    return Q(plant_id=plant_id) & basis_filter & run_filter


def observation_heads(
    *, cutoff: datetime, observation_id_cutoff: int | None = None
) -> QuerySet[ProductionObservation]:
    eligible = ProductionObservation.objects.filter(created_at__lte=cutoff)
    if observation_id_cutoff is not None:
        eligible = eligible.filter(pk__lte=observation_id_cutoff)
    # Current-head metadata enforces live uniqueness; historical replay uses only
    # revisions available at the pinned timestamp and ID watermark.
    # An initial bulk load has no successors. Keep the anti-join small even before
    # PostgreSQL has statistics for the new history.
    successors = eligible.filter(supersedes_id__isnull=False, supersedes_id=OuterRef("pk"))
    return eligible.filter(~Exists(successors))


def run_values(
    heads: Sequence[ProductionObservation], run: int, *, unbound_floor: datetime | None = None
) -> list[ProductionObservation]:
    """Non-reverted heads of `run`, plus (when `run > 0`) non-reverted run-0 heads at intervals
    not overlapped by any non-reverted head of `run`."""
    live = [row for row in heads if row.code_run == run and not row.is_reverted]
    if run == 0:
        return live
    ordered = sorted(live, key=lambda row: (row.starts_at, row.pk or 0))
    starts = [row.starts_at for row in ordered]
    max_ends: list[datetime] = []
    for row in ordered:
        max_ends.append(row.ends_at if not max_ends else max(max_ends[-1], row.ends_at))
    fallback = [
        row
        for row in heads
        if row.code_run == 0
        and (unbound_floor is None or row.starts_at >= unbound_floor)
        and not row.is_reverted
        and not any(
            ordered[index].ends_at > row.starts_at
            for index in range(
                bisect_right(max_ends, row.starts_at), bisect_left(starts, row.ends_at)
            )
        )
    ]
    return sorted([*ordered, *fallback], key=lambda row: (row.starts_at, row.pk or 0))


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


def resolve_window_manual_observations(
    candidates: Sequence[ProductionObservation],
    plant_id: int,
    measurement_basis: str,
    code_run: int,
    cutoff: datetime,
    *,
    start: datetime,
    end: datetime,
    observation_id_cutoff: int | None = None,
    unbound_floor: datetime | None = None,
) -> tuple[list[ProductionObservation], list[ProductionObservation]]:
    """Expand pre-fetched live candidates with boundary-overlapping active-run rows and return
    both the full candidate set (for revert preview) and the effective in-window rows."""
    eligible = [
        row
        for row in candidates
        if not code_run or row.code_run or unbound_floor is None or row.starts_at >= unbound_floor
    ]
    if code_run > 0:
        bounds = boundary_overlap_filter([row for row in eligible if row.code_run == 0], start, end)
        if bounds is not None:
            eligible.extend(
                observation_heads(
                    cutoff=cutoff, observation_id_cutoff=observation_id_cutoff
                ).filter(
                    bounds,
                    plant_id=plant_id,
                    measurement_basis=measurement_basis,
                    code_run=code_run,
                    is_reverted=False,
                    ends_at__lte=cutoff,
                )
            )
    selected = [
        row for row in run_values(eligible, code_run) if row.starts_at < end and row.ends_at > start
    ]
    return eligible, selected


def select_manual_observations(
    plant_id: int,
    measurement_basis: str,
    code_run: int,
    cutoff: datetime,
    *,
    start: datetime | None = None,
    end: datetime | None = None,
    observation_id_cutoff: int | None = None,
    unbound_floor: datetime | None = None,
) -> list[ProductionObservation]:
    heads_query = observation_heads(cutoff=cutoff, observation_id_cutoff=observation_id_cutoff)
    query = heads_query.filter(
        manual_observation_scope(
            plant_id, measurement_basis, code_run, unbound_floor=unbound_floor
        ),
        is_reverted=False,
        ends_at__lte=cutoff,
    )
    if end is not None:
        query = query.filter(starts_at__lt=end)
    if start is not None:
        query = query.filter(ends_at__gt=start)
    eligible = list(query.order_by("starts_at", "id"))
    if start is not None and end is not None:
        _, selected = resolve_window_manual_observations(
            eligible,
            plant_id,
            measurement_basis,
            code_run,
            cutoff,
            start=start,
            end=end,
            unbound_floor=unbound_floor,
            observation_id_cutoff=observation_id_cutoff,
        )
        return selected
    return run_values(eligible, code_run, unbound_floor=unbound_floor)
