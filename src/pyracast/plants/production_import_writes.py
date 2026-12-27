from bisect import bisect_left, bisect_right
from collections import Counter
from collections.abc import Iterator
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from decimal import Decimal
from hashlib import sha256
from itertools import groupby
from zoneinfo import ZoneInfo

from django.db.models import Q
from django.utils import timezone

from pyracast.energy import ENERGY_MAX_MWH, ENERGY_QUANTUM_MWH, quantize_energy_mwh
from pyracast.plants.intervals import SUPPORTED_INTERVAL_MINUTES, sum_tiled_energy, tile_exact
from pyracast.plants.measurements import (
    Measurement,
    ProductionMeasurements,
    select_production_measurements,
)
from pyracast.plants.models import (
    ProductionImport,
    ProductionImportJob,
    ProductionObservation,
)
from pyracast.plants.observations import earlier_entries, effective_entries
from pyracast.plants.production_changes import (
    PreparedChange,
    ProductionChange,
    ProductionImportMetadata,
    _commit,
    _coverage_violations,
    _resolve_production_import,
    local_hour_span,
    prepare_production_changes,
    utc_hour_bounds,
    verify_coverage,
)
from pyracast.plants.production_import_analysis import Reading, Refusal


@dataclass(slots=True)
class Chunk:
    rows: list[Reading]
    days: int
    written_steps: dict[timedelta, Decimal]

    @property
    def start(self) -> datetime:
        return self.rows[0].starts_at

    @property
    def end(self) -> datetime:
        return self.rows[-1].ends_at

    @property
    def key(self) -> str:
        return self.rows[-1].day.isoformat()


def _written_steps(rows: list[Reading]) -> dict[timedelta, Decimal]:
    """The finest digit of the whole file for each length: a spreadsheet writes 8.00 as 8."""
    steps: dict[timedelta, Decimal] = {}
    for row in rows:
        steps[row.length] = min(row.last_digit_mwh, steps.get(row.length, row.last_digit_mwh))
    return steps


def chunks(rows: list[Reading]) -> Iterator[Chunk]:
    steps = _written_steps(rows)
    pending: list[Reading] = []
    count = 0
    for day, group in groupby(rows, key=lambda r: r.day):
        if pending and day - pending[0].day >= timedelta(days=7):
            yield Chunk(pending, count, steps)
            pending = []
            count = 0
        pending.extend(group)
        count += 1
    if pending:
        yield Chunk(pending, count, steps)


@dataclass(slots=True)
class Changes:
    counts: Counter[str] = field(default_factory=Counter)
    reverts: list[ProductionChange] = field(default_factory=list)
    sets: list[ProductionChange] = field(default_factory=list)
    refused: list[Refusal] = field(default_factory=list)
    fingerprint: str = ""


def _equal(row: Reading, group: list[Measurement], written_step_mwh: Decimal) -> bool:
    if tile_exact(group, row.starts_at, row.ends_at) is None:
        return False
    total = sum_tiled_energy(m.energy_mwh for m in group)
    if total >= float(ENERGY_MAX_MWH):
        return False
    difference = abs(quantize_energy_mwh(Decimal(repr(total))) - row.energy_mwh)
    if len(group) == 1:
        return difference == 0
    # The file rounded the hour, and storage rounded each value that was summed.
    return difference <= (written_step_mwh + len(group) * ENERGY_QUANTUM_MWH) / 2


def _keeps_mark(row: Reading, saved: Measurement, heads: dict[int, ProductionObservation]) -> bool:
    """A file without a status column says nothing against a mark that a person set."""
    head = heads.get(saved.pk) if saved.pk is not None else None
    typed = head is not None and head.production_import_id is None
    return saved.quality == row.quality or (typed and not row.status_stated)


