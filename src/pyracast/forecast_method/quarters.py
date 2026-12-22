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


def _strict_dark(hour_energy: float, lit: BoolArray, cap_q: float) -> bool:
    return bool(lit.any()) and Fraction(hour_energy) <= int(lit.sum()) * Fraction(cap_q)


def _quarter_violation(
    values: FloatArray, hour_energy: float, lit: BoolArray, cap: float, cap_q: float
) -> str | None:
    if not all(
        isfinite(float(v)) and 0.0 <= float(v) <= cap_q and 4.0 * float(v) <= cap for v in values
    ):
        return "Quarter energies violate finiteness or capacity bounds"
    if fsum(values) != hour_energy:
        return "Quarter energies do not sum exactly to hourly energy"
    if _strict_dark(hour_energy, lit, cap_q) and any(
        float(values[index]) > 0.0 for index in range(4) if not lit[index]
    ):
        return "Dark quarter carries energy when lit quarters can hold the hour"
    return None


def _verify_hour_quarters(
    values: FloatArray, hour_energy: float, lit: BoolArray, cap: float, cap_q: float
) -> None:
    reason = _quarter_violation(values, hour_energy, lit, cap, cap_q)
    if reason is not None:
        raise ValueError(reason)


def _repair_residual(
    values: FloatArray,
    hour_energy: float,
    fixed: BoolArray,
    lit: BoolArray,
    cap: float,
    cap_q: float,
    *,
    strict_dark: bool,
) -> FloatArray:
    for index in np.argsort(-values):
        idx = int(index)
        if fixed[idx] or values[idx] <= 0.0 or (strict_dark and not lit[idx]):
            continue
        candidate = fsum([hour_energy, *(-float(v) for j, v in enumerate(values) if j != idx)])
        candidate += 0.0
        if 0.0 <= candidate <= cap_q and 4.0 * candidate <= cap:
            trial = values.copy()
            trial[idx] = candidate
            if fsum(trial) == hour_energy:
                return trial
    return values


def _exact_ulp_allocate(
    hour_energy: float, weights: FloatArray, lit: BoolArray, cap_q: float
) -> FloatArray:
    f_hour = Fraction(hour_energy)
    f_cap_q = Fraction(cap_q)
    f_weights = [Fraction(float(value)) for value in weights]
    weight_sum = sum(f_weights)
    fixed = [False, False, False, False]
    targets = [f_hour * weight / weight_sum for weight in f_weights]
    while any(targets[i] > f_cap_q for i in range(4)):
        for i in range(4):
            if targets[i] > f_cap_q:
                fixed[i] = True
                targets[i] = f_cap_q
        free = [i for i in range(4) if not fixed[i]]
        remaining = f_hour - f_cap_q * sum(fixed)
        free_weights = [f_weights[i] for i in free]
        if not any(free_weights):
            free_weights = [Fraction(int(bool(lit[i]))) for i in free]
            if not any(free_weights):
                free_weights = [Fraction(1) for _ in free]
        free_sum = sum(free_weights)
        for i, weight in zip(free, free_weights, strict=True):
            targets[i] = remaining * weight / free_sum

    tick = ulp(min(hour_energy, cap_q))
    f_tick = Fraction(tick)
    total_ticks = int(f_hour / f_tick)
    max_ticks = int(f_cap_q / f_tick)
    scaled = [target / f_tick for target in targets]
    counts = [floor(value) for value in scaled]
    remainders = [value - count for value, count in zip(scaled, counts, strict=True)]
    leftover = total_ticks - sum(counts)
    strict_dark = bool(lit.any()) and f_hour <= int(lit.sum()) * f_cap_q
    eligible = [i for i in range(4) if counts[i] < max_ticks and (not strict_dark or bool(lit[i]))]
    eligible.sort(key=lambda i: (-remainders[i], i))
    for i in eligible[:leftover]:
        counts[i] += 1
    return np.array([float(count * f_tick) for count in counts], dtype=np.float64)


def _allocate_hour(
    hour_energy: float, weights: FloatArray, lit: BoolArray, cap: float
) -> FloatArray:
    cap_q = cap / 4.0
    if hour_energy <= 0.0:
        return np.zeros(4, dtype=np.float64)
    if hour_energy == cap:
        return np.full(4, cap_q, dtype=np.float64)

    initial: FloatArray = (weights * hour_energy).astype(np.float64, copy=True)
    quarters = initial.copy()
    fixed = np.zeros(4, dtype=np.bool_)
    while bool(np.any(quarters > cap_q)):
        fixed |= quarters > cap_q
        quarters[fixed] = cap_q
        free = ~fixed
        remaining = max(0.0, fsum([hour_energy, *(-cap_q for _ in range(int(fixed.sum())))]))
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
            quarters, hour_energy, fixed, lit, cap, cap_q, strict_dark=strict_dark
        )
    if _quarter_violation(quarters, hour_energy, lit, cap, cap_q) is not None:
        quarters = _exact_ulp_allocate(hour_energy, weights, lit, cap_q)
    _verify_hour_quarters(quarters, hour_energy, lit, cap, cap_q)
    return quarters


def quarter_energies(
    site: Site,
    facts: DatedFacts,
    layout: DatedLayout,
    hour_starts: TimeArray,
    hourly_energy_mwh: FloatArray,
    hourly_cap_mw: FloatArray | None = None,
) -> FloatArray:
    """`hourly_cap_mw` lowers the export limit in the hours it is below it."""
    _validate_inputs(facts, layout, hour_starts, hourly_energy_mwh)
    limit = float(facts.export_limit_mw)
    caps = np.full(len(hour_starts), limit)
    if hourly_cap_mw is not None:
        # Rounding can leave an hour's energy a hair above its cap.
        caps = np.minimum(limit, np.maximum(hourly_cap_mw, hourly_energy_mwh))
    if len(hour_starts) == 0:
        return np.empty((0, 4), dtype=np.float64)

    lit, raw_active, ghi_active = _clear_sky_shape(site, facts, layout, hour_starts)
    weights = _normalize_weights(raw_active, ghi_active, lit)
    result = np.empty((len(hour_starts), 4), dtype=np.float64)
    for index in range(len(hour_starts)):
        result[index] = _allocate_hour(
            float(hourly_energy_mwh[index]), weights[index], lit[index], float(caps[index])
        )
    return result
