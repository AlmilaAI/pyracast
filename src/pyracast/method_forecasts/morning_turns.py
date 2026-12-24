"""A morning message says that work waits, not which: a queued message can be older than the
arrival of a mailed plant's weather, so the worker runs what comes first when it takes one."""

import logging
import time
from collections.abc import Callable, Iterable, Iterator
from datetime import datetime
from operator import itemgetter
from typing import Any

from django.db import close_old_connections
from django.db.models import Case, QuerySet
from django.utils import timezone

from pyracast.background.failures import log_failure
from pyracast.hosted_weather.models import MorningOpportunity
from pyracast.regions.customer_order import plant_rank

from .feed_ranks import point_rank
from .fetching import LAST_REQUEST_START
from .models import MethodSlotJob
from .morning_opportunities import deliver_morning_opportunity
from .morning_schedule import pending_morning_opportunity_ids
from .runtime import deliver_method_issue
from .scheduler import pending_method_job_ids

logger = logging.getLogger(__name__)

type Delivery = Callable[[int, float], bool]


def _run_check(opportunity_id: int, started: float) -> bool:
    return deliver_morning_opportunity(opportunity_id, started=started)


def _run_forecast(job_id: int, started: float) -> bool:
    return deliver_method_issue(job_id, started=started)


def _ranked(
    run: Delivery, ids: Iterable[int], rows: QuerySet[Any], rank: Case
) -> Iterator[tuple[int, Delivery, int]]:
    ranks = dict(rows.filter(pk__in=ids).values_list("pk", rank))
    return ((ranks[pk], run, pk) for pk in ids if pk in ranks)


def waiting_turns(now: datetime) -> list[tuple[int, Delivery, int]]:
    """Weather checks and forecasts by customer rank; within a rank the checks come first."""
    checks = MorningOpportunity.objects.all()
    return sorted(
        (
            *_ranked(_run_check, pending_morning_opportunity_ids(now), checks, point_rank(checks)),
            *_ranked(
                _run_forecast,
                pending_method_job_ids(now),
                MethodSlotJob.objects.all(),
                plant_rank("plant"),
            ),
        ),
        key=itemgetter(0),
    )


def _serve_first(started: float) -> bool:
    """Whether this message is used up; one plant's error never holds the plants after it."""
    failure: Exception | None = None
    used = False
    for _, run, pk in waiting_turns(timezone.now()):
        try:
            used = run(pk, started)
        except Exception as error:
            log_failure(logger, "morning_turn_failed", error, item=pk)
            close_old_connections()
            failure = failure or error
        if used or time.monotonic() - started >= LAST_REQUEST_START:
            used = True
            break
    if failure is not None:
        raise failure
    return used


def deliver_point_in_turn(_opportunity_id: int) -> None:
    _serve_first(time.monotonic())


def deliver_slot_in_turn(job_id: int) -> None:
    started = time.monotonic()
    # A shadow slot has no place in the morning and runs after it.
    if not _serve_first(started):
        deliver_method_issue(job_id, started=started)
