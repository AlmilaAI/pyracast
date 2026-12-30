from datetime import date

from pyracast.forecast_method.contract import DayForecast
from pyracast.shared_correction.centre_version import WithheldError
from pyracast.shared_correction.version import BaseDiagnostics

from .calculation import Calculation, shared_fit_applies
from .computed_day import ComputedDay
from .inputs import Prepared
from .issue import at_the_age_of_the_readings, compute


def replay_forecast(version: str, prepared: Prepared, day: date) -> ComputedDay:
    """As the issue recorded it; beside another version's issue, as a past day is computed."""
    if not shared_fit_applies(prepared.plant.layouts_by_date, day):
        return _only_day(Calculation(version, corrected=False), prepared, day)
    recorded = prepared.recorded
    if recorded is not None and recorded.version == version:
        return _only_day(recorded, prepared, day)
    try:
        calculation = at_the_age_of_the_readings(Calculation(version), prepared, day)
        return _only_day(calculation, prepared, day)
    except WithheldError:
        return _only_day(Calculation(version, corrected=False), prepared, day)


def _only_day(calculation: Calculation, prepared: Prepared, day: date) -> ComputedDay:
    (computed,) = compute(calculation, prepared, (day,))
    return computed


def uncorrected_hours(day: DayForecast) -> int | None:
    """Daylight hours a corrected day left as they were; None on a day without a correction."""
    known = day.diagnostics
    if isinstance(known, BaseDiagnostics) and known.model is not None:
        return known.uncorrected_hours
    return None
