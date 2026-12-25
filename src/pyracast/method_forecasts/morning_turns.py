"""A morning message says that work waits, not which: a queued message can be older than the
arrival of a mailed plant's weather, so the worker runs what comes first when it takes one."""

import logging
import time
from collections.abc import Callable, Iterable, Iterator
from datetime import datetime
from functools import partial
from operator import itemgetter
from typing import Any

from django.db import close_old_connections
from django.db.models import Case, QuerySet, When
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
from pyracast.plants.morning_work import morning_slot
from pyracast.regions.customer_order import plant_rank

from .bid_round import MailOpenCheck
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


def _run_forecast(
    job_id: int, started: float, *, regular_mail_open: MailOpenCheck | None = None
) -> bool:
    if regular_mail_open is None:
        return deliver_method_issue(job_id, started=started)
    return deliver_method_issue(job_id, started=started, regular_mail_open=regular_mail_open)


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
    band_rank: int,
    run: Delivery,
    ids: Iterable[int],
    rows: QuerySet[Any],
    rank: Case,
) -> Iterator[tuple[tuple[int, int], Delivery, int]]:
    ranks = dict(rows.filter(pk__in=ids).values_list("pk", rank))
    return (((band_rank, ranks[pk]), run, pk) for pk in ids if pk in ranks)


def _ranked_jobs(
    run: Delivery, ids: Iterable[int]
) -> Iterator[tuple[tuple[int, int], Delivery, int]]:
    """Morning forecasts run in band 0; pre-bid refreshes run in band 1 behind them."""
    rows = MethodSlotJob.objects.filter(pk__in=ids).values_list(
        "pk",
        Case(When(morning_slot(), then=0), default=1),
        plant_rank("plant"),
    )
    by_id = {pk: (band_rank, rank) for pk, band_rank, rank in rows}
    return ((by_id[pk], run, pk) for pk in ids if pk in by_id)


def waiting_turns(
    now: datetime, *, regular_mail_open: MailOpenCheck | None = None
) -> list[tuple[tuple[int, int], Delivery, int]]:
    """Morning work and forward updates by customer rank first, then pre-bid refreshes by rank."""
    checks = MorningOpportunity.objects.all()
    run_forecast: Delivery = (
        _run_forecast
        if regular_mail_open is None
        else partial(_run_forecast, regular_mail_open=regular_mail_open)
    )
    return sorted(
        (
            *_ranked(
                0, _run_check, pending_morning_opportunity_ids(now), checks, point_rank(checks)
            ),
            *_ranked_jobs(
                run_forecast,
                pending_method_job_ids(now, regular_mail_open=regular_mail_open),
            ),
            *_ranked(
                0,
                _run_update,
                _waiting_update_ids(now),
                ForecastUpdateState.objects.all(),
                plant_rank("plant"),
            ),
        ),
        key=itemgetter(0),
    )


def deliver_in_turn(_item_id: int, *, regular_mail_open: MailOpenCheck | None = None) -> None:
    """One plant's error never holds the plants after it."""
    started = time.monotonic()
    failure: Exception | None = None
    for _, run, pk in waiting_turns(timezone.now(), regular_mail_open=regular_mail_open):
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
