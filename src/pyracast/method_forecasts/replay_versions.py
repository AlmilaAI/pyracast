from pyracast.forecast_method import candidates
from pyracast.forecast_method.contract import DayForecast, MethodInput, MethodOutput
from pyracast.shared_correction.version import (
    OPEN_BLEND_V5,
    CorrectedDayDiagnostics,
    open_blend_v5,
)


def replayable_versions() -> dict[str, candidates.Version]:
    versions = candidates.replayable_versions()
    if OPEN_BLEND_V5 in versions:
        raise ValueError(f"A version is listed twice: {OPEN_BLEND_V5}")
    return {**versions, OPEN_BLEND_V5: open_blend_v5}


def replay_forecast(version: str, inputs: MethodInput) -> MethodOutput:
    run = replayable_versions().get(version)
    if run is None:
        raise ValueError(f"Unknown forecast version: {version}")
    return run(inputs)


def uncorrected_hours(day: DayForecast) -> int | None:
    """Daylight hours a corrected day left as they were; None on a day without a correction."""
    known = day.diagnostics
    if isinstance(known, CorrectedDayDiagnostics) and known.model is not None:
        return known.uncorrected_hours
    return None
