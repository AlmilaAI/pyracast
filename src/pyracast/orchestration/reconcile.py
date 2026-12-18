from datetime import datetime

from pyracast.background.failures import ItemsFailedError, PhaseOutcome
from pyracast.metering.jobs import reconcile_completed_meter_jobs
from pyracast.metering.periods import reconcile_pending_meter_publications
from pyracast.method_forecasts.morning_schedule import prune_old_morning_opportunities
from pyracast.method_forecasts.operator import reconcile_method_facts
from pyracast.method_forecasts.retrospective_reconcile import reconcile_retrospective
from pyracast.method_forecasts.retrospective_throttle import live_priority
from pyracast.method_forecasts.weather_history_reconcile import (
    reconcile_weather_availability,
    reconcile_weather_feeds,
    sweep_expired_weather_claims,
)


def reconcile(now: datetime) -> PhaseOutcome:
    reconcile_weather_availability()
    sweep_expired_weather_claims()
    failures = 0
    for step in (
        reconcile_pending_meter_publications,
        reconcile_completed_meter_jobs,
        reconcile_method_facts,
        reconcile_weather_feeds,
        reconcile_retrospective,
    ):
        try:
            step(now)
        except ItemsFailedError as error:
            failures += error.count
    if not live_priority(now):
        prune_old_morning_opportunities(now)
    if failures:
        raise ItemsFailedError(failures)
    return PhaseOutcome()
