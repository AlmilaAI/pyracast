from datetime import timedelta

import numpy as np
import pytest

from pyracast.forecast_method.contract import FloatArray
from pyracast.forecast_method.levels import fit_levels
from pyracast.forecast_method.open_blend import build_world, world_hours
from tests.support.open_blend import FIRST_DAY, sub_steps, synthetic_day_inputs


def fitted_levels(meter: FloatArray, *, power_mw: float = 10.0) -> FloatArray:
    inputs = synthetic_day_inputs(len(meter), meter)
    hours = len(world_hours(inputs))
    starts = np.arange(hours) % 24
    world = build_world(inputs, starts < 18, np.full(hours, 30.0))
    power = sub_steps(np.where(starts < 18, power_mw, 0.0))
    return fit_levels(world, power, world.meter_mwh)


def test_level_needs_seven_counted_days_and_forty_eligible_hours() -> None:
    meter = np.full((9, 24), np.nan)
    meter[:6, :7] = 8
    meter[6, :2] = 8
    meter[7:, :7] = 8

    levels = fitted_levels(meter)

    assert np.isnan(levels[:9]).all()
    assert levels[9] == pytest.approx(0.8)

    meter[:, 5:] = np.nan
    assert np.isnan(fitted_levels(meter[:8])[-1])
    assert fitted_levels(meter)[-1] == pytest.approx(0.8)


def test_level_holds_during_a_meter_gap_and_limits_daily_change() -> None:
    days_before_gap = 7
    days_after_gap = 12
    meter = np.full((days_after_gap + 15, 24), np.nan)
    meter[:days_before_gap, :8] = 7.5
    meter[days_after_gap:, :16] = 15

    levels = fitted_levels(meter)

    np.testing.assert_allclose(levels[8:14], 0.75, rtol=1e-12)
    daily_change = np.abs(np.diff(levels[8:])) / levels[8:-1]
    assert np.all(daily_change <= 0.01 + 1e-12)
    assert daily_change.max() == pytest.approx(0.01)
    assert levels[-1] > levels[13]


@pytest.mark.parametrize(("meter_mwh", "expected_level"), [(0.0, 0.3), (69.0, 1.6)])
def test_level_stays_within_grid(meter_mwh: float, expected_level: float) -> None:
    meter = np.full((7, 24), np.nan)
    meter[:, :8] = meter_mwh

    assert fitted_levels(meter)[-1] == pytest.approx(expected_level)


def test_plateau_hours_count_toward_the_level_fit() -> None:
    meter = np.full((7, 24), np.nan)
    meter[:, :8] = 70

    level = fitted_levels(meter, power_mw=60)[-1]

    assert 70 / 60 <= level <= 1.17


def test_night_missing_and_nonpositive_model_hours_do_not_fit() -> None:
    meter = np.full((7, 24), 8.0)
    inputs = synthetic_day_inputs(len(meter), meter)
    hours = len(world_hours(inputs))
    hour_of_day = np.arange(hours) % 24
    world = build_world(inputs, hour_of_day < 8, np.full(hours, 30.0))
    power = sub_steps(np.select([hour_of_day < 2, hour_of_day == 2], [10.0, np.nan]))

    day = FIRST_DAY + timedelta(days=8)
    assert np.isnan(fit_levels(world, power, world.meter_mwh)[world.days.index(day)])
# Run once beside this change.
