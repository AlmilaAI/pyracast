from fractions import Fraction
from math import floor, fsum, isfinite, ulp

import numpy as np

from . import chain, irradiance, sun
from .contract import (
    BoolArray,
    DatedFacts,
    DatedLayout,
    FloatArray,
    HourlyWeather,
    Site,
    TimeArray,
)

_SHAPE_TEMPERATURE_C = 12.0
_SHAPE_WIND_MS = 1.0
_DAYLIGHT_ELEVATION_DEG = -0.27
_QUARTER_EDGE_OFFSETS = np.arange(5) * np.timedelta64(900, "s")
_MIDPOINT_OFFSETS = (150 + 300 * np.arange(12)) * np.timedelta64(1, "s")


def _validate_inputs(
    facts: DatedFacts,
    layout: DatedLayout,
    hour_starts: TimeArray,
    hourly_energy_mwh: FloatArray,
    *,
    quarter_caps_mw: FloatArray | None = None,
    quarter_weights: FloatArray | None = None,
) -> None:
    if hour_starts.ndim != 1 or hour_starts.dtype != np.dtype("datetime64[s]"):
        raise ValueError("Hour starts must be a one-dimensional datetime64[s] array")
    if np.any(np.isnat(hour_starts)):
        raise ValueError("Hour starts must not contain NaT")
    if np.any(hour_starts[1:] <= hour_starts[:-1]):
        raise ValueError("Hour starts must be strictly increasing")
    if (
        hourly_energy_mwh.ndim != 1
        or hourly_energy_mwh.dtype != np.dtype(np.float64)
        or hourly_energy_mwh.shape != hour_starts.shape
    ):
        raise ValueError("Hourly energy must be a one-dimensional float64 array matching starts")
    if not (
        isfinite(facts.dc_mw)
        and facts.dc_mw > 0.0
        and isfinite(facts.export_limit_mw)
        and facts.export_limit_mw > 0.0
    ):
        raise ValueError("Dated facts dc_mw and export_limit_mw must be finite and positive")
    if not layout.arrays:
        raise ValueError("A layout must contain at least one array")
    if any(not (isfinite(array.dc_share) and array.dc_share > 0.0) for array in layout.arrays):
        raise ValueError("Every array dc_share must be finite and positive")
    if np.any(
        ~np.isfinite(hourly_energy_mwh)
        | (hourly_energy_mwh < 0.0)
        | (hourly_energy_mwh > facts.export_limit_mw)
    ):
        raise ValueError("Hourly energy must be finite and within [0, export limit]")
    expected = (len(hour_starts), 4)
    if quarter_caps_mw is not None and (
        quarter_caps_mw.shape != expected
        or quarter_caps_mw.dtype != np.dtype(np.float64)
        or bool(
            np.any(
                ~np.isfinite(quarter_caps_mw)
                | (quarter_caps_mw < 0.0)
                | (quarter_caps_mw > facts.export_limit_mw)
            )
        )
    ):
        raise ValueError("Quarter caps must be a finite (N, 4) float64 array within export limit")
    if quarter_weights is not None and (
        quarter_weights.shape != expected
        or quarter_weights.dtype != np.dtype(np.float64)
        or bool(np.any(~np.isfinite(quarter_weights) | (quarter_weights < 0.0)))
    ):
        raise ValueError("Quarter weights must be a finite non-negative (N, 4) float64 array")


