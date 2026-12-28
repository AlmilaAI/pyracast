from collections.abc import Mapping, Sequence
from copy import deepcopy
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from fractions import Fraction
from math import floor, fsum, isfinite, ulp
from typing import Any, cast

import numpy as np

from pyracast.forecast_method import quarters as quarter_math
from pyracast.forecast_method.contract import (
    BoolArray,
    DatedFacts,
    DatedLayout,
    FloatArray,
    Site,
    TimeArray,
)
from pyracast.plants.numerics import PowerInterval, forecast
from pyracast.solar import Daylight, TimeWindows

_HOUR = timedelta(hours=1)
_QUARTER = timedelta(minutes=15)


def _interval_uncovered(row: Mapping[str, Any]) -> bool:
    return row["complete"] is False and float(row["coverage_fraction"]) <= 0.0


def _hour_matches_quarters(hour: Mapping[str, Any], quarters: Sequence[Mapping[str, Any]]) -> bool:
    if hour["complete"] is True:
        return all(quarter["complete"] is True for quarter in quarters)
    return _interval_uncovered(hour) and all(_interval_uncovered(quarter) for quarter in quarters)


def copy_hourly_day_totals(
    quarter_result: dict[str, Any], hourly_result: Mapping[str, Any]
) -> None:
    hourly_rows = cast(list[Mapping[str, Any]], hourly_result["intervals"])
    quarter_rows = cast(list[Mapping[str, Any]], quarter_result["intervals"])
    if len(quarter_rows) != 4 * len(hourly_rows) or not all(
        _hour_matches_quarters(hour, quarter_rows[4 * index : 4 * (index + 1)])
        for index, hour in enumerate(hourly_rows)
    ):
        return
    if hourly_result["complete"] is True and quarter_result["complete"] is True:
        quarter_result["energy_mwh"] = hourly_result["energy_mwh"]
    quarter_result["partial_energy_mwh"] = hourly_result["partial_energy_mwh"]
    hourly_daylight = cast(Mapping[str, Any], hourly_result["daylight"])
    quarter_daylight = cast(dict[str, Any], quarter_result["daylight"])
    if hourly_daylight["complete"] is True and quarter_daylight["complete"] is True:
        quarter_daylight["energy_mwh"] = hourly_daylight["energy_mwh"]
    quarter_daylight["partial_energy_mwh"] = hourly_daylight["partial_energy_mwh"]


def _exact_ulp_allocate_capped(
    hour_energy: float, weights: FloatArray, lit: BoolArray, cap_q: FloatArray
) -> FloatArray:
    f_hour = Fraction(hour_energy)
    f_caps = [Fraction(float(c)) for c in cap_q]
    f_weights = [Fraction(float(w)) for w in weights]
    weight_sum = sum(f_weights)
    if weight_sum <= 0:
        f_weights = [Fraction(1) if c > 0 else Fraction(0) for c in f_caps]
        weight_sum = sum(f_weights)
    fixed = [c <= 0 for c in f_caps]
    targets = [Fraction(0) if fixed[i] else f_hour * f_weights[i] / weight_sum for i in range(4)]
    while any(not fixed[i] and targets[i] > f_caps[i] for i in range(4)):
        for i in range(4):
            if not fixed[i] and targets[i] > f_caps[i]:
                fixed[i] = True
                targets[i] = f_caps[i]
        free = [i for i in range(4) if not fixed[i]]
        if not free:
            break
        remaining = f_hour - sum(targets[i] for i in range(4) if fixed[i])
        free_weights = [f_weights[i] for i in free]
        if not any(free_weights):
            free_weights = [Fraction(int(bool(lit[i]))) for i in free]
            if not any(free_weights):
                free_weights = [Fraction(1) for _ in free]
        free_sum = sum(free_weights)
        for i, weight in zip(free, free_weights, strict=True):
            targets[i] = remaining * weight / free_sum

    positive_caps = [float(c) for c in cap_q if c > 0.0]
    tick = ulp(min(hour_energy, min(positive_caps, default=hour_energy)))
    f_tick = Fraction(tick)
    total_ticks = int(f_hour / f_tick)
    max_ticks = [int(c / f_tick) for c in f_caps]
    scaled = [target / f_tick for target in targets]
    counts = [min(max_ticks[i], floor(scaled[i])) for i in range(4)]
    remainders = [scaled[i] - counts[i] for i in range(4)]
    leftover = total_ticks - sum(counts)
    strict_dark = bool(lit.any()) and f_hour <= sum(f_caps[i] for i in range(4) if lit[i])
    eligible = [
        i for i in range(4) if counts[i] < max_ticks[i] and (not strict_dark or bool(lit[i]))
    ]
    eligible.sort(key=lambda i: (-remainders[i], i))
    for i in eligible[:leftover]:
        counts[i] += 1
    return np.array([float(count * f_tick) for count in counts], dtype=np.float64)


