from collections.abc import Sequence
from datetime import datetime

from django.db.models import Exists, OuterRef, QuerySet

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
    """Heads of `run`, plus (when `run > 0`) run-0 heads at intervals not overlapped by any
    non-reverted head of `run`."""
    active = [row for row in heads if row.code_run == run]
    if run == 0:
        return active
    live = [row for row in active if not row.is_reverted]
    fallback = [
        row
        for row in heads
        if row.code_run == 0
        and not any(
            other.starts_at < row.ends_at and other.ends_at > row.starts_at for other in live
        )
    ]
    return sorted([*active, *fallback], key=lambda row: (row.starts_at, row.pk))
