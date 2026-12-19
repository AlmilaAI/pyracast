from collections.abc import Callable
from datetime import datetime
from functools import partial

from pyracast.background.failures import ItemsFailedError, PhaseOutcome
from pyracast.metering.jobs import reconcile_completed_meter_jobs
from pyracast.metering.periods import reconcile_pending_meter_publications
from pyracast.method_forecasts.background_admission import CycleAdmission
from pyracast.method_forecasts.morning_schedule import prune_old_morning_opportunities
from pyracast.method_forecasts.operator import reconcile_method_facts
from pyracast.method_forecasts.retrospective_reconcile import reconcile_retrospective
from pyracast.method_forecasts.retrospective_throttle import live_priority
from pyracast.method_forecasts.weather_history_reconcile import (
    reconcile_weather_availability,
    reconcile_weather_feeds,
    sweep_expired_weather_claims,
)


def _run_invalidating(
    step: Callable[[], object],
    admission: CycleAdmission | None,
) -> int:
    wrote = True
    try:
        wrote = bool(step())
    except ItemsFailedError as error:
        return error.count
    finally:
        if wrote and admission is not None:
            admission.invalidate_all()
    return 0


def reconcile(now: datetime, *, admission: CycleAdmission | None = None) -> PhaseOutcome:
    reconcile_weather_availability()
    sweep_expired_weather_claims()
    failures = 0
    for invalidating in (
        partial(reconcile_pending_meter_publications, now),
        partial(reconcile_completed_meter_jobs, now),
        partial(reconcile_method_facts, now)
        if admission is None
        else partial(reconcile_method_facts, now, admission=admission),
    ):
        failures += _run_invalidating(invalidating, admission)
    for planning in (
        partial(reconcile_weather_feeds, now)
        if admission is None
        else partial(reconcile_weather_feeds, now, admission=admission),
        partial(reconcile_retrospective, now)
        if admission is None
        else partial(reconcile_retrospective, now, admission=admission),
    ):
        try:
            planning()
        except ItemsFailedError as error:
            failures += error.count
    has_live_priority = (
        admission.live_priority(now) if admission is not None else live_priority(now)
    )
    if not has_live_priority:
        prune_old_morning_opportunities(now)
    if failures:
        raise ItemsFailedError(failures)
    return PhaseOutcome()
