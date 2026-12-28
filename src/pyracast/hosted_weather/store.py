from collections.abc import Callable
from datetime import datetime, timedelta
from functools import partial
from time import monotonic
from typing import Literal

from django.db import IntegrityError, transaction
from django.db.models import Exists, Max, OuterRef, Q, QuerySet
from django.utils import timezone

from pyracast.db import violated_constraint
from pyracast.openmeteo.series import ModelSeries, Point

from .contracts import CONTRACT_VERSION, VALUE_ARRAYS, contract_sha256, evidence_values
from .grid_changes import lock_grid_series, record_grid_changes_for_run
from .light import check_light
from .models import RUN_UNIQUE, HostedRun, HostedRunAvailability, HostedRunEvidence
from .plan import HistoryItem
from .rows import SeriesMismatchError as SeriesMismatch
from .rows import row_sha256, row_values

__all__ = ["SeriesMismatch", "store_named_run", "store_series"]

type Clock = Callable[[], datetime]


# Two points' past weather arrives side by side, about four answers a second each: these runs reach
# about two minutes back, further than one dispatcher cycle.
NEWEST_RUNS = 1000
WHOLE_SEARCH_INTERVAL = timedelta(hours=1)


class _WholeSearch:
    """Starts due, so runs left behind while no process looked are found by the next one."""

    def __init__(self) -> None:
        self._due_at = float("-inf")

    def is_due(self) -> bool:
        return monotonic() >= self._due_at

    def finished(self) -> None:
        self._due_at = monotonic() + WHOLE_SEARCH_INTERVAL.total_seconds()


_whole_search = _WholeSearch()


def _publish(evidence: QuerySet[HostedRunEvidence], clock: Clock | None, limit: int) -> int:
    # An outer transaction could see evidence it hasn't committed yet.
    if not transaction.get_autocommit():
        return 0
    published = HostedRunAvailability.objects.filter(run_id=OuterRef("run_id"))
    rows = list(
        evidence.filter(~Exists(published))
        .order_by("run_id")
        .values_list("run_id", "received_at")[:limit]
    )
    if not rows:
        return 0
    sampled = (clock or timezone.now)()
    without_receipt = [pk for pk, received in rows if received is None]
    fetched = dict(HostedRun.objects.filter(pk__in=without_receipt).values_list("pk", "fetched_at"))
    HostedRunAvailability.objects.bulk_create(
        [
            HostedRunAvailability(run_id=pk, available_at=max(sampled, received or fetched[pk]))
            for pk, received in rows
        ],
        ignore_conflicts=True,
    )
    return len(rows)


def publish_availability(run_id: int, *, clock: Clock | None = None) -> bool:
    return bool(_publish(HostedRunEvidence.objects.filter(run_id=run_id), clock, 1))


def reconcile_pending_availability(*, clock: Clock | None = None, limit: int = 200) -> int:
    evidence = HostedRunEvidence.objects.all()
    if not _whole_search.is_due():
        newest = evidence.order_by("-run_id").values("run_id")[:NEWEST_RUNS]
        return _publish(evidence.filter(run_id__in=newest), clock, limit)
    count = _publish(evidence, clock, limit)
    if count < limit and transaction.get_autocommit():
        _whole_search.finished()
    return count


def insert_run(run: HostedRun, evidence: HostedRunEvidence, clock: Clock | None) -> None:
    lock_grid_series(
        run.latitude,
        run.longitude,
        run.mode,
        evidence.contract_version,
        evidence.contract_sha256,
        run.model,
        run.kind,
        run.first_hour,
    )
    run.save(force_insert=True)
    evidence.run = run
    evidence.save(force_insert=True)
    record_grid_changes_for_run(
        run, evidence, detected_at=evidence.received_at or (clock or timezone.now)()
    )
    transaction.on_commit(partial(publish_availability, run.pk, clock=clock), robust=True)