def _repair_capped_residual(
    quarters: FloatArray,
    hour_energy: float,
    fixed: BoolArray,
    lit: BoolArray,
    cap_q: FloatArray,
) -> FloatArray:
    strict_dark = bool(lit.any()) and Fraction(hour_energy) <= sum(
        Fraction(float(cap_q[i])) for i in range(4) if lit[i]
    )
    for index in np.argsort(-quarters):
        idx = int(index)
        if fixed[idx] or quarters[idx] <= 0.0 or (strict_dark and not lit[idx]):
            continue
        candidate = fsum([hour_energy, *(-float(v) for j, v in enumerate(quarters) if j != idx)])
        candidate += 0.0
        if 0.0 <= candidate <= float(cap_q[idx]):
            trial = quarters.copy()
            trial[idx] = candidate
            if fsum(trial) == hour_energy:
                return trial
    return quarters


def _normalize_capped_weights(weights: FloatArray, cap_q: FloatArray, lit: BoolArray) -> FloatArray:
    w = np.where(cap_q > 0.0, np.maximum(weights, 0.0), 0.0)
    if float(w.sum()) <= 0.0:
        w = np.where(cap_q > 0.0, lit.astype(np.float64), 0.0)
    if float(w.sum()) <= 0.0:
        w = cap_q.copy()
    return w / float(w.sum())


def _allocate_capped_quarters(
    hour_energy: float, weights: FloatArray, cap_q: FloatArray, lit: BoolArray
) -> FloatArray:
    if hour_energy <= 0.0 or (cap_sum := fsum(cap_q)) <= 0.0:
        return np.zeros(4, dtype=np.float64)
    if cap_sum < hour_energy:
        # Floating-point rounding can put hour_energy a hair above the summed quarter caps.
        cap_q = cap_q * (hour_energy / cap_sum)
        cap_sum = fsum(cap_q)
    if abs(hour_energy - cap_sum) <= 0.0:
        return cap_q.copy()

    w = _normalize_capped_weights(weights, cap_q, lit)
    quarters = (w * hour_energy).astype(np.float64, copy=True)
    fixed = cap_q <= 0.0
    quarters[fixed] = 0.0
    while bool(np.any(hit := ~fixed & (quarters > cap_q))):
        fixed |= hit
        quarters[hit] = cap_q[hit]
        free = ~fixed
        if not bool(np.any(free)):
            break
        remaining = max(
            0.0, fsum([hour_energy, *(-float(quarters[i]) for i in range(4) if fixed[i])])
        )
        if int(free.sum()) == 1:
            quarters[free] = min(remaining, float(cap_q[free][0]))
        else:
            free_w = _normalize_capped_weights(w * free, cap_q * free, lit & free)
            quarters[free] = free_w[free] * remaining
    quarters = quarters + 0.0
    if fsum(quarters) != hour_energy:
        quarters = _repair_capped_residual(quarters, hour_energy, fixed, lit, cap_q)
    if fsum(quarters) != hour_energy or not all(
        isfinite(float(v)) and 0.0 <= float(v) <= float(cap_q[i]) for i, v in enumerate(quarters)
    ):
        return _exact_ulp_allocate_capped(hour_energy, w, lit, cap_q)
    return quarters


def capped_quarter_energies(
    site: Site,
    facts: DatedFacts,
    layout: DatedLayout,
    hour_starts: TimeArray,
    hourly_energy_mwh: FloatArray,
    hourly_cap_mw: FloatArray,
    *,
    quarter_caps_mw: FloatArray | None = None,
    quarter_weights: FloatArray | None = None,
) -> FloatArray:
    """`hourly_cap_mw` lowers the export limit in constant hours; `quarter_caps_mw` and
    `quarter_weights` preserve sub-hour partial-loss boundaries."""
    n_hours = len(hour_starts)
    if n_hours == 0:
        return np.empty((0, 4), dtype=np.float64)
    split_mask = np.zeros(n_hours, dtype=np.bool_)
    if quarter_caps_mw is not None:
        split_mask |= np.ptp(quarter_caps_mw, axis=1) > 0.0
    if quarter_weights is not None:
        split_mask |= np.ptp(quarter_weights, axis=1) > 0.0

    quarters = np.empty((n_hours, 4), dtype=np.float64)
    const_mask = ~split_mask
    if bool(np.any(const_mask)):
        # Rounding can leave an hour's energy a hair above its cap.
        const_energy = hourly_energy_mwh[const_mask]
        const_caps = hourly_cap_mw[const_mask]
        limits = np.minimum(facts.export_limit_mw, np.maximum(const_caps, const_energy))
        const_starts = hour_starts[const_mask]
        const_out = np.empty((len(const_starts), 4), dtype=np.float64)
        for limit in np.unique(limits):
            hours = limits == limit
            const_out[hours] = quarter_math.quarter_energies(
                site,
                replace(facts, export_limit_mw=float(limit)),
                layout,
                const_starts[hours],
                const_energy[hours],
            )
        quarters[const_mask] = const_out

    if bool(np.any(split_mask)):
        split_indices = np.flatnonzero(split_mask)
        probe = min(1e-6, float(facts.export_limit_mw) * 0.25)
        probe_q = quarter_math.quarter_energies(
            site,
            facts,
            layout,
            hour_starts[split_indices],
            np.full(len(split_indices), probe, dtype=np.float64),
        )
        clear_weights = probe_q / probe
        for pos, idx in enumerate(split_indices):
            sky_w = clear_weights[pos]
            lit = sky_w > 0.0
            caps_mw = (
                np.minimum(facts.export_limit_mw, quarter_caps_mw[idx])
                if quarter_caps_mw is not None
                else np.full(
                    4, min(facts.export_limit_mw, float(hourly_cap_mw[idx])), dtype=np.float64
                )
            )
            rel_w = (
                quarter_weights[idx]
                if quarter_weights is not None
                else np.ones(4, dtype=np.float64)
            )
            combined = sky_w * rel_w
            if float(combined.sum()) <= 0.0:
                combined = rel_w.copy()
            quarters[idx] = _allocate_capped_quarters(
                float(hourly_energy_mwh[idx]), combined, caps_mw / 4.0, lit
            )
    return quarters