def _unchanged(
    chunk: Chunk,
    overlaps: list[list[Measurement]],
    heads: dict[int, ProductionObservation],
) -> set[int]:
    return {
        i
        for i, (row, group) in enumerate(zip(chunk.rows, overlaps, strict=True))
        if _equal(row, group, chunk.written_steps[row.length])
        and all(_keeps_mark(row, m, heads) for m in group)
    }


def _classify_overlaps(
    selected: ProductionMeasurements, chunk: Chunk
) -> tuple[
    list[tuple[Measurement, range]],
    list[list[Measurement]],
    dict[int, ProductionObservation],
]:
    existing = [
        m
        for m in selected.selection.effective
        if m.starts_at < chunk.end and m.ends_at > chunk.start
    ]
    heads = {r.pk: r for r in selected.eligible_manual}
    providers = {r.starts_at: r for r in selected.selection.providers}
    starts = [r.starts_at for r in chunk.rows]
    ends = [r.ends_at for r in chunk.rows]
    overlaps: list[list[Measurement]] = [[] for _ in starts]
    affected: list[tuple[Measurement, range]] = []
    for m in existing:
        indices = range(bisect_right(ends, m.starts_at), bisect_left(starts, m.ends_at))
        if not indices:
            continue
        m = providers[m.starts_at] if m.pk is None else replace(m, quality=heads[m.pk].quality)
        affected.append((m, indices))
        for i in indices:
            overlaps[i].append(m)
    return affected, overlaps, heads


def _propagate_blocked(blocked: set[int], affected: list[tuple[Measurement, range]]) -> None:
    if not blocked:
        return
    for group in (affected, reversed(affected)):
        for _, indices in group:
            if any(i in blocked for i in indices):
                blocked.update(indices)


def _classify_projection(
    job: ProductionImportJob,
    selected: ProductionMeasurements,
    chunk: Chunk,
    *,
    blocked: set[int],
    now: datetime,
    affected: list[tuple[Measurement, range]] | None = None,
    overlaps: list[list[Measurement]] | None = None,
    heads: dict[int, ProductionObservation] | None = None,
) -> tuple[
    list[tuple[datetime, datetime]],
    list[ProductionObservation],
    list[tuple[datetime, datetime]],
    list[tuple[datetime, datetime]],
]:
    if affected is None or overlaps is None or heads is None:
        affected, overlaps, heads = _classify_overlaps(selected, chunk)
    starts = [r.starts_at for r in chunk.rows]
    ends = [r.ends_at for r in chunk.rows]
    code_run = job.code_run
    changed: set[int] = set()
    sets: list[Reading] = []
    unchanged = _unchanged(chunk, overlaps, heads)
    for i, row in enumerate(chunk.rows):
        if i in blocked or i in unchanged:
            continue
        changed.add(i)
        sets.append(row)
    reverted_pks: set[int] = set()
    reverted_spans: list[tuple[datetime, datetime]] = []
    for m, indices in affected:
        if not any(i in changed for i in indices):
            continue
        head = heads.get(m.pk) if m.pk is not None else None
        if (
            head is not None
            and head.code_run == code_run
            and (m.starts_at, m.ends_at) != (starts[indices.start], ends[indices.start])
        ):
            reverted_pks.add(head.pk)
            reverted_spans.append((m.starts_at, m.ends_at))
    set_bounds = {(row.starts_at, row.ends_at) for row in sets}
    live_active = [
        row
        for row in selected.eligible_manual
        if row.code_run == code_run
        and not row.is_reverted
        and row.pk not in reverted_pks
        and (row.starts_at, row.ends_at) not in set_bounds
    ]
    pending = [
        ProductionObservation(
            measurement_basis=job.measurement_basis,
            code_run=code_run,
            starts_at=row.starts_at,
            ends_at=row.ends_at,
            energy_mwh=row.energy_mwh,
            quality=row.quality,
            source=row.source,
            is_reverted=False,
            created_at=now,
        )
        for row in sets
    ]
    post_active = sorted([*live_active, *pending], key=lambda row: (row.starts_at, row.pk or 0))
    earlier = earlier_entries(selected.eligible_manual, code_run)
    post_manual = effective_entries([*post_active, *earlier])
    touched_spans = sorted([*reverted_spans, *((row.starts_at, row.ends_at) for row in sets)])
    post_active_spans = sorted((row.starts_at, row.ends_at) for row in post_active)
    post_manual_spans = sorted((row.starts_at, row.ends_at) for row in post_manual)
    return touched_spans, earlier, post_active_spans, post_manual_spans


