import logging
from collections.abc import Callable
from datetime import datetime
from functools import partial

from django.db.models import Value

from pyracast.background.failures import PhaseOutcome, run_steps
from pyracast.metering.jobs import reconcile_completed_meter_jobs
from pyracast.metering.periods import (
    reconcile_pending_meter_publications,
    unpublished_meter_receipts,
)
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
from pyracast.plants.filed_plan import reconcile_filed_plan_availability, unpublished_filed_plans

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


def _pending_publications() -> set[str]:
    plans = unpublished_filed_plans().order_by().values_list(Value("plan"), flat=True)[:1]
    meters = unpublished_meter_receipts().order_by().values_list(Value("meter"), flat=True)[:1]
    return set(plans.union(meters, all=True))


def reconcile(now: datetime, *, admission: CycleAdmission | None = None) -> PhaseOutcome:
    # If the shared probe fails, let each publisher check its own rows independently.
    pending = {"plan", "meter"}

    def check_publications() -> None:
        nonlocal pending
        pending = _pending_publications()

    steps: tuple[tuple[str, Callable[[], object], bool], ...] = (
        ("weather_availability", reconcile_weather_availability, False),
        ("pending_publications", check_publications, False),
        (
            "filed_plan_availability",
            lambda: "plan" in pending and reconcile_filed_plan_availability(),
            False,
        ),
        ("expired_weather_claims", sweep_expired_weather_claims, False),
        (
            "meter_publications",
            lambda: "meter" in pending and reconcile_pending_meter_publications(now),
            True,
        ),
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