def quarter_payload(
    hourly_payload: Mapping[str, Any],
    *,
    site: Site,
    facts: DatedFacts,
    layout: DatedLayout,
    start: datetime,
    end: datetime,
    daylight: Daylight,
    energy_windows: TimeWindows,
    limit_mw: float | None,
    factor: float,
    hourly_cap_mw: FloatArray | None = None,
    quarter_caps_mw: FloatArray | None = None,
    quarter_weights: FloatArray | None = None,
) -> dict[str, object]:
    start_utc, end_utc = start.astimezone(UTC), end.astimezone(UTC)
    rows = hourly_payload["intervals"]
    if not isinstance(rows, list) or not rows:
        raise ValueError("Hourly forecast payload must carry a nonempty interval list.")

    cursor = start_utc
    hour_starts: list[datetime] = []
    complete_positions: dict[int, int] = {}
    complete_starts: list[np.datetime64] = []
    complete_energies: list[float] = []
    for index, row in enumerate(rows):
        row_start = datetime.fromisoformat(row["start"]).astimezone(UTC)
        row_end = datetime.fromisoformat(row["end"]).astimezone(UTC)
        if row_start != cursor or row_end - row_start != _HOUR:
            raise ValueError("Hourly intervals must tile the day in contiguous 1-hour steps.")
        hour_starts.append(row_start)
        if row["complete"] is True and row["energy_mwh"] is not None:
            complete_positions[index] = len(complete_starts)
            complete_starts.append(np.datetime64(row_start.replace(tzinfo=None), "s"))
            complete_energies.append(float(row["energy_mwh"]))
        cursor = row_end
    if cursor != end_utc:
        raise ValueError("Hourly intervals must cover the full local day.")

    if hourly_cap_mw is None:
        hourly_cap_mw = np.full(len(rows), facts.export_limit_mw)
    complete_indices = list(complete_positions)
    allocated = capped_quarter_energies(
        site,
        facts,
        layout,
        np.array(complete_starts, dtype="datetime64[s]"),
        np.array(complete_energies, dtype=np.float64),
        hourly_cap_mw[complete_indices],
        quarter_caps_mw=None if quarter_caps_mw is None else quarter_caps_mw[complete_indices],
        quarter_weights=None if quarter_weights is None else quarter_weights[complete_indices],
    )

    quarter_intervals: list[PowerInterval] = []
    for index, row_start in enumerate(hour_starts):
        position = complete_positions.get(index)
        for q_idx in range(4):
            q_start = row_start + q_idx * _QUARTER
            q_end = q_start + _QUARTER
            power_mw = None if position is None else float(allocated[position, q_idx]) * 4.0
            quarter_intervals.append(PowerInterval(q_start, q_end, power_mw))

    result = forecast(
        tuple(quarter_intervals),
        start=start_utc,
        end=end_utc,
        resolution_minutes=15,
        limit_mw=limit_mw,
        daylight=daylight,
        energy_windows=energy_windows,
    )
    result["factor"] = factor
    result["model_version"] = hourly_payload["model_version"]
    result["configuration"] = deepcopy(hourly_payload["configuration"])
    result["provenance"] = deepcopy(hourly_payload["provenance"])

    flags = list(cast(list[str], hourly_payload["quality_flags"]))
    if result["complete"] is False and "incomplete" not in flags:
        flags.append("incomplete")
    if "uniform_mean_proration" in flags:
        raise ValueError("Quarter forecast must not carry uniform_mean_proration.")
    result["quality_flags"] = flags

    copy_hourly_day_totals(result, hourly_payload)
    return result
