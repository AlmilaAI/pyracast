from datetime import datetime
from typing import cast

from django.db import IntegrityError, transaction

from pyracast.db import violated_constraint
from pyracast.forecast_method.contract import Site
from pyracast.forecast_method.weather_selection import daylight_starts
from pyracast.openmeteo.series import HOUR, HourWindow, Model, ModelSeries, Point

from .contracts import CONTRACT_VERSION, VALUE_ARRAYS, contract_sha256, evidence_values
from .coordination import Clock
from .grid_changes import lock_grid_series
from .models import (
    RUN_UNIQUE,
    AttemptOutcome,
    AttemptStatus,
    ConflictKind,
    HostedRun,
    HostedRunEvidence,
    HostedRunRecheck,
    QualityDecision,
    WeatherAcquisitionConflict,
    WeatherPurchaseAttempt,
)
from .plan import DAY, HistoryItem, Kind
from .rows import SeriesMismatchError, row_sha256, row_values
from .selection import metadata_valid, usable_response
from .store import insert_run


def physical_runs(item: HostedRunRecheck, *, compare_values: bool = False) -> list[HostedRun]:
    return list(
        HostedRun.objects.filter(
            latitude=item.latitude,
            longitude=item.longitude,
            mode=item.mode,
            model=item.model,
            kind=item.kind,
            first_hour=item.first_hour,
        )
        .select_related("evidence", "withdrawal")
        .defer("request", *(() if compare_values else VALUE_ARRAYS))
        .order_by("-version")
    )


def compatible(row: HostedRun, item: HostedRunRecheck) -> bool:
    evidence = getattr(row, "evidence", None)
    return (
        evidence is not None
        and evidence.contract_version == CONTRACT_VERSION
        and evidence.contract_sha256 == item.contract_sha256
    )


def _daylight_mask(row: HostedRun) -> int:
    if not metadata_valid(row.cell_latitude, row.cell_longitude, row.elevation_m):
        return 0
    site = Site(float(row.latitude), float(row.longitude), row.elevation_m)
    hours = tuple(row.first_hour + i * HOUR for i in range(row.hour_count))
    daylight = daylight_starts(site, hours)
    evidence = row.evidence
    return (
        sum(1 << i for i, t in enumerate(hours) if t in daylight)
        & int(evidence.ghi_mask, 16)
        & int(evidence.dni_mask, 16)
        & int(evidence.dhi_mask, 16)
        & int(evidence.temperature_2m_mask, 16)
    )


def usable_run(row: HostedRun) -> bool:
    return bool(_daylight_mask(row))


def _same_grid(a: HostedRun, b: HostedRun) -> bool:
    return (a.cell_latitude, a.cell_longitude, a.elevation_m, a.evidence.domain_evidence) == (
        b.cell_latitude,
        b.cell_longitude,
        b.elevation_m,
        b.evidence.domain_evidence,
    )


def _strict_gain(candidate: HostedRun, incumbent: HostedRun) -> bool:
    if not _same_grid(candidate, incumbent):
        return False
    old, new = _daylight_mask(incumbent), _daylight_mask(candidate)
    return (
        old != new
        and old & new == old
        and all(
            was is None or value == was
            for field in VALUE_ARRAYS
            for was, value in zip(getattr(incumbent, field), getattr(candidate, field), strict=True)
        )
    )


def _candidate(item: HostedRunRecheck, series: ModelSeries, version: int) -> HostedRun:
    start = item.first_hour
    run = start if item.kind == "single_run" else None
    window = HourWindow(start, start + (3 * DAY if run else DAY))
    plan = HistoryItem(Model(item.model), cast(Kind, item.kind), run, window)
    values = row_values(plan, series)
    if (
        values["latitude"],
        values["longitude"],
        values["mode"],
        contract_sha256(series.mode, plan.model, plan.kind),
    ) != (item.latitude, item.longitude, item.mode, item.contract_sha256):
        raise SeriesMismatchError("Weather response does not match the reserved point or contract.")
    candidate = HostedRun(**values, sha256=row_sha256(values), version=version)
    candidate.evidence = HostedRunEvidence(
        **evidence_values(candidate, received_at=series.requests[0].received_at)
    )
    return candidate