def classify(job: ProductionImportJob, chunk: Chunk, now: datetime) -> Changes:  # noqa: C901
    zone = ZoneInfo((job.configuration or job.plant.region).timezone)
    h_start, h_end = local_hour_span(chunk.rows, zone)
    start, end = utc_hour_bounds(h_start - timedelta(hours=1), h_end + timedelta(hours=1))
    selected = select_production_measurements(job.plant, job.configuration, start, end, now)
    affected, overlaps, heads = _classify_overlaps(selected, chunk)
    changes = Changes()
    starts = [r.starts_at for r in chunk.rows]
    ends = [r.ends_at for r in chunk.rows]
    blocked: set[int] = set()
    digest = sha256()
    # A worker deployed after confirmation may interpret the same bytes differently.
    digest.update(repr(sorted(chunk.written_steps.items())).encode())
    for row in chunk.rows:
        planned = (
            row.starts_at,
            row.ends_at,
            row.energy_mwh,
            row.quality,
            row.source,
            row.status_stated,
        )
        digest.update(repr(planned).encode())
    for m, indices in affected:
        digest.update(repr((m.pk, m.starts_at, m.ends_at, m.energy_mwh, m.quality)).encode())
        if (
            starts[indices.start] > m.starts_at
            or ends[indices.stop - 1] < m.ends_at
            or any(ends[i - 1] != starts[i] for i in indices[1:])
        ):
            blocked.update(indices)
    # Hash hidden protected rows (entries of earlier runs and unmasked providers) so review and
    # commit agree.
    for entry in earlier_entries(selected.eligible_manual, job.code_run):
        if entry.starts_at < h_end and entry.ends_at > h_start:
            hidden = (
                entry.pk,
                entry.starts_at,
                entry.ends_at,
                entry.energy_mwh,
                entry.quality,
            )
            digest.update(repr(("earlier", *hidden)).encode())
    for p in sorted(
        (p for p in selected.selection.providers if p.starts_at < h_end and p.ends_at > h_start),
        key=lambda p: (p.starts_at, p.ends_at),
    ):
        digest.update(repr(("provider", p.starts_at, p.ends_at, p.energy_mwh, p.quality)).encode())
    # A shifted saved hour can join two incoming hours into one indivisible replacement.
    _propagate_blocked(blocked, affected)
    # Fixed-point pass enforcing the post-change coverage rule across hidden entries and providers.
    while True:
        touched_spans, earlier, post_active_spans, post_manual_spans = _classify_projection(
            job,
            selected,
            chunk,
            blocked=blocked,
            now=now,
            affected=affected,
            overlaps=overlaps,
            heads=heads,
        )
        if not touched_spans:
            break
        violations = _coverage_violations(
            touched_spans,
            earlier,
            selected.selection.providers,
            post_active_spans,
            post_manual_spans,
        )
        added: set[int] = set()
        for target, _ in violations:
            added.update(
                range(bisect_right(ends, target.starts_at), bisect_left(starts, target.ends_at))
            )
            for m, indices in affected:
                if m.starts_at < target.ends_at and m.ends_at > target.starts_at:
                    added.update(indices)
            for entry in earlier:
                if entry.starts_at < target.ends_at and entry.ends_at > target.starts_at:
                    added.update(
                        range(
                            bisect_right(ends, entry.starts_at), bisect_left(starts, entry.ends_at)
                        )
                    )
        if added <= blocked:
            break
        blocked.update(added)
        _propagate_blocked(blocked, affected)
    changes.fingerprint = digest.hexdigest()
    changed = set()
    unchanged = _unchanged(chunk, overlaps, heads)
    for i, row in enumerate(chunk.rows):
        if i in blocked:
            changes.refused.append(row.refusal("partial_interval_overlap"))
        elif i in unchanged:
            changes.counts["unchanged"] += 1
        else:
            changed.add(i)
            changes.sets.append(
                ProductionChange(
                    row.starts_at, row.ends_at, None, "set", row.energy_mwh, row.quality, row.source
                )
            )
    changes.counts["writable"] = len(changes.sets)
    changes.counts["displaced_earlier_entered"] = 0
    for m, indices in affected:
        if not any(i in changed for i in indices):
            continue
        head = heads.get(m.pk) if m.pk is not None else None
        if head is None:
            changes.counts["displaced_meter"] += 1
        elif head.code_run != job.code_run:
            changes.counts["displaced_earlier_entered"] += 1
        else:
            changes.counts[
                "displaced_imported" if head.production_import_id else "displaced_typed"
            ] += 1
            if (m.starts_at, m.ends_at) != (starts[indices.start], ends[indices.start]):
                changes.reverts.append(ProductionChange(m.starts_at, m.ends_at, head.pk, "revert"))
    return changes


