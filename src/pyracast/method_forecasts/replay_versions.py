from datetime import date

from pyracast.forecast_method.contract import DayForecast
from pyracast.shared_correction.centre_version import WithheldError
from pyracast.shared_correction.version import NewBaseDiagnostics

from .calculation import Calculation
from .computed_day import ComputedDay
from .inputs import Prepared
from .issue import at_the_age_of_the_readings, compute


def replay_forecast(version: str, prepared: Prepared, day: date) -> tuple[ComputedDay, ...]:
    """As the issue recorded it; beside another version's issue, as a past day is computed."""
    recorded = prepared.recorded
    if recorded is not None and recorded.version == version:
        return compute(recorded, prepared, (day,))
    try:
        calculation = at_the_age_of_the_readings(Calculation(version), prepared, day)
        return compute(calculation, prepared, (day,))
    except WithheldError:
        return compute(Calculation(version, corrected=False), prepared, (day,))


def uncorrected_hours(day: DayForecast) -> int | None:
    """Daylight hours a corrected day left as they were; None on a day without a correction."""
    known = day.diagnostics
    if isinstance(known, NewBaseDiagnostics) and known.model is not None:
        return known.uncorrected_hours
    return None
