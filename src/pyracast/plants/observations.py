from bisect import bisect_left, bisect_right
from collections.abc import Sequence
from datetime import datetime
from functools import reduce
from operator import or_

from django.db.models import Exists, OuterRef, Q, QuerySet

from pyracast.plants.models import PlantConfiguration, ProductionObservation


def _configurations_manual_scope(
    configurations: Sequence[PlantConfiguration], run: int, measurement_basis: str
) -> Q:
    own = Q(configuration_id__in=[row.pk for row in configurations], code_run=run)
    if run == 0:
        return own
    return own | Q(
        plant_id=configurations[0].plant_id,
        code_run=0,
        configuration__measurement_basis=measurement_basis,
    )


def manual_observation_scope(configuration: PlantConfiguration, run: int) -> Q:
    return _configurations_manual_scope((configuration,), run, configuration.measurement_basis)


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
    ordered = sorted(live, key=lambda row: (row.starts_at, row.pk or 0))
    starts = [row.starts_at for row in ordered]
    max_ends: list[datetime] = []
    for row in ordered:
        max_ends.append(row.ends_at if not max_ends else max(max_ends[-1], row.ends_at))
    fallback = [
        row
        for row in heads
        if row.code_run == 0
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


def select_manual_observations(
    configurations: Sequence[PlantConfiguration],
    run: int,
    measurement_basis: str,
    cutoff: datetime,
    *,
    start: datetime,
    end: datetime,
    observation_id_cutoff: int | None = None,
) -> list[ProductionObservation]:
    heads_query = observation_heads(cutoff=cutoff, observation_id_cutoff=observation_id_cutoff)
    eligible = list(
        heads_query.filter(
            _configurations_manual_scope(configurations, run, measurement_basis),
            is_reverted=False,
            starts_at__lt=end,
            ends_at__gt=start,
            ends_at__lte=cutoff,
        ).order_by("starts_at", "id")
    )
    if run > 0:
        bounds = boundary_overlap_filter([row for row in eligible if row.code_run == 0], start, end)
        if bounds is not None:
            eligible.extend(
                heads_query.filter(
                    bounds,
                    configuration_id__in=[row.pk for row in configurations],
                    code_run=run,
                    is_reverted=False,
                    ends_at__lte=cutoff,
                )
            )
    return [row for row in run_values(eligible, run) if row.starts_at < end and row.ends_at > start]
