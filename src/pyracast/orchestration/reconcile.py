import logging
from collections.abc import Callable
from datetime import datetime
from functools import partial

from pyracast.background.failures import PhaseOutcome, run_steps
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
from pyracast.plants.filed_plan import reconcile_filed_plan_availability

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
    busy = (
        admission.live_priority(now, market=False)
        if admission is not None
        else live_priority(now, market=False)
    )
    if not busy:
        prune_old_morning_opportunities(now)


def reconcile(now: datetime, *, admission: CycleAdmission | None = None) -> PhaseOutcome:
    steps: tuple[tuple[str, Callable[[], object], bool], ...] = (
        ("weather_availability", reconcile_weather_availability, False),
        ("filed_plan_availability", reconcile_filed_plan_availability, False),
        ("expired_weather_claims", sweep_expired_weather_claims, False),
        ("meter_publications", partial(reconcile_pending_meter_publications, now), True),
        ("completed_meter_jobs", partial(reconcile_completed_meter_jobs, now), True),
        ("method_facts", partial(reconcile_method_facts, now, admission=admission), True),
        ("weather_feeds", partial(reconcile_weather_feeds, now, admission=admission), False),
        ("past_days", partial(reconcile_retrospective, now, admission=admission), False),
        ("forecast_updates", partial(reconcile_forecast_updates, now, admission=admission), False),
        ("old_morning_opportunities", partial(_prune_when_quiet, now, admission), False),
    )
    run_steps(
        (
            (name, partial(_run_step, step, admission, invalidates=invalidates))
            for name, step, invalidates in steps
        ),
        logger=logger,
        phase="reconcile",
    )
    return PhaseOutcome()
