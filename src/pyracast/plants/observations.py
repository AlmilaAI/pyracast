from collections.abc import Collection, Iterable, Sequence
from datetime import datetime
from functools import reduce
from itertools import groupby
from operator import or_

from django.db.models import Exists, OuterRef, Q, QuerySet

from pyracast.plants.intervals import Span, merge_spans, overlaps_any
from pyracast.plants.models import ProductionObservation


def manual_observation_scope(plant_id: int, measurement_basis: str | Collection[str]) -> Q:
    """A plant keeps its own entries when its code is corrected, so no code run is asked for."""
    basis_filter = (
        Q(measurement_basis=measurement_basis)
        if isinstance(measurement_basis, str)
        else Q(measurement_basis__in=measurement_basis)
    )
    return Q(plant_id=plant_id) & basis_filter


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


def effective_entries(heads: Iterable[ProductionObservation]) -> list[ProductionObservation]:
    """Non-reverted heads that no non-reverted head of a later code run overlaps."""
    live = sorted(
        (row for row in heads if not row.is_reverted), key=lambda row: row.code_run, reverse=True
    )
    effective: list[ProductionObservation] = []
    later: list[Span] = []
    for _, run in groupby(live, key=lambda row: row.code_run):
        rows = list(run)
        effective.extend(row for row in rows if not overlaps_any(later, row.starts_at, row.ends_at))
        later = merge_spans([*later, *((row.starts_at, row.ends_at) for row in rows)])
    return sorted(effective, key=lambda row: (row.starts_at, row.pk or 0))


def earlier_entries(
    heads: Iterable[ProductionObservation], code_run: int
) -> list[ProductionObservation]:
    """What counts where `code_run` holds no entry."""
    return effective_entries(row for row in heads if row.code_run < code_run)


def boundary_overlap_filter(
    rows: Sequence[ProductionObservation], start: datetime, end: datetime
) -> Q | None:
    """Overlap predicate for heads outside `[start, end)` that intersect one of `rows`
    straddling either boundary."""
    if not rows:
        return None
    parts: list[Q] = []
    min_start = min(row.starts_at for row in rows)
    max_end = max(row.ends_at for row in rows)
    if min_start < start:
        parts.append(Q(ends_at__lte=start, ends_at__gt=min_start))
    if max_end > end:
        parts.append(Q(starts_at__gte=end, starts_at__lt=max_end))
    return reduce(or_, parts) if parts else None


def with_later_neighbours(
    rows: list[ProductionObservation],
    heads: QuerySet[ProductionObservation],
    start: datetime,
    end: datetime,
) -> list[ProductionObservation]:
    """Add the `heads` of later runs that overlap `rows` from outside `[start, end)`."""
    bounds = boundary_overlap_filter(rows, start, end)
    if bounds is None:
        return rows
    return [*rows, *heads.filter(bounds, code_run__gt=min(row.code_run for row in rows))]


def resolve_window_manual_observations(
    candidates: Sequence[ProductionObservation],
    plant_id: int,
    measurement_basis: str,
    cutoff: datetime,
    *,
    start: datetime,
    end: datetime,
    observation_id_cutoff: int | None = None,
) -> tuple[list[ProductionObservation], list[ProductionObservation]]:
    """Expand pre-fetched live candidates with boundary-overlapping rows of later runs and return
    both the full candidate set (for revert preview) and the effective in-window rows."""
    eligible = with_later_neighbours(
        list(candidates),
        observation_heads(cutoff=cutoff, observation_id_cutoff=observation_id_cutoff).filter(
            manual_observation_scope(plant_id, measurement_basis),
            is_reverted=False,
            ends_at__lte=cutoff,
        ),
        start,
        end,
    )
    selected = [
        row for row in effective_entries(eligible) if row.starts_at < end and row.ends_at > start
    ]
    return eligible, selected


def select_manual_observations(
    plant_id: int,
    measurement_basis: str,
    cutoff: datetime,
    *,
    start: datetime | None = None,
    end: datetime | None = None,
    observation_id_cutoff: int | None = None,
) -> list[ProductionObservation]:
    query = observation_heads(cutoff=cutoff, observation_id_cutoff=observation_id_cutoff).filter(
        manual_observation_scope(plant_id, measurement_basis),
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
            cutoff,
            start=start,
            end=end,
            observation_id_cutoff=observation_id_cutoff,
        )
        return selected
    return effective_entries(eligible)
