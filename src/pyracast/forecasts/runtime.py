import logging
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

from django.db import close_old_connections
from django.db.models import Q
from dramatiq import Actor

from pyracast.background.actor import fresh_connections
from pyracast.background.failures import PhaseOutcome, log_failure, queue_full
from pyracast.calculation import calculate
from pyracast.forecasts.jobs.collect import collect
from pyracast.forecasts.jobs.publish import PublicationHooks
from pyracast.forecasts.jobs.ready import defer_held_back_jobs, pending_job_ids
from pyracast.forecasts.models import CollectionJob
from pyracast.forecasts.scheduler import CollectionSchedulingError, enqueue_due
from pyracast.providers import adapter_for

logger = logging.getLogger(__name__)


@fresh_connections
def deliver(job_id: int, *, hooks: PublicationHooks[Any]) -> None:
    job = (
        CollectionJob.objects.select_related("binding__provider_account").filter(pk=job_id).first()
    )
    if job is None:
        return
    collect(job_id, adapter_for(job.binding), calculate, datetime.now(UTC), hooks=hooks)


def dispatch_collections(
    actor: Actor[[int], None], now: datetime, *, held_back: Callable[[datetime], Q]
) -> PhaseOutcome:
    error = ""
    try:
        enqueue_due(now)
    except CollectionSchedulingError as exc:
        error = f"collection_regions_failed:{len(exc.failed_region_ids)}"
        close_old_connections()
    except Exception as exc:
        log_failure(logger, "collection_scheduling_failed", exc)
        error = type(exc).__name__
        close_old_connections()
    held = held_back(now)
    try:
        defer_held_back_jobs(now, held)
    except Exception as exc:
        log_failure(logger, "collection_hold_failed", exc)
        error = error or type(exc).__name__
        close_old_connections()
    published = 0
    try:
        ready = [] if queue_full(actor, logger) else pending_job_ids(now, held_back=held)
        for job_id in ready:
            actor.send(job_id)
            published += 1
    except Exception as exc:
        log_failure(logger, "collection_publish_failed", exc, published=published)
        error = error or type(exc).__name__
    return PhaseOutcome(published=published, error=error)