def revisions_changed(job: ProductionImportJob, chunk: Chunk) -> bool:
    rows = ProductionObservation.objects.filter(
        Q(created_at__gt=job.reviewed_at) | Q(pk__gt=job.reviewed_observation_id),
        plant=job.plant,
        measurement_basis=job.measurement_basis,
        code_run=job.code_run,
        starts_at__lt=chunk.end,
        ends_at__gt=chunk.start,
        is_current=True,
    )
    if job.production_import_id:
        rows = rows.exclude(production_import_id=job.production_import_id)
    return rows.exists()


def ensure_production_import(job: ProductionImportJob) -> ProductionImport:
    if job.production_import is None:
        job.production_import = _resolve_production_import(
            job.plant,
            job.actor,
            job.measurement_basis,
            ProductionImportMetadata(job.import_key, job.file_sha256, job.file_name, job.file_unit),
            job.interval_minutes,
        )
    return job.production_import


def commit_chunk(job: ProductionImportJob, chunk: Chunk, changes: Changes) -> None:
    configuration = job.configuration
    if configuration is None:
        raise ValueError("An import saves only under approved technical details.")
    if changes.sets:
        ensure_production_import(job)
    prepared_reverts: list[PreparedChange] = []
    if changes.reverts:
        prepared_reverts = prepare_production_changes(
            configuration,
            "MWh",
            changes.reverts,
            allowed_intervals=SUPPORTED_INTERVAL_MINUTES,
            capture_revisions=True,
            allow_replay=False,
            check_coverage=False,
        )
        _commit(
            job.actor,
            configuration,
            [r for r in prepared_reverts if r.writes],
            production_import=job.production_import,
        )
    prepared_sets: list[PreparedChange] = []
    if changes.sets:
        prepared_sets = prepare_production_changes(
            configuration,
            "MWh",
            changes.sets,
            allowed_intervals=SUPPORTED_INTERVAL_MINUTES,
            capture_revisions=True,
            allow_replay=False,
            check_coverage=False,
        )
    if prepared_reverts or prepared_sets:
        verify_coverage(
            configuration,
            [*prepared_reverts, *prepared_sets],
            now=timezone.now(),
        )
    if prepared_sets:
        _commit(
            job.actor,
            configuration,
            [r for r in prepared_sets if r.writes],
            production_import=job.production_import,
        )
    job.day_cursor = chunk.rows[-1].day
    job.progress["days_done"] += chunk.days
    job.progress["written"] += len(changes.sets)
    job.progress["unchanged"] += changes.counts["unchanged"]