def store_series(
    item: HistoryItem,
    series: ModelSeries,
    point: Point,
    *,
    version: int = 1,
    clock: Clock | None = None,
) -> Literal["stored", "held", "slot_blocked"]:
    values = row_values(item, series)
    if point != Point(float(values["latitude"]), float(values["longitude"])):
        raise SeriesMismatch("The hourly series was requested at a different point.")
    check_light(series)
    digest = row_sha256(values)
    contract = contract_sha256(series.mode, item.model, item.kind)
    physical = HostedRun.objects.filter(
        latitude=values["latitude"],
        longitude=values["longitude"],
        mode=series.mode,
        model=item.model,
        kind=item.kind,
        first_hour=item.window.start,
        version__gte=version,
    )
    compatible = Q(evidence__contract_version=CONTRACT_VERSION, evidence__contract_sha256=contract)
    retries = 3
    while True:
        if item.run_time is not None:
            occupied = physical.aggregate(
                latest=Max("version"), matching=Max("version", filter=compatible)
            )
            if occupied["matching"] is not None:
                return "held"
            if occupied["latest"] is not None:
                version = occupied["latest"] + 1
        try:
            with transaction.atomic():
                run = HostedRun(**values, sha256=digest, version=version)
                evidence = HostedRunEvidence(
                    **evidence_values(run, received_at=series.requests[0].received_at)
                )
                insert_run(run, evidence, clock)
        except IntegrityError as error:
            if violated_constraint(error) != RUN_UNIQUE or retries == 0:
                raise
            if item.run_time is None:
                return "held" if physical.filter(compatible).exists() else "slot_blocked"
            retries -= 1
        else:
            return "stored"


def store_named_run(
    item: HistoryItem,
    series: ModelSeries,
    point: Point,
    *,
    clock: Clock | None = None,
) -> Literal["stored", "held", "withdrawn_repeat"]:
    """Stores a named run under the series lock, versioning past withdrawn or partial rows."""
    if item.run_time is None:
        raise SeriesMismatch("A named run requires an initialisation time.")
    values = row_values(item, series)
    if point != Point(float(values["latitude"]), float(values["longitude"])):
        raise SeriesMismatch("The hourly series was requested at a different point.")
    check_light(series)
    digest = row_sha256(values)
    contract = contract_sha256(series.mode, item.model, item.kind)
    retries = 3
    while True:
        try:
            with transaction.atomic():
                lock_grid_series(
                    values["latitude"],
                    values["longitude"],
                    series.mode,
                    CONTRACT_VERSION,
                    contract,
                    item.model,
                    item.kind,
                    item.window.start,
                )
                existing = list(
                    HostedRun.objects.filter(
                        latitude=values["latitude"],
                        longitude=values["longitude"],
                        mode=series.mode,
                        model=item.model,
                        kind=item.kind,
                        first_hour=item.window.start,
                    )
                    .select_related("evidence", "withdrawal")
                    .defer("request", *VALUE_ARRAYS)
                    .order_by("-version")
                )
                version = existing[0].version + 1 if existing else 1
                run = HostedRun(**values, sha256=digest, version=version)
                candidate_evidence = HostedRunEvidence(
                    **evidence_values(run, received_at=series.requests[0].received_at)
                )
                for row in existing:
                    evidence = getattr(row, "evidence", None)
                    if (
                        evidence is None
                        or evidence.contract_version != CONTRACT_VERSION
                        or evidence.contract_sha256 != contract
                    ):
                        continue
                    if row.sha256 == digest and (
                        row.cell_latitude,
                        row.cell_longitude,
                        row.elevation_m,
                        evidence.domain_evidence,
                    ) == (
                        run.cell_latitude,
                        run.cell_longitude,
                        run.elevation_m,
                        candidate_evidence.domain_evidence,
                    ):
                        if hasattr(row, "withdrawal"):
                            return "withdrawn_repeat"
                        transaction.on_commit(
                            partial(publish_availability, row.pk, clock=clock), robust=True
                        )
                        return "held"
                insert_run(run, candidate_evidence, clock)
        except IntegrityError as error:
            if violated_constraint(error) != RUN_UNIQUE or retries == 0:
                raise
            retries -= 1
        else:
            return "stored"
