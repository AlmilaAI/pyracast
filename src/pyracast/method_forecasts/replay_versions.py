from datetime import date
from types import MappingProxyType

from pyracast.forecast_method import candidates
from pyracast.forecast_method.contract import DayForecast
from pyracast.shared_correction.centre_version import OPEN_BLEND_V6
from pyracast.shared_correction.version import (
    OPEN_BLEND_V5,
    OPEN_BLEND_V5_SHARED,
    NewBaseDiagnostics,
    open_blend_v5,
    open_blend_v5_shared,
)

from .computed_day import ComputedDay
from .inputs import Prepared
from .issue import checked_output, compute_version, refused_by_level

# These lower the cap in a recorded partial outage; the others take the method input alone.
_NEW_BASE = MappingProxyType(
    {OPEN_BLEND_V5: open_blend_v5, OPEN_BLEND_V5_SHARED: open_blend_v5_shared}
)


def replayable_versions() -> frozenset[str]:
    others = candidates.replayable_versions().keys()
    own = {*_NEW_BASE, OPEN_BLEND_V6}
    if twice := sorted(others & own):
        raise ValueError(f"A version is listed twice: {', '.join(twice)}")
    return frozenset(others | own)


def replay_forecast(version: str, prepared: Prepared) -> tuple[ComputedDay, ...]:
    inputs = prepared.inputs
    if version == OPEN_BLEND_V6:
        return compute_version(version, prepared, _days_with_centre_runs(prepared))
    if version in _NEW_BASE:
        output = _NEW_BASE[version](prepared.record)
        return refused_by_level(checked_output(output, version, inputs.target_days))
    output = candidates.replay_forecast(version, inputs)
    return checked_output(output, version, inputs.target_days).days


def _days_with_centre_runs(prepared: Prepared) -> tuple[date, ...]:
    """The version answers for no other day; with none it names its reason."""
    days = prepared.inputs.target_days
    return tuple(day for day in days if prepared.centre(day).pins["target"]) or days


def uncorrected_hours(day: DayForecast) -> int | None:
    """Daylight hours a corrected day left as they were; None on a day without a correction."""
    known = day.diagnostics
    if isinstance(known, NewBaseDiagnostics) and known.model is not None:
        return known.uncorrected_hours
    return None


# A name in both lists is refused when the module loads, before any replay.
replayable_versions()