def _clear_sky_shape(
    site: Site,
    facts: DatedFacts,
    layout: DatedLayout,
    hour_starts: TimeArray,
) -> tuple[BoolArray, FloatArray, FloatArray]:
    edges = hour_starts[:, None] + _QUARTER_EDGE_OFFSETS
    up = sun.solar_positions(site, edges, _SHAPE_TEMPERATURE_C).apparent_elevation > (
        _DAYLIGHT_ELEVATION_DEG
    )
    lit: BoolArray = up[:, :-1] | up[:, 1:]

    times = hour_starts[:, None] + _MIDPOINT_OFFSETS
    positions = sun.solar_positions(site, times, _SHAPE_TEMPERATURE_C)
    extra = irradiance.extra_radiation(times)
    sky = irradiance.clear_sky(
        positions.shape_zenith,
        sun.pressure_pa(site.altitude_m),
        site.altitude_m,
        chain.LINKE_TURBIDITY,
        extra,
    )
    zeros = np.zeros(len(hour_starts), dtype=np.float64)
    weather = HourlyWeather(
        hour_starts,
        zeros,
        zeros,
        zeros,
        zeros + _SHAPE_TEMPERATURE_C,
        zeros + _SHAPE_WIND_MS,
    )
    raw = np.zeros(times.shape, dtype=np.float64)
    for array in layout.arrays:
        plane = irradiance.mount_plane(array.mount, positions.apparent_zenith, positions.azimuth)
        light = irradiance.effective_irradiance(plane, sky, extra)
        cell = chain.cell_temperature(weather, light, array.u_c, array.u_v)
        raw += (
            facts.dc_mw
            * array.dc_share
            * light
            / 1000.0
            * np.maximum(1.0 + array.gamma_pdc * (cell - 25.0), 0.0)
        )
    active = (positions.apparent_elevation > _DAYLIGHT_ELEVATION_DEG) & lit.repeat(3, axis=1)
    return lit, np.where(active, raw, 0.0), np.where(active, sky.ghi, 0.0)


def _normalize_weights(power: FloatArray, ghi: FloatArray, lit: BoolArray) -> FloatArray:
    weights: FloatArray = power.reshape(-1, 4, 3).sum(axis=2) * lit
    no_power = weights.sum(axis=1) <= 0.0
    weights[no_power] = ghi[no_power].reshape(-1, 4, 3).sum(axis=2) * lit[no_power]
    no_light = weights.sum(axis=1) <= 0.0
    weights[no_light] = lit[no_light]
    weights[~lit.any(axis=1)] = 1.0
    normalized: FloatArray = weights / weights.sum(axis=1, keepdims=True)
    return normalized


def _four(value: float | FloatArray) -> FloatArray:
    return np.broadcast_to(np.asarray(value, dtype=np.float64), (4,))


def _apply_quarter_weights(
    sky_weights: FloatArray, quarter_weights: FloatArray, lit: BoolArray
) -> FloatArray:
    combined: FloatArray = sky_weights * quarter_weights
    zero_combined = combined.sum(axis=1) <= 0.0
    combined[zero_combined] = lit[zero_combined]
    zero_lit = combined.sum(axis=1) <= 0.0
    combined[zero_lit] = quarter_weights[zero_lit]
    zero_part = combined.sum(axis=1) <= 0.0
    combined[zero_part] = 1.0
    normalized: FloatArray = combined / combined.sum(axis=1, keepdims=True)
    return normalized


def _strict_dark(hour_energy: float, lit: BoolArray, cap_q: FloatArray) -> bool:
    return bool(lit.any()) and Fraction(hour_energy) <= sum(
        (Fraction(float(cap_q[i])) for i in range(4) if lit[i]), Fraction(0)
    )


def _quarter_violation(
    values: FloatArray,
    hour_energy: float,
    lit: BoolArray,
    cap: float | FloatArray,
    cap_q: float | FloatArray,
) -> str | None:
    caps, q_caps = _four(cap), _four(cap_q)
    if not all(
        isfinite(float(v))
        and 0.0 <= float(v) <= float(q_caps[i])
        and 4.0 * float(v) <= float(caps[i])
        for i, v in enumerate(values)
    ):
        return "Quarter energies violate finiteness or capacity bounds"
    if fsum(values) != hour_energy:
        return "Quarter energies do not sum exactly to hourly energy"
    if _strict_dark(hour_energy, lit, q_caps) and any(
        float(values[index]) > 0.0 for index in range(4) if not lit[index]
    ):
        return "Dark quarter carries energy when lit quarters can hold the hour"
    return None


