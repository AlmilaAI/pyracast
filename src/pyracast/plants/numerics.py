from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from itertools import pairwise
from math import isfinite

from pyracast.plants.intervals import require_forecast_interval
from pyracast.solar import Daylight, TimeWindows, daylight_energy_windows, summarize_daylight
from pyracast.stored_data import CalculationOutOfRangeError

MODEL_VERSION = "reference-power-transfer-v1"


@dataclass(frozen=True)
class PowerInterval:
    start: datetime
    end: datetime
    power_mw: float | None


def _bounds(start: datetime, end: datetime) -> tuple[datetime, datetime]:
    if start.utcoffset() is None or end.utcoffset() is None:
        raise ValueError("Interval bounds must be timezone-aware")
    start, end = start.astimezone(UTC), end.astimezone(UTC)
    if end <= start:
        raise ValueError("Interval end must follow start")
    return start, end


def _nonnegative(value: float, name: str) -> None:
    if not isfinite(value) or value < 0:
        raise ValueError(f"{name} must be finite and nonnegative")


def _finite(value: float, name: str) -> float:
    if not isfinite(value):
        raise CalculationOutOfRangeError(f"{name} must be finite")
    return value


def _validate(intervals: tuple[PowerInterval, ...]) -> tuple[PowerInterval, ...]:
    normalized = []
    for interval in intervals:
        start, end = _bounds(interval.start, interval.end)
        power = interval.power_mw
        if power is not None and not isfinite(power):
            raise CalculationOutOfRangeError("Power must be finite or missing")
        if power is not None and power < 0:
            raise ValueError("Power must be nonnegative or missing")
        normalized.append(PowerInterval(start, end, power))
    normalized.sort(key=lambda item: item.start)
    if any(a.end > b.start for a, b in pairwise(normalized)):
        raise ValueError("Power intervals must not overlap")
    return tuple(normalized)


def _pieces(
    intervals: tuple[PowerInterval, ...], start: datetime, end: datetime
) -> tuple[tuple[float, float], ...]:
    return tuple(
        (
            interval.power_mw,
            (min(end, interval.end) - max(start, interval.start)).total_seconds() / 3600,
        )
        for interval in intervals
        if interval.power_mw is not None and interval.start < end and interval.end > start
    )


def _energy(pieces: tuple[tuple[float, float], ...], cap: float | None) -> float:
    energy = sum((power if cap is None else min(cap, power)) * hours for power, hours in pieces)
    if not isfinite(energy):
        raise CalculationOutOfRangeError("Calculated energy must be finite")
    return energy


def forecast(
    intervals: tuple[PowerInterval, ...],
    *,
    start: datetime,
    end: datetime,
    resolution_minutes: int,
    limit_mw: float | None,
    daylight: Daylight | None = None,
    energy_windows: TimeWindows | None = None,
) -> dict[str, object]:
    start, end = _bounds(start, end)
    require_forecast_interval(resolution_minutes)
    if limit_mw is not None:
        _nonnegative(limit_mw, "limit_mw")
    intervals = _validate(intervals)
    records: list[dict[str, object]] = []
    prorated = False
    cursor = start
    partial = covered_hours = 0.0
    while cursor < end:
        stop = min(end, cursor + timedelta(minutes=resolution_minutes))
        pieces = _pieces(intervals, cursor, stop)
        prorated = prorated or any(
            interval.power_mw is not None
            and interval.start < stop
            and interval.end > cursor
            and (interval.start < cursor or interval.end > stop)
            for interval in intervals
        )
        hours = (stop - cursor).total_seconds() / 3600
        coverage = sum(duration for _, duration in pieces)
        energy = _energy(pieces, limit_mw)
        complete = abs(coverage - hours) < 1e-9
        records.append(
            {
                "start": cursor.isoformat(),
                "end": stop.isoformat(),
                "mean_power_mw": energy / hours if complete else None,
                "energy_mwh": energy if complete else None,
                "partial_energy_mwh": energy,
                "coverage_fraction": coverage / hours,
                "complete": complete,
            }
        )
        partial += energy
        covered_hours += coverage
        cursor = stop
    hours = (end - start).total_seconds() / 3600
    complete = abs(covered_hours - hours) < 1e-9
    _finite(partial, "Forecast total energy")
    result: dict[str, object] = {
        "start": start.isoformat(),
        "end": end.isoformat(),
        "resolution_minutes": resolution_minutes,
        "limit_mw": limit_mw,
        "factor": 1.0,
        "energy_mwh": partial if complete else None,
        "partial_energy_mwh": partial,
        "coverage_fraction": covered_hours / hours,
        "complete": complete,
        "intervals": records,
        "model_version": MODEL_VERSION,
        "quality_flags": ([] if complete else ["incomplete"])
        + (["uniform_mean_proration"] if prorated else []),
    }
    if daylight is not None:
        result["daylight"] = summarize_daylight(
            daylight,
            (
                (
                    interval.start,
                    interval.end,
                    None
                    if interval.power_mw is None
                    else interval.power_mw
                    if limit_mw is None
                    else min(limit_mw, interval.power_mw),
                )
                for interval in intervals
            ),
            start=start,
            end=end,
            energy_windows=energy_windows
            if energy_windows is not None
            else daylight_energy_windows(
                daylight, ((interval.start, interval.end) for interval in intervals)
            ),
            unit="mwh",
        )
    return result
