from collections import Counter
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, date, datetime
from itertools import groupby

from django.db.models import Count, Q, QuerySet
from django.db.models.functions import ExtractHour, TruncDate

from .contracts import VALUE_ARRAYS
from .grid_changes import classify_pair, classify_run_comparability
from .models import HostedRun, WeatherGridChange


@dataclass(frozen=True)
class ReconciliationSummary:
    created: int = 0
    existing: int = 0
    unchanged: int = 0
    incompatible_contract: int = 0
    incompatible_request: int = 0
    invalid_metadata: int = 0
    insufficient_evidence: int = 0
    single_run_series: int = 0


@dataclass(frozen=True)
class ArchiveGroup:
    model: str
    mode: str
    kind: str
    utc_cycle: int
    contract_version: int | None
    contract_sha256: str | None


@dataclass(frozen=True)
class ArchiveInspection:
    series: int
    transitions: dict[str, int]
    groups: list[dict[str, object]]
    min_fetched_at: datetime | None
    max_fetched_at: datetime | None
    open_occurrences: int
    reviewed_occurrences: int
    historical_archive_reconstruction: str = "unknown"


def _group(row: HostedRun) -> ArchiveGroup:
    evidence = getattr(row, "evidence", None)
    return ArchiveGroup(
        row.model,
        row.mode,
        row.kind,
        row.first_hour.astimezone(UTC).hour,
        evidence.contract_version if evidence else None,
        evidence.contract_sha256 if evidence else None,
    )


def _series_key(row: HostedRun) -> tuple[object, ...]:
    return row.latitude, row.longitude, _group(row)


def archive_comparisons(
    rows: QuerySet[HostedRun],
) -> Iterator[tuple[HostedRun | None, HostedRun, str]]:
    ordered = (
        rows.select_related("evidence")
        .defer(*VALUE_ARRAYS)
        .alias(cycle=ExtractHour("first_hour", tzinfo=UTC))
        .order_by(
            "latitude",
            "longitude",
            "mode",
            "model",
            "kind",
            "cycle",
            "evidence__contract_version",
            "evidence__contract_sha256",
            "first_hour",
            "version",
        )
    )
    for _, series in groupby(ordered.iterator(chunk_size=500), key=_series_key):
        previous = None
        length = 0
        for row in series:
            verdict = classify_run_comparability(row, getattr(row, "evidence", None))
            if verdict != "comparable":
                yield None, row, verdict
                continue
            length += 1
            yield previous, row, classify_pair(previous, row) if previous else "first"
            previous = row
        if length == 1 and previous:
            yield None, previous, "single_run_series"


def reconcile_weather_grid_changes(*, now: datetime | None = None) -> ReconciliationSummary:
    counts: Counter[str] = Counter()
    for before, after, result in archive_comparisons(HostedRun.objects.all()):
        if result == "first":
            continue
        if before is None or result == "unchanged":
            counts[result] += 1
            continue
        _, created = WeatherGridChange.objects.get_or_create(
            before_id=before.pk,
            after_id=after.pk,
            defaults={"detected_at": now or after.evidence.received_at or after.fetched_at},
        )
        counts["created" if created else "existing"] += 1
    return ReconciliationSummary(**counts)


def inspect_weather_grid_archive(
    *,
    model: str | None = None,
    window_start: date | None = None,
    window_end: date | None = None,
) -> ArchiveInspection:
    runs = HostedRun.objects.alias(day=TruncDate("first_hour", tzinfo=UTC))
    changes = WeatherGridChange.objects.alias(day=TruncDate("after__run__first_hour", tzinfo=UTC))
    if model:
        runs = runs.filter(model=model)
        changes = changes.filter(after__run__model=model)
    if window_end:
        runs = runs.filter(day__lte=window_end)
        changes = changes.filter(day__lte=window_end)
    if window_start:
        changes = changes.filter(day__gte=window_start)
    first = last = None
    groups: dict[ArchiveGroup, Counter[str]] = {}
    series = 0
    previous_key = None
    totals: Counter[str] = Counter()
    for _, row, result in archive_comparisons(runs):
        # The first initialisation in the window may have a predecessor outside it.
        if window_start and row.first_hour.astimezone(UTC).date() < window_start:
            continue
        group = _group(row)
        counts = groups.setdefault(group, Counter())
        key = _series_key(row)
        if key != previous_key:
            series += 1
            counts["series"] += 1
            previous_key = key
        first = min(first, row.fetched_at) if first else row.fetched_at
        last = max(last, row.fetched_at) if last else row.fetched_at
        if result not in ("first", "single_run_series"):
            counts[result] += 1
            totals[result] += 1
    states = changes.aggregate(
        open=Count("pk", filter=Q(disposition__isnull=True)), reviewed=Count("disposition")
    )
    return ArchiveInspection(
        series,
        dict(totals),
        [{**vars(k), **v} for k, v in groups.items()],
        first,
        last,
        states["open"],
        states["reviewed"],
    )