def _verify_hour_quarters(
    values: FloatArray,
    hour_energy: float,
    lit: BoolArray,
    cap: float | FloatArray,
    cap_q: float | FloatArray,
) -> None:
    reason = _quarter_violation(values, hour_energy, lit, cap, cap_q)
    if reason is not None:
        raise ValueError(reason)


def _repair_residual(
    values: FloatArray,
    hour_energy: float,
    fixed: BoolArray,
    lit: BoolArray,
    cap: float | FloatArray,
    cap_q: float | FloatArray,
    *,
    strict_dark: bool,
) -> FloatArray:
    caps, q_caps = _four(cap), _four(cap_q)
    for index in np.argsort(-values):
        idx = int(index)
        if fixed[idx] or values[idx] <= 0.0 or (strict_dark and not lit[idx]):
            continue
        candidate = fsum([hour_energy, *(-float(v) for j, v in enumerate(values) if j != idx)])
        candidate += 0.0
        if 0.0 <= candidate <= float(q_caps[idx]) and 4.0 * candidate <= float(caps[idx]):
            trial = values.copy()
            trial[idx] = candidate
            if fsum(trial) == hour_energy:
                return trial
    return values


def _exact_ulp_allocate(
    hour_energy: float, weights: FloatArray, lit: BoolArray, cap_q: float | FloatArray
) -> FloatArray:
    q_caps = _four(cap_q)
    f_hour = Fraction(hour_energy)
    f_caps = [Fraction(float(c)) for c in q_caps]
    fixed = [c <= 0 for c in f_caps]
    f_weights = [Fraction(0) if fixed[i] else Fraction(float(weights[i])) for i in range(4)]
    weight_sum = sum(f_weights)
    if weight_sum <= 0:
        f_weights = [Fraction(int(bool(lit[i]) and not fixed[i])) for i in range(4)]
        weight_sum = sum(f_weights)
    if weight_sum <= 0:
        f_weights = [Fraction(0 if fixed[i] else 1) for i in range(4)]
        weight_sum = sum(f_weights)
    targets = [Fraction(0) if fixed[i] else f_hour * f_weights[i] / weight_sum for i in range(4)]
    while any(not fixed[i] and targets[i] > f_caps[i] for i in range(4)):
        for i in range(4):
            if not fixed[i] and targets[i] > f_caps[i]:
                fixed[i] = True
                targets[i] = f_caps[i]
        free = [i for i in range(4) if not fixed[i]]
        remaining = f_hour - sum((targets[i] for i in range(4) if fixed[i]), Fraction(0))
        free_weights = [f_weights[i] for i in free]
        if not any(free_weights):
            free_weights = [Fraction(int(bool(lit[i]))) for i in free]
            if not any(free_weights):
                free_weights = [Fraction(1) for _ in free]
        free_sum = sum(free_weights)
        for i, weight in zip(free, free_weights, strict=True):
            targets[i] = remaining * weight / free_sum

    min_cap = min(float(c) for c in q_caps if float(c) > 0.0)
    tick = ulp(min(hour_energy, min_cap))
    f_tick = Fraction(tick)
    total_ticks = int(f_hour / f_tick)
    max_ticks = [int(c / f_tick) for c in f_caps]
    scaled = [target / f_tick for target in targets]
    counts = [min(max_ticks[i], floor(scaled[i])) for i in range(4)]
    remainders = [scaled[i] - counts[i] for i in range(4)]
    leftover = total_ticks - sum(counts)
    strict_dark = _strict_dark(hour_energy, lit, q_caps)
    eligible = [
        i for i in range(4) if counts[i] < max_ticks[i] and (not strict_dark or bool(lit[i]))
    ]
    eligible.sort(key=lambda i: (-remainders[i], i))
    for i in eligible[:leftover]:
        counts[i] += 1
    return np.array([float(count * f_tick) for count in counts], dtype=np.float64)


