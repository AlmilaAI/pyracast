from collections.abc import Callable
from datetime import datetime
from functools import partial
from typing import Literal

from django.db import IntegrityError, transaction
from django.db.models import Max, Q
from django.utils import timezone

from pyracast.db import violated_constraint
from pyracast.openmeteo.series import ModelSeries, Point

from .contracts import CONTRACT_VERSION, contract_sha256, evidence_values
from .grid_changes import lock_grid_series, record_grid_changes_for_run
from .models import RUN_UNIQUE, HostedRun, HostedRunAvailability, HostedRunEvidence
from .plan import HistoryItem
from .rows import SeriesMismatchError as SeriesMismatch
from .rows import row_sha256, row_values

__all__ = ["SeriesMismatch", "store_series"]

type Clock = Callable[[], datetime]


def _publish(run_id: int | None, clock: Clock | None, limit: int) -> int:
    # An outer transaction could see evidence it hasn't committed yet.
    if not transaction.get_autocommit():
        return 0
    pending = HostedRunEvidence.objects.filter(run__availability__isnull=True)
    if run_id is not None:
        pending = pending.filter(run_id=run_id)
    rows = list(
        pending.order_by("run_id").values_list("run_id", "received_at", "run__fetched_at")[:limit]
    )
    if not rows:
        return 0
    sampled = (clock or timezone.now)()
    HostedRunAvailability.objects.bulk_create(
        [
            HostedRunAvailability(run_id=pk, available_at=max(sampled, received or fetched))
            for pk, received, fetched in rows
        ],
        ignore_conflicts=True,
    )
    return len(rows)


def publish_availability(run_id: int, *, clock: Clock | None = None) -> bool:
    return bool(_publish(run_id, clock, 1))


def reconcile_pending_availability(*, clock: Clock | None = None, limit: int = 200) -> int:
    return _publish(None, clock, limit)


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
