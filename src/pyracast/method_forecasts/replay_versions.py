from datetime import date
from types import MappingProxyType

from pyracast.forecast_method import candidates
from pyracast.forecast_method.contract import DayForecast
from pyracast.shared_correction.centre_version import CENTRE_VERSIONS, WithheldError
from pyracast.shared_correction.version import (
    OPEN_BLEND_V5,
    OPEN_BLEND_V5_SHARED,
    NewBaseDiagnostics,
    open_blend_v5,
    open_blend_v5_shared,
)

from .calculation import Calculation
from .computed_day import ComputedDay
from .inputs import Prepared
from .issue import at_the_age_of_the_readings, checked_output, compute, refused_by_level

# These lower the cap in a recorded partial outage; the others take the method input alone.
_NEW_BASE = MappingProxyType(
    {OPEN_BLEND_V5: open_blend_v5, OPEN_BLEND_V5_SHARED: open_blend_v5_shared}
)


def replayable_versions() -> frozenset[str]:
    others = candidates.replayable_versions().keys()
    own = {*_NEW_BASE, *CENTRE_VERSIONS}
    if twice := sorted(others & own):
        raise ValueError(f"A version is listed twice: {', '.join(twice)}")
    return frozenset(others | own)


def replay_forecast(version: str, prepared: Prepared, day: date) -> tuple[ComputedDay, ...]:
    """The versions with the weather centres' runs answer for `day` alone: each day has its own
    calculation."""
    inputs = prepared.inputs
    if version in CENTRE_VERSIONS:
        return _of_the_centres(version, prepared, day)
    if version in _NEW_BASE:
        output = _NEW_BASE[version](prepared.record)
        return refused_by_level(checked_output(output, version, inputs.target_days))
    output = candidates.replay_forecast(version, inputs)
    return checked_output(output, version, inputs.target_days).days


def _of_the_centres(version: str, prepared: Prepared, day: date) -> tuple[ComputedDay, ...]:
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


# A name in both lists is refused when the module loads, before any replay.
replayable_versions()