def _allocate_hour(
    hour_energy: float, weights: FloatArray, lit: BoolArray, cap: float | FloatArray
) -> FloatArray:
    caps = _four(cap)
    cap_q = caps / 4.0
    cap_sum = fsum(cap_q)
    if hour_energy <= 0.0 or cap_sum <= 0.0:
        return np.zeros(4, dtype=np.float64)
    if hour_energy == cap_sum:
        return cap_q.copy()

    fixed = cap_q <= 0.0
    active_weights = weights
    if bool(fixed.any()):
        masked = np.where(fixed, 0.0, weights)
        total_w = float(masked.sum())
        if total_w <= 0.0:
            masked = np.where(fixed, 0.0, lit.astype(np.float64))
            total_w = float(masked.sum())
        if total_w <= 0.0:
            masked = (~fixed).astype(np.float64)
            total_w = float(masked.sum())
        active_weights = masked / total_w
    initial: FloatArray = (active_weights * hour_energy).astype(np.float64, copy=True)
    quarters = initial.copy()
    while bool(np.any(~fixed & (quarters > cap_q))):
        hit = ~fixed & (quarters > cap_q)
        fixed |= hit
        quarters[hit] = cap_q[hit]
        free = ~fixed
        remaining = max(0.0, fsum([hour_energy, *(-float(cap_q[i]) for i in range(4) if fixed[i])]))
        if int(free.sum()) == 1:
            quarters[free] = remaining
        else:
            free_weights = initial[free]
            if not np.any(free_weights):
                free_weights = lit[free].astype(np.float64)
                if not np.any(free_weights):
                    free_weights = np.ones(int(free.sum()), dtype=np.float64)
            quarters[free] = free_weights * (remaining / float(free_weights.sum()))
    quarters = quarters + 0.0
    strict_dark = _strict_dark(hour_energy, lit, cap_q)
    if bool(fixed.any()) or fsum(quarters) != hour_energy:
        quarters = _repair_residual(
            quarters, hour_energy, fixed, lit, caps, cap_q, strict_dark=strict_dark
        )
    if _quarter_violation(quarters, hour_energy, lit, caps, cap_q) is not None:
        quarters = _exact_ulp_allocate(hour_energy, active_weights, lit, cap_q)
    _verify_hour_quarters(quarters, hour_energy, lit, caps, cap_q)
    return quarters


def quarter_energies(
    site: Site,
    facts: DatedFacts,
    layout: DatedLayout,
    hour_starts: TimeArray,
    hourly_energy_mwh: FloatArray,
    *,
    quarter_caps_mw: FloatArray | None = None,
    quarter_weights: FloatArray | None = None,
) -> FloatArray:
    _validate_inputs(
        facts,
        layout,
        hour_starts,
        hourly_energy_mwh,
        quarter_caps_mw=quarter_caps_mw,
        quarter_weights=quarter_weights,
    )
    if len(hour_starts) == 0:
        return np.empty((0, 4), dtype=np.float64)

    lit, raw_active, ghi_active = _clear_sky_shape(site, facts, layout, hour_starts)
    weights = _normalize_weights(raw_active, ghi_active, lit)
    if quarter_weights is not None:
        weights = _apply_quarter_weights(weights, quarter_weights, lit)
    cap = float(facts.export_limit_mw)
    result = np.empty((len(hour_starts), 4), dtype=np.float64)
    for index in range(len(hour_starts)):
        hour_cap: float | FloatArray = cap if quarter_caps_mw is None else quarter_caps_mw[index]
        result[index] = _allocate_hour(
            float(hourly_energy_mwh[index]), weights[index], lit[index], hour_cap
        )
    return result
