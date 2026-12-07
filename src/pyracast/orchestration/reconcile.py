from datetime import datetime

from pyracast.background.failures import PhaseOutcome
from pyracast.method_forecasts.weather_history_reconcile import reconcile_weather_history


def reconcile(now: datetime) -> PhaseOutcome:
    reconcile_weather_history(now)
    return PhaseOutcome()
