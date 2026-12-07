import json
from collections.abc import Collection, Iterable
from dataclasses import dataclass
from datetime import date, datetime
from typing import Any, cast

from django.db.models import Case, IntegerField, Q, QuerySet, Value, When

from pyracast.connections.models import SiteBinding
from pyracast.forecasts.composition import (
    ForecastComposition,
    ForecastVintage,
    compose_forecasts,
)
from pyracast.forecasts.coverage import history_day_complete
from pyracast.forecasts.intraday import (
    actual_coverage_complete,
    completed_actual_intervals,
    native_actual_snapshots,
)
from pyracast.forecasts.models import (
    CollectionEndpoint,
    CollectionJobStatus,
    ForecastSnapshot,
    SnapshotSourceKind,
)
from pyracast.forecasts.sources import (
    snapshot_rows,
    with_normalization,
)
from pyracast.irradiance import local_day_bounds
from pyracast.solar import daylight_window

ACTUAL_COMPOSITION_POLICY = "native-estimated-actuals-coverage-v1"
ACTUAL_PIN_FORMAT = "actual-composition-v1"


@dataclass(frozen=True)
class ArchivedActualSource:
    snapshot: ForecastSnapshot
    snapshots: list[ForecastSnapshot]
    composition: ForecastComposition | None
    cutoff: datetime

    @property
    def intervals(self) -> tuple[dict[str, Any], ...]:
        return (
            self.composition.intervals
            if self.composition is not None
            else snapshot_rows(self.snapshot)
        )

    @property
    def pin(self) -> int | dict[str, Any]:
        if self.composition is None:
            return self.snapshot.pk
        return {
            "format": ACTUAL_PIN_FORMAT,
            "snapshot_ids": list(self.composition.snapshot_ids),
            "segments": self.composition.segments,
            "intervals": list(self.composition.intervals),
            "prorated": self.composition.prorated,
        }


def single_snapshot_actual_queryset(
    bindings: Collection[SiteBinding],
    start: datetime,
    end: datetime,
    *,
    collected_from: datetime,
    as_of: datetime,
) -> QuerySet[ForecastSnapshot]:
    return (
        with_normalization(
            ForecastSnapshot.objects.select_related("job__binding__provider_account")
        )
        .defer("raw_payload")
        .filter(
            binding__in=bindings,
            job__status=CollectionJobStatus.SUCCEEDED,
            source_kind=SnapshotSourceKind.ESTIMATED_ACTUALS,
            coverage_start__lt=end,
            coverage_end__gt=start,
            collected_at__gte=collected_from,
            collected_at__lte=as_of,
            available_at__lte=as_of,
        )
        .filter(Q(issued_at__isnull=True) | Q(issued_at__lte=as_of))
        .alias(
            source_priority=Case(
                When(
                    job__endpoint=CollectionEndpoint.ESTIMATED_ACTUALS,
                    job__reference_import__isnull=True,
                    then=Value(0),
                ),
                When(
                    job__endpoint=CollectionEndpoint.SCALED_ESTIMATED_ACTUALS,
                    capacity_normalization__source_snapshot__job__endpoint=CollectionEndpoint.ESTIMATED_ACTUALS,
                    then=Value(1),
                ),
                default=Value(2),
                output_field=IntegerField(),
            )
        )
        .order_by("source_priority", "-collected_at", "-available_at", "-pk")
    )


def first_complete_actuals(
    candidates: Iterable[ForecastSnapshot], target_date: date, zone: str
) -> ForecastSnapshot | None:
    """The first candidate covering the whole day, else the first candidate."""
    latest = None
    for snapshot in candidates:
        if latest is None:
            latest = snapshot
        if history_day_complete(snapshot, target_date, zone):
            return snapshot
    return latest


def select_archived_actual_source(
    binding: SiteBinding | None, target_date: date, cutoff: datetime
) -> ArchivedActualSource | None:
    from pyracast.forecasts.history import select_actual_snapshot

    if binding is None:
        return None
    start, end = local_day_bounds(target_date, binding.timezone)
    return _archived_actual_source(
        binding,
        target_date,
        cutoff,
        select_actual_snapshot(binding, target_date, cutoff),
        native_actual_snapshots(binding, start, end, cutoff),
    )


