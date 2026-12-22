import logging
from collections.abc import Callable
from datetime import datetime
from functools import partial

from django.db import OperationalError, close_old_connections, connection

from pyracast.background.failures import ItemsFailedError, PhaseOutcome, log_failure
from pyracast.metering.jobs import reconcile_completed_meter_jobs
from pyracast.metering.periods import reconcile_pending_meter_publications
from pyracast.method_forecasts.background_admission import CycleAdmission
from pyracast.method_forecasts.forecast_update_reconcile import reconcile_forecast_updates
from pyracast.method_forecasts.morning_schedule import prune_old_morning_opportunities
from pyracast.method_forecasts.operator import reconcile_method_facts
from pyracast.method_forecasts.retrospective_reconcile import reconcile_retrospective
from pyracast.method_forecasts.retrospective_throttle import live_priority
from pyracast.method_forecasts.weather_history_reconcile import (
    reconcile_weather_availability,
    reconcile_weather_feeds,
    sweep_expired_weather_claims,
)

logger = logging.getLogger(__name__)


def _run_step(
    step: Callable[[], object], admission: CycleAdmission | None, *, invalidates: bool
) -> None:
    wrote = True
    try:
        wrote = bool(step())
    finally:
        if invalidates and wrote and admission is not None:
            admission.invalidate_all()


def _prune_when_quiet(now: datetime, admission: CycleAdmission | None) -> None:
    busy = admission.live_priority(now) if admission is not None else live_priority(now)
    if not busy:
        prune_old_morning_opportunities(now)


def _database_reachable() -> bool:
    try:
        connection.ensure_connection()
    except OperationalError as error:
        log_failure(logger, "reconcile_database_unreachable", error)
        return False
    return True


def reconcile(now: datetime, *, admission: CycleAdmission | None = None) -> PhaseOutcome:
    steps: tuple[tuple[str, Callable[[], object], bool], ...] = (
        ("weather_availability", reconcile_weather_availability, False),
        ("expired_weather_claims", sweep_expired_weather_claims, False),
        ("meter_publications", partial(reconcile_pending_meter_publications, now), True),
        ("completed_meter_jobs", partial(reconcile_completed_meter_jobs, now), True),
        ("method_facts", partial(reconcile_method_facts, now, admission=admission), True),
        ("weather_feeds", partial(reconcile_weather_feeds, now, admission=admission), False),
        ("past_days", partial(reconcile_retrospective, now, admission=admission), False),
        ("forecast_updates", partial(reconcile_forecast_updates, now, admission=admission), False),
        ("old_morning_opportunities", partial(_prune_when_quiet, now, admission), False),
    )
    failed_items = 0
    unexpected: Exception | None = None
    for name, step, invalidates in steps:
        # Without a database every further step would wait for the connection timeout again.
        if unexpected is not None and not _database_reachable():
            break
        try:
            _run_step(step, admission, invalidates=invalidates)
        except ItemsFailedError as error:
            failed_items += error.count
        except Exception as error:
            log_failure(logger, "reconcile_step_failed", error, step=name)
            close_old_connections()
            if unexpected is None:
                unexpected = error
    if unexpected is not None:
        raise unexpected
    if failed_items:
        raise ItemsFailedError(failed_items)
    return PhaseOutcome()
