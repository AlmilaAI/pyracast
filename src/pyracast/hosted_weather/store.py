from collections.abc import Callable
from datetime import datetime
from functools import partial
from typing import Literal

from django.db import IntegrityError, transaction
from django.utils import timezone

from pyracast.db import violated_constraint
from pyracast.openmeteo.series import ModelSeries, Point

from .contracts import CONTRACT_VERSION, contract_sha256, evidence_values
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
    )
    if item.run_time is not None:
        latest = (
            physical.order_by("-version")
            .values_list("version", "evidence__contract_version", "evidence__contract_sha256")
            .first()
        )
        if latest and latest[0] >= version:
            if latest[1:] == (CONTRACT_VERSION, contract):
                return "held"
            version = latest[0] + 1
    retries = 3
    while True:
        try:
            with transaction.atomic():
                run = HostedRun.objects.create(**values, sha256=digest, version=version)
                HostedRunEvidence.objects.create(
                    run=run, **evidence_values(run, received_at=series.requests[0].received_at)
                )
                transaction.on_commit(
                    partial(publish_availability, run.pk, clock=clock), robust=True
                )
        except IntegrityError as error:
            if violated_constraint(error) != RUN_UNIQUE or retries == 0:
                raise
            if physical.filter(
                version__gte=version,
                evidence__contract_version=CONTRACT_VERSION,
                evidence__contract_sha256=contract,
            ).exists():
                return "held"
            if item.run_time is None:
                return "slot_blocked"
            retries -= 1
            version = physical.order_by("-version").values_list("version", flat=True)[0] + 1
        else:
            return "stored"
