from bisect import bisect_left, bisect_right
from collections import Counter
from collections.abc import Iterator
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from decimal import Decimal
from hashlib import sha256
from itertools import groupby

from django.db.models import Q

from pyracast.energy import ENERGY_MAX_MWH, quantize_energy_mwh
from pyracast.plants.intervals import SUPPORTED_INTERVAL_MINUTES, sum_tiled_energy, tile_exact
from pyracast.plants.measurements import Measurement, select_production_measurements
from pyracast.plants.models import ProductionImportJob, ProductionObservation
from pyracast.plants.production_changes import (
    ProductionChange,
    ProductionImportMetadata,
    _commit,
    _resolve_production_import,
    prepare_production_changes,
)
from pyracast.plants.production_import_analysis import Reading, Refusal


@dataclass(slots=True)
class Chunk:
    rows: list[Reading]
    days: int

    @property
    def start(self) -> datetime:
        return self.rows[0].starts_at

    @property
    def end(self) -> datetime:
        return self.rows[-1].ends_at

    @property
    def key(self) -> str:
        return self.rows[-1].day.isoformat()


def chunks(rows: list[Reading]) -> Iterator[Chunk]:
    pending: list[Reading] = []
    count = 0
    for day, group in groupby(rows, key=lambda r: r.day):
        if pending and day - pending[0].day >= timedelta(days=7):
            yield Chunk(pending, count)
            pending = []
            count = 0
        pending.extend(group)
        count += 1
    if pending:
        yield Chunk(pending, count)


@dataclass(slots=True)
class Changes:
    counts: Counter[str] = field(default_factory=Counter)
    reverts: list[ProductionChange] = field(default_factory=list)
    sets: list[ProductionChange] = field(default_factory=list)
    refused: list[Refusal] = field(default_factory=list)
    fingerprint: str = ""


def _equal(row: Reading, group: list[Measurement]) -> bool:
    if tile_exact(group, row.starts_at, row.ends_at) is None or not all(
        m.quality == row.quality for m in group
    ):
        return False
    total = sum_tiled_energy(m.energy_mwh for m in group)
    if total is None or total >= float(ENERGY_MAX_MWH):
        return False
    return quantize_energy_mwh(Decimal(repr(total))) == row.energy_mwh


def classify(job: ProductionImportJob, chunk: Chunk, now: datetime) -> Changes:
    start, end = chunk.start - timedelta(hours=1), chunk.end + timedelta(hours=1)
    selected = select_production_measurements(job.plant, job.configuration, start, end, now)
    existing = [
        m
        for m in selected.selection.effective
        if m.starts_at < chunk.end and m.ends_at > chunk.start
    ]
    heads = {r.pk: r for r in selected.eligible_manual}
    providers = {r.starts_at: r for r in selected.selection.providers}
    changes = Changes()
    starts = [r.starts_at for r in chunk.rows]
    ends = [r.ends_at for r in chunk.rows]
    blocked: set[int] = set()
    overlaps: list[list[Measurement]] = [[] for _ in starts]
    affected = []
    digest = sha256()
    # A worker deployed after confirmation may interpret the same bytes differently.
    for row in chunk.rows:
        planned = (row.starts_at, row.ends_at, row.energy_mwh, row.quality, row.source)
        digest.update(repr(planned).encode())
    for m in existing:
        indices = range(bisect_right(ends, m.starts_at), bisect_left(starts, m.ends_at))
        if not indices:
            continue
        m = providers[m.starts_at] if m.pk is None else replace(m, quality=heads[m.pk].quality)
        digest.update(repr((m.pk, m.starts_at, m.ends_at, m.energy_mwh, m.quality)).encode())
        affected.append((m, indices))
        for i in indices:
            overlaps[i].append(m)
        if (
            starts[indices.start] > m.starts_at
            or ends[indices.stop - 1] < m.ends_at
            or any(ends[i - 1] != starts[i] for i in indices[1:])
        ):
            blocked.update(indices)
    # A shifted saved hour can join two incoming hours into one indivisible replacement.
    if blocked:
        for group in (affected, reversed(affected)):
            for _, indices in group:
                if any(i in blocked for i in indices):
                    blocked.update(indices)
    changes.fingerprint = digest.hexdigest()
    changed = set()
    for i, row in enumerate(chunk.rows):
        if i in blocked:
            changes.refused.append(row.refusal("partial_interval_overlap"))
        elif _equal(row, overlaps[i]):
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


def commit_chunk(job: ProductionImportJob, chunk: Chunk, changes: Changes) -> None:
    if changes.sets and not job.production_import_id:
        job.production_import = _resolve_production_import(
            job.plant,
            job.actor,
            job.measurement_basis,
            ProductionImportMetadata(job.import_key, job.file_sha256, job.file_name, job.file_unit),
            job.interval_minutes,
        )
    for batch in (changes.reverts, changes.sets):
        if batch:
            prepared = prepare_production_changes(
                job.configuration,
                "MWh",
                batch,
                allowed_intervals=SUPPORTED_INTERVAL_MINUTES,
                capture_revisions=True,
                allow_replay=False,
            )
            _commit(
                job.actor,
                job.configuration,
                [r for r in prepared if r.writes],
                production_import=job.production_import,
            )
    job.day_cursor = chunk.rows[-1].day
    job.progress["days_done"] += chunk.days
    job.progress["written"] += len(changes.sets)
    job.progress["unchanged"] += changes.counts["unchanged"]
