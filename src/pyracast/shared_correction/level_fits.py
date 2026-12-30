from dataclasses import dataclass

import numpy as np
import numpy.typing as npt

from pyracast.forecast_method.contract import BoolArray, FloatArray
from pyracast.forecast_method.levels import (
    GRID_STEP,
    MAX_DAILY_CHANGE,
    METER_LAG_DAYS,
    MIN_METER_DAYS,
    MIN_METER_HOURS,
    _decayed_loss,
    _eligible_day_counts,
    _grid_minima,
)
from pyracast.forecast_method.open_blend import World


def levels_tried() -> FloatArray:
    grid: FloatArray = np.round(np.arange(0.30, 1.6001, GRID_STEP), 4)
    return grid


@dataclass(frozen=True)
class LevelFits:
    """`fit_levels` of one weather model on any span of days. What a level loses on a day does not
    depend on the span, so it is computed once for all of them."""

    grid: FloatArray
    loss: FloatArray  # per day and level of the grid
    hours: npt.NDArray[np.intp]
    counted: BoolArray

    @classmethod
    def of(cls, world: World, power: FloatArray) -> LevelFits:
        grid = levels_tried()
        eligible, hours, counted = _eligible_day_counts(world, power, world.meter_mwh)
        eligible &= counted[world.day_index]
        dates, sub_steps = world.day_index[eligible], power[eligible]
        caps, observed = world.cap_mw[eligible, None], world.meter_mwh[eligible]
        loss = np.zeros((len(world.days), len(grid)), dtype=np.float64)
        for column, level in enumerate(grid):
            limited = np.minimum(sub_steps * level, caps).mean(axis=1)
            loss[:, column] = np.bincount(
                dates, weights=np.abs(limited - observed), minlength=len(world.days)
            )
        return cls(grid, loss, np.where(counted, hours, 0), counted)

    def levels(self, first: int, last: int, lag: int = METER_LAG_DAYS) -> FloatArray:
        span = slice(first, last + 1)
        enough = (np.cumsum(self.counted[span]) >= MIN_METER_DAYS) & (
            np.cumsum(self.hours[span]) >= MIN_METER_HOURS
        )
        candidate = _grid_minima(_decayed_loss(self.loss[span]), self.grid)
        levels = np.full(len(candidate), np.nan)
        current = np.nan
        for day in np.flatnonzero(enough[:-lag]):
            next_level = candidate[day]
            if np.isfinite(current):
                limit = MAX_DAILY_CHANGE * current
                next_level = current + np.clip(next_level - current, -limit, limit)
            current = next_level
            levels[day + lag] = current
        return levels