def _archived_actual_source(
    binding: SiteBinding,
    target_date: date,
    cutoff: datetime,
    single_snapshot: ForecastSnapshot | None,
    snapshots: list[ForecastSnapshot],
) -> ArchivedActualSource | None:
    start, end = local_day_bounds(target_date, binding.timezone)
    if not snapshots:
        return (
            ArchivedActualSource(single_snapshot, [single_snapshot], None, cutoff)
            if single_snapshot is not None
            else None
        )
    source = _compose_native_source(binding, target_date, cutoff, snapshots)
    covered = (
        sum(
            (
                datetime.fromisoformat(row["end"]) - datetime.fromisoformat(row["start"])
            ).total_seconds()
            for row in source.intervals
        )
        == (end - start).total_seconds()
    )
    if (
        single_snapshot is not None
        and single_snapshot.job.endpoint != CollectionEndpoint.ESTIMATED_ACTUALS
        and history_day_complete(single_snapshot, target_date, binding.timezone)
        and not actual_coverage_complete(
            daylight_window(target_date, binding.timezone, binding.latitude, binding.longitude),
            start,
            end,
            source.intervals,
        )
    ):
        return ArchivedActualSource(single_snapshot, [single_snapshot], None, cutoff)
    if (
        len(source.snapshots) == 1
        and single_snapshot is not None
        and source.snapshot.pk == single_snapshot.pk
        and history_day_complete(single_snapshot, target_date, binding.timezone)
        and covered
    ):
        return ArchivedActualSource(single_snapshot, [single_snapshot], None, cutoff)
    return source


def _compose_native_source(
    binding: SiteBinding,
    target_date: date,
    cutoff: datetime,
    snapshots: list[ForecastSnapshot],
) -> ArchivedActualSource:
    start, end = local_day_bounds(target_date, binding.timezone)
    selected = compose_forecasts(
        [
            ForecastVintage(
                snapshot.pk,
                cast(datetime, snapshot.coverage_start),
                cast(datetime, snapshot.coverage_end),
                snapshot_rows(snapshot),
            )
            for snapshot in snapshots
        ],
        start,
        end,
    )
    intervals = tuple(
        {**row, "source_kind": "estimated_actuals"}
        for row in completed_actual_intervals(selected.intervals, cutoff)
    )
    owners = [row for row in snapshots if row.pk in selected.snapshot_ids]
    if not owners:
        raise ValueError("Pinned archived actual sources do not cover the selected day")
    composition = ForecastComposition(
        intervals, selected.segments, selected.snapshot_ids, selected.prorated
    )
    return ArchivedActualSource(owners[0], owners, composition, cutoff)


def replay_archived_actual_source(
    binding: SiteBinding | None, target_date: date, cutoff: datetime, pin: object
) -> ArchivedActualSource | None:
    if binding is None or pin is None:
        return None
    if not isinstance(pin, dict):
        snapshot = (
            ForecastSnapshot.objects.select_related("job__reference_import", "binding")
            .filter(pk=cast(int, pin))
            .first()
        )
        return ArchivedActualSource(snapshot, [snapshot], None, cutoff) if snapshot else None
    if pin.get("format") != ACTUAL_PIN_FORMAT:
        raise ValueError("Unsupported archived actual selection")
    identifiers = pin["snapshot_ids"]
    if (
        not isinstance(identifiers, list)
        or not identifiers
        or any(type(identifier) is not int or identifier <= 0 for identifier in identifiers)
        or len(set(identifiers)) != len(identifiers)
    ):
        raise ValueError("Pinned archived actual source identities are invalid")
    indexed = {
        row.pk: row
        for row in ForecastSnapshot.objects.select_related("job__reference_import", "binding")
        .filter(
            pk__in=identifiers,
            binding=binding,
            source_kind=SnapshotSourceKind.ESTIMATED_ACTUALS,
            job__endpoint=CollectionEndpoint.ESTIMATED_ACTUALS,
            job__reference_import__isnull=True,
            job__status=CollectionJobStatus.SUCCEEDED,
            collected_at__lte=cutoff,
            available_at__lte=cutoff,
        )
        .filter(Q(issued_at__isnull=True) | Q(issued_at__lte=cutoff))
        .defer("raw_payload")
        .order_by("-collected_at", "-available_at", "-pk")
    }
    if set(indexed) != set(identifiers):
        raise ValueError("Pinned archived actual sources are unavailable")
    snapshots = list(indexed.values())
    source = _compose_native_source(binding, target_date, cutoff, snapshots)
    expected = json.dumps(source.pin, sort_keys=True, separators=(",", ":"), allow_nan=False)
    received = json.dumps(pin, sort_keys=True, separators=(",", ":"), allow_nan=False)
    if expected != received:
        raise ValueError("Pinned archived actual selection does not match its immutable sources")
    return source
