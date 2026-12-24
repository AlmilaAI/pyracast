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

from pyracast.background.deadlines import PUBLISH_BATCH
from pyracast.background.failures import log_failure
from pyracast.hosted_weather.models import MorningOpportunity
from pyracast.plants.models import (
    ForecastUpdateLane,
    ForecastUpdateState,
    ForecastUpdateStatus,
    eligible_update_plant,
)
from pyracast.regions.customer_order import plant_rank

from .feed_ranks import point_rank
from .fetching import LAST_REQUEST_START
from .forecast_update_runtime import deliver_forecast_update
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


def _run_update(state_id: int, _started: float) -> bool:
    """An update has a message of its own, so the one that runs it early still owes its turn."""
    deliver_forecast_update(state_id, lane=ForecastUpdateLane.FORWARD)
    return False


def _waiting_update_ids(now: datetime) -> list[int]:
    """Those already sent count too: their messages stand behind every morning message."""
    waiting = ForecastUpdateState.objects.filter(
        eligible_update_plant("plant__"),
        plant__region__tenant__is_internal=False,
        lane=ForecastUpdateLane.FORWARD,
        status__in=(ForecastUpdateStatus.PENDING, ForecastUpdateStatus.RETRY),
        available_at__lte=now,
    )
    return list(
        waiting.order_by(
            plant_rank("plant"), "priority_band", "-focus_date", "due_since", "pk"
        ).values_list("pk", flat=True)[:PUBLISH_BATCH]
    )


def _ranked(
    run: Delivery, ids: Iterable[int], rows: QuerySet[Any], rank: Case
) -> Iterator[tuple[int, Delivery, int]]:
    ranks = dict(rows.filter(pk__in=ids).values_list("pk", rank))
    return ((ranks[pk], run, pk) for pk in ids if pk in ranks)


def waiting_turns(now: datetime) -> list[tuple[int, Delivery, int]]:
    """By customer rank; within a rank weather checks, then forecasts, then forward updates."""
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
            *_ranked(
                _run_update,
                _waiting_update_ids(now),
                ForecastUpdateState.objects.all(),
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
