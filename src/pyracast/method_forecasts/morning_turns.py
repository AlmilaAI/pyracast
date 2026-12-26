"""A morning message says that work waits, not which: a queued message can be older than the
arrival of a mailed plant's weather, so the worker runs what comes first when it takes one."""

import logging
import time
from collections.abc import Callable, Iterable, Iterator
from datetime import datetime
from operator import itemgetter
from typing import Any

from django.db import close_old_connections
from django.db.models import Case, Q, QuerySet, When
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
from pyracast.plants.present_version import at_the_morning
from pyracast.regions.customer_order import CustomerRank, plant_rank
from pyracast.update_clock import morning_of

from .feed_ranks import point_rank
from .fetching import LAST_REQUEST_START
from .forecast_update_runtime import deliver_forecast_update
from .models import MethodSlotJob
from .morning_opportunities import deliver_morning_opportunity
from .morning_schedule import pending_morning_opportunity_ids
from .refresh_reads import bid_round_pending_plant_ids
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
        Q(
            status__in=(ForecastUpdateStatus.PENDING, ForecastUpdateStatus.RETRY),
            available_at__lte=now,
        )
        | Q(status=ForecastUpdateStatus.RUNNING, lease_expires_at__lte=now),
        plant__region__tenant__is_internal=False,
        lane=ForecastUpdateLane.FORWARD,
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
    """By customer rank (weather, morning forecasts, outage updates); pre-bid refreshes follow
    every morning and outage update, and ordinary refreshes follow pre-bid refreshes."""
    checks = MorningOpportunity.objects.all()
    pre_bid_plants = bid_round_pending_plant_ids(morning_of(now), now)
    slot_rank = plant_rank("plant")
    job_rank = Case(
        When(at_the_morning("slot_at"), then=slot_rank),
        When(plant_id__in=pre_bid_plants, then=slot_rank + len(CustomerRank)),
        default=slot_rank + 2 * len(CustomerRank),
    )
    return sorted(
        (
            *_ranked(_run_check, pending_morning_opportunity_ids(now), checks, point_rank(checks)),
            *_ranked(
                _run_forecast,
                pending_method_job_ids(now, pre_bid_plants),
                MethodSlotJob.objects.all(),
                job_rank,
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


def deliver_in_turn(_item_id: int) -> None:
    """One plant's error never holds the plants after it."""
    started = time.monotonic()
    failure: Exception | None = None
    for _, run, pk in waiting_turns(timezone.now()):
        used = False
        try:
            used = run(pk, started)
        except Exception as error:
            log_failure(logger, "morning_turn_failed", error, item=pk)
            close_old_connections()
            failure = failure or error
        if used or time.monotonic() - started >= LAST_REQUEST_START:
            break
    if failure is not None:
        raise failure
