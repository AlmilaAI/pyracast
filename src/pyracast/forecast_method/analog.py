from dataclasses import dataclass
from typing import TYPE_CHECKING

import numpy as np

from .blend import Blend
from .contract import BoolArray, FloatArray
from .levels import METER_LAG_DAYS

if TYPE_CHECKING:
    from .open_blend import World

MIN_REFERENCE_SHARE = 2.0 / 99.85
LEGACY_MIN_REFERENCE_MW = 2.0
MIN_HISTORY_HOURS = 400
MIN_LOW_SUN_HOURS = 100
NEIGHBOURS = 300
PLATEAU_SHARE = 0.98
ERROR_QUANTILES = np.round(np.arange(0.05, 0.951, 0.05), 2)
MEDIAN_INDEX = int(np.argmin(np.abs(ERROR_QUANTILES - 0.50)))


@dataclass(frozen=True)
class AnalogDay:
    p50_mw: FloatArray
    usable: BoolArray
    history_hours: int
    pooled_mw: FloatArray
    uncapped_mw: FloatArray
    corrected_substeps_mw: FloatArray
    low_sun_corrected_mw: FloatArray

    @property
    def ready(self) -> bool:
        return self.history_hours >= MIN_HISTORY_HOURS


def _corrected_substeps(power: FloatArray, clear: FloatArray, error: FloatArray) -> FloatArray:
    return power + error[..., None] * clear


def _clip_mean(power: FloatArray, cap: FloatArray) -> FloatArray:
    return np.clip(power, 0.0, cap[..., None]).mean(axis=-1)


def _invert_power(
    power: FloatArray, clear: FloatArray, cap: FloatArray, meter: FloatArray
) -> FloatArray:
    goal = np.minimum(meter, PLATEAU_SHARE * cap)
    lower = np.full_like(meter, -1.5)
    upper = np.full_like(meter, 1.5)
    for _ in range(40):
        middle = 0.5 * (lower + upper)
        below = _clip_mean(_corrected_substeps(power, clear, middle), cap) <= goal
        lower = np.where(below, middle, lower)
        upper = np.where(below, upper, middle)
    return 0.5 * (lower + upper)


def _median_error(errors: FloatArray, observed: BoolArray, ceiling: float) -> float:
    order = np.lexsort((~observed, errors))
    sorted_observed = observed[order]
    at_risk = len(errors) - np.arange(len(errors))
    survival = np.cumprod(np.where(sorted_observed, 1.0 - 1.0 / at_risk, 1.0))
    previous = np.concatenate(([1.0], survival[:-1]))
    masses = (previous - survival)[sorted_observed]
    positions = np.searchsorted(np.cumsum(masses), ERROR_QUANTILES - 1e-12, side="left")
    values = np.concatenate((errors[order][sorted_observed], [ceiling]))
    monotone = np.maximum.accumulate(values[positions])
    return float(monotone[MEDIAN_INDEX])


def _features(
    world: World, usable: BoolArray, power: FloatArray, clear: FloatArray, spread: FloatArray
) -> FloatArray:
    day = world.day_index[usable]
    daily_power = np.bincount(day, weights=power[usable], minlength=len(world.days))
    daily_clear = np.bincount(day, weights=clear[usable], minlength=len(world.days))
    return np.column_stack(
        (
            power[usable] / clear[usable],
            np.sin(np.radians(np.maximum(world.mid_elevation[usable], 0.0))),
            spread[usable] / clear[usable],
            daily_power[day] / daily_clear[day],
        )
    )


def _clear_sky_ceiling(
    world: World, history: BoolArray, clear: FloatArray, meter: FloatArray
) -> float:
    last = world.day_index[history].max()
    free = (
        history
        & (world.day_index > last - 60)
        & (clear < 0.9 * world.cap_mw)
        & (world.mid_elevation >= 10.0)
    )
    if np.count_nonzero(free) < 100:
        return 1.05
    return float(np.clip(np.quantile(meter[free] / clear[free], 0.95), 0.9, 1.3))


def _low_sun(
    world: World,
    baseline: FloatArray,
    usable: BoolArray,
    target: BoolArray,
    history: BoolArray,
    meter: FloatArray,
) -> tuple[FloatArray, FloatArray]:
    counts = np.bincount(world.day_index[history], minlength=len(world.days))
    first_supported = np.searchsorted(np.cumsum(counts), MIN_HISTORY_HOURS) + METER_LAG_DAYS
    if not np.any(
        usable
        & (world.day_index >= first_supported)
        & (world.day_index <= world.day_index[target].max(initial=-1))
    ):
        missing = np.full(np.count_nonzero(target), np.nan)
        return missing, missing.copy()

    low_sun = world.daylight & ~usable & np.isfinite(baseline)
    residual = (meter - baseline)[low_sun & np.isfinite(meter)]
    corrected = adjusted = baseline[target]
    if len(residual) >= MIN_LOW_SUN_HOURS:
        corrected = corrected + np.quantile(residual, 0.50)
        adjusted = np.clip(corrected, 0.0, world.cap_mw[target])
    return np.where(low_sun[target], adjusted, np.nan), corrected


def reference_boundary_mw(cap_mw: float) -> float:
    return cap_mw * MIN_REFERENCE_SHARE


def analog_day(
    world: World,
    blend: Blend,
    target: BoolArray,
    meter: FloatArray,
    *,
    minimum_reference_mw: float,
) -> AnalogDay:
    power = blend.power_mw.mean(axis=1)
    clear = blend.clear_mw.mean(axis=1)
    usable = (
        world.daylight & np.isfinite(power) & np.isfinite(clear) & (clear >= minimum_reference_mw)
    )
    history = usable & np.isfinite(meter)
    target_usable = usable[target]
    history_hours = int(np.count_nonzero(history))
    if history_hours < MIN_HISTORY_HOURS:
        empty = np.empty(0)
        return AnalogDay(
            np.full(len(target_usable), np.nan),
            target_usable,
            history_hours,
            empty,
            empty,
            empty,
            empty,
        )

    errors = _invert_power(
        blend.power_mw[history], blend.clear_mw[history], world.cap_mw[history], meter[history]
    )
    observed = meter[history] < PLATEAU_SHARE * world.cap_mw[history]
    features = _features(world, usable, power, clear, blend.spread_mw)
    training = features[history[usable]]
    scale = training.std(axis=0) + 1e-9
    ceiling = _clear_sky_ceiling(world, history, clear, meter)
    k = min(NEIGHBOURS, len(training) - 1)
    feature_rows = features[target[usable]]
    median = np.empty(len(feature_rows), dtype=np.float64)
    for row, feature in enumerate(feature_rows):
        distance = (((training - feature) / scale) ** 2).sum(axis=1)
        neighbours = np.argpartition(distance, k)[:k]
        top = max(ceiling - feature[0], 0.0)
        median[row] = _median_error(errors[neighbours], observed[neighbours], top)

    rows = usable & target
    baseline = np.clip(blend.power_mw, 0.0, world.cap_mw[:, None]).mean(axis=1)
    p50, low_sun_corrected = _low_sun(world, baseline, usable, target, history, meter)
    corrected = _corrected_substeps(blend.power_mw[rows], blend.clear_mw[rows], median)
    p50[target_usable] = _clip_mean(corrected, world.cap_mw[rows])
    return AnalogDay(
        p50,
        target_usable,
        history_hours,
        baseline,
        power,
        corrected,
        low_sun_corrected,
    )