def _retain(attempt: WeatherPurchaseAttempt, row: HostedRun, kind: ConflictKind) -> None:
    WeatherAcquisitionConflict.objects.create(
        attempt=attempt,
        conflict_kind=kind,
        hour_count=row.hour_count,
        cell_latitude=row.cell_latitude,
        cell_longitude=row.cell_longitude,
        elevation_m=row.elevation_m,
        request=row.request,
        contract_sha256=row.evidence.contract_sha256,
        domain_evidence=row.evidence.domain_evidence,
        sha256=row.sha256,
        provenance_sha256=row.evidence.provenance_sha256,
        fetched_at=row.fetched_at,
        received_at=cast(datetime, row.evidence.received_at),
        **{name: getattr(row, name) for name in VALUE_ARRAYS},
    )


def admit_answer(attempt: WeatherPurchaseAttempt, series: ModelSeries, clock: Clock) -> bool | None:
    # A rollback to the retry savepoint must not release the series lock.
    item = attempt.item
    lock_grid_series(
        item.latitude,
        item.longitude,
        item.mode,
        CONTRACT_VERSION,
        item.contract_sha256,
        item.model,
        item.kind,
        item.first_hour,
    )
    # A direct import can fill the physical slot without owning a purchase.
    retries = 2
    while True:
        try:
            with transaction.atomic():
                return _admit(attempt, series, clock)
        except IntegrityError as error:
            if violated_constraint(error) != RUN_UNIQUE or not retries:
                raise
            retries -= 1


def _admit(attempt: WeatherPurchaseAttempt, series: ModelSeries, clock: Clock) -> bool | None:
    item = attempt.item
    named = item.kind == "single_run"
    late = named and attempt.status == AttemptStatus.EXPIRED_IN_FLIGHT
    rows = physical_runs(item, compare_values=late)
    candidate = _candidate(item, series, rows[0].version + 1 if named and rows else 1)
    usable = usable_response(Point(float(item.latitude), float(item.longitude)), series)
    matching = [row for row in rows if compatible(row, item)]
    for row in matching:
        if candidate.sha256 == row.sha256 and _same_grid(candidate, row):
            if hasattr(row, "withdrawal"):
                attempt.quality_decision = QualityDecision.WITHDRAWN_REPEAT
                attempt.outcome = AttemptOutcome.WITHDRAWN_REPEAT
                return False
            attempt.stored_run = row
            attempt.quality_decision = QualityDecision.REUSED_EQUAL
            attempt.outcome = AttemptOutcome.REUSED_EQUAL
            return usable
    if rows and not named:
        if matching:
            _retain(attempt, candidate, ConflictKind.FIXED_SLOT_CONFLICT)
            attempt.quality_decision = QualityDecision.FIXED_CONFLICT_RETAINED
            attempt.outcome = AttemptOutcome.FIXED_CONFLICT_RETAINED
        else:
            attempt.quality_decision = QualityDecision.SLOT_BLOCKED
            attempt.outcome = AttemptOutcome.SLOT_BLOCKED
        return None
    incumbents = []
    if late and matching:
        newer = set(
            item.attempts.filter(
                generation__gt=attempt.generation, stored_run__isnull=False
            ).values_list("stored_run_id", flat=True)
        )
        incumbents = [r for r in matching if r.pk in newer and not hasattr(r, "withdrawal")]
    if any(not _strict_gain(candidate, row) for row in incumbents):
        _retain(attempt, candidate, ConflictKind.UNORDERED_NAMED_CONFLICT)
        attempt.quality_decision = QualityDecision.WITHHELD_CONFLICT
        attempt.outcome = AttemptOutcome.WITHHELD_CONFLICT
        return None
    insert_run(candidate, candidate.evidence, clock)
    attempt.quality_decision = (
        QualityDecision.STRICT_COVERAGE_GAIN if incumbents else QualityDecision.ADMITTED
    )
    attempt.outcome = AttemptOutcome.STORED_USABLE if usable else AttemptOutcome.STORED_UNUSABLE
    attempt.stored_run = candidate
    return usable
