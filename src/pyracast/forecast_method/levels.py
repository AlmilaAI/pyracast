from typing import TYPE_CHECKING

import numpy as np
import numpy.typing as npt

from .contract import BoolArray, FloatArray

if TYPE_CHECKING:
    from .open_blend import World

METER_LAG_DAYS = 2
GRID_STEP = 0.0025
MIN_DAY_HOURS = 3
MIN_METER_DAYS = 7
MIN_METER_HOURS = 40
DAILY_DECAY = 0.5 ** (1.0 / 14)
MAX_DAILY_CHANGE = 0.01


def _decayed_loss(loss: FloatArray) -> FloatArray:
    totals = np.empty_like(loss)
    running = np.zeros(loss.shape[1], dtype=np.float64)
    for day, daily in enumerate(loss):
        running = DAILY_DECAY * running + daily
        totals[day] = running
    return totals


def _grid_minima(totals: FloatArray, grid: FloatArray) -> FloatArray:
    best = np.argmin(totals, axis=1)
    inner = np.clip(best, 1, len(grid) - 2)
    rows = np.arange(len(best))
    left, middle, right = totals[rows, inner - 1], totals[rows, inner], totals[rows, inner + 1]
    curve = left - 2 * middle + right
    offset = np.divide(0.5 * (left - right), curve, out=np.zeros_like(curve), where=curve > 0)
    return grid[best] + np.where(best == inner, np.clip(offset, -0.5, 0.5) * GRID_STEP, 0.0)


def _eligible_day_counts(
    world: World, power: FloatArray, meter: FloatArray
) -> tuple[BoolArray, npt.NDArray[np.intp], BoolArray]:
    eligible = (
        world.daylight
        & np.isfinite(meter)
        & np.isfinite(power).all(axis=1)
        & (power.mean(axis=1) > 0)
    )
    counts = np.bincount(world.day_index[eligible], minlength=len(world.days))
    counted = counts >= MIN_DAY_HOURS
    return eligible, counts, counted


def level_gate_counts(
    world: World, power: FloatArray, meter: FloatArray, cutoff_day_index: int
) -> tuple[int, int]:
    _, counts, counted = _eligible_day_counts(world, power, meter)
    through = max(0, cutoff_day_index + 1)
    days = counted[:through]
    return int(days.sum()), int(counts[:through][days].sum())


def fit_levels(world: World, power: FloatArray, meter: FloatArray) -> FloatArray:
    grid = np.round(np.arange(0.30, 1.6001, GRID_STEP), 4)
    eligible, counts, counted = _eligible_day_counts(world, power, meter)
    eligible &= counted[world.day_index]
    dates = world.day_index[eligible]
    sub_steps = power[eligible]
    caps = world.cap_mw[eligible, None]
    observed = meter[eligible]
    # The lab parity fixture uses a float64 level grid table.
    loss = np.zeros((len(world.days), len(grid)), dtype=np.float64)
    for column, level in enumerate(grid):
        limited = np.minimum(sub_steps * level, caps).mean(axis=1)
        loss[:, column] = np.bincount(
            dates, weights=np.abs(limited - observed), minlength=len(world.days)
        )

    enough = (np.cumsum(counted) >= MIN_METER_DAYS) & (
        np.cumsum(np.where(counted, counts, 0)) >= MIN_METER_HOURS
    )
    candidate = _grid_minima(_decayed_loss(loss), grid)
    levels = np.full(len(world.days), np.nan)
    current = np.nan
    for day in np.flatnonzero(enough[:-METER_LAG_DAYS]):
        next_level = candidate[day]
        if np.isfinite(current):
            limit = MAX_DAILY_CHANGE * current
            next_level = current + np.clip(next_level - current, -limit, limit)
        current = next_level
        levels[day + METER_LAG_DAYS] = current
    return levels
