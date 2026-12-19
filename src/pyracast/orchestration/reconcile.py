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


def _run_step(
    step: Callable[[], object],
    admission: CycleAdmission | None,
    *,
    invalidates: bool,
) -> int:
    wrote = True
    try:
        wrote = bool(step())
    except ItemsFailedError as error:
        return error.count
    finally:
        if invalidates and wrote and admission is not None:
            admission.invalidate_all()
    return 0


def reconcile(now: datetime, *, admission: CycleAdmission | None = None) -> PhaseOutcome:
    reconcile_weather_availability()
    sweep_expired_weather_claims()
    failures = 0
    steps: tuple[tuple[Callable[[], object], bool], ...] = (
        (partial(reconcile_pending_meter_publications, now), True),
        (partial(reconcile_completed_meter_jobs, now), True),
        (
            partial(reconcile_method_facts, now)
            if admission is None
            else partial(reconcile_method_facts, now, admission=admission),
            True,
        ),
        (
            partial(reconcile_weather_feeds, now)
            if admission is None
            else partial(reconcile_weather_feeds, now, admission=admission),
            False,
        ),
        (
            partial(reconcile_retrospective, now)
            if admission is None
            else partial(reconcile_retrospective, now, admission=admission),
            False,
        ),
    )
    for step, invalidates in steps:
        failures += _run_step(step, admission, invalidates=invalidates)
    has_live_priority = (
        admission.live_priority(now) if admission is not None else live_priority(now)
    )
    if not has_live_priority:
        prune_old_morning_opportunities(now)
    if failures:
        raise ItemsFailedError(failures)
    return PhaseOutcome()
