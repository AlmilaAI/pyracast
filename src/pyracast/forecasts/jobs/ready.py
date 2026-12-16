from datetime import datetime

from django.db.models import F, Q, QuerySet

from pyracast.accounts.fairness import preferred
from pyracast.background.lease import claimable
from pyracast.collection_window import INTRADAY_HISTORY_WINDOW
from pyracast.forecasts.models import (
    CollectionEndpoint,
    CollectionJob,
    CollectionJobError,
    CollectionJobStatus,
)
from pyracast.regions.models import active_region

WAITING = (CollectionJobStatus.PENDING, CollectionJobStatus.RETRY)


def cleared_cooldown() -> Q:
    """A throttled retry whose account delay was cleared: it is ready before its available_at."""
    return Q(
        status=CollectionJobStatus.RETRY,
        last_error=CollectionJobError.PROVIDER_THROTTLED,
        binding__provider_account__request_blocked_until__isnull=True,
    )


def ready_jobs(now: datetime) -> QuerySet[CollectionJob]:
    return CollectionJob.objects.filter(
        active_region("binding__region__"),
        Q(available_at__lte=now) | cleared_cooldown(),
        Q(status__in=WAITING) | claimable(CollectionJobStatus.RUNNING, now),
    )


def slot_bound_jobs() -> Q:
    return Q(endpoint=CollectionEndpoint.FORECASTS) | Q(
        endpoint=CollectionEndpoint.ESTIMATED_ACTUALS,
        retry_until=F("scheduled_for") + INTRADAY_HISTORY_WINDOW,
    )


def defer_held_back_jobs(now: datetime, held_back: Q) -> int:
    # A held job is due from the last cycle that held it, so overdue checks time it from release.
    # The guards stay outside the subquery so Read Committed re-checks them on a claimed row.
    held = CollectionJob.objects.filter(held_back, status__in=WAITING, available_at__lt=now)
    return CollectionJob.objects.filter(
        pk__in=held.values("pk"), status__in=WAITING, available_at__lt=now
    ).update(available_at=now)


def pending_job_ids(now: datetime, limit: int = 100, *, held_back: Q | None = None) -> list[int]:
    ready = ready_jobs(now)
    if held_back is not None:
        ready = ready.exclude(held_back)
    ready = preferred(ready, "binding__region__tenant__is_internal")
    return list(ready.order_by("available_at", "pk").values_list("pk", flat=True)[:limit])
