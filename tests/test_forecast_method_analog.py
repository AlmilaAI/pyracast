from dataclasses import replace

import numpy as np
import pytest

from pyracast.forecast_method import open_blend
from pyracast.forecast_method.analog import LEGACY_MIN_REFERENCE_MW, analog_day
from pyracast.forecast_method.blend import Blend
from pyracast.forecast_method.contract import BoolArray, ChainMatrices, Member
from pyracast.forecast_method.open_blend import World, build_world, issue_day, world_hours
from tests.support.analog_7a088f26 import analog_day as reference_analog_day
from tests.support.open_blend import sub_steps, synthetic_day_inputs

LEVEL_WARMUP_DAYS = 8


def analog_world(*, usable: int = 400) -> tuple[World, Blend, BoolArray]:
    meter = np.full((LEVEL_WARMUP_DAYS + 25, 24), np.nan)
    meter[:, :16] = 10.0
    meter[:, 16:20] = 2.0
    if usable == 399:
        meter[LEVEL_WARMUP_DAYS, 0] = np.nan
    inputs = synthetic_day_inputs(len(meter), meter)
    hours = len(world_hours(inputs))
    hour = np.arange(hours) % 24
    daylight = hour < 20
    world = build_world(inputs, daylight, np.full(hours, 5.0))
    day = world.day_index == len(world.days) - 1
    power = np.where(hour < 16, 10.0, np.where(day & daylight, 1.0, 0.0))
    clear = np.where(hour < 16, 10.0, np.where(daylight, 1.0, 0.0))
    return world, Blend(sub_steps(power), sub_steps(clear), power, np.zeros(hours)), day


@pytest.mark.parametrize(
    ("eligible_hours", "status"), [(399, "short_analog_history"), (400, "issued")]
)
def test_analog_median_requires_four_hundred_history_hours(
    eligible_hours: int, status: str
) -> None:
    world, blend, _ = analog_world(usable=eligible_hours)
    chain = ChainMatrices(blend.power_mw, blend.clear_mw)
    chains = {Member.ICON_GLOBAL: chain, Member.IFS025: chain}

    result = issue_day(world, chains, world.days[-1])

    assert result.status == status
    assert result.diagnostics.analog_history_hours == eligible_hours
    if eligible_hours == 399:
        assert result.hours == ()
    else:
        assert result.hours[0].source == "analog"
        assert result.hours[0].power_mw == pytest.approx(10, abs=1e-8)


@pytest.mark.parametrize(("history_hours", "expected_mw"), [(99, 1.0), (100, 3.0)])
def test_low_sun_uses_the_median_residual_once_one_hundred_hours_are_available(
    history_hours: int, expected_mw: float
) -> None:
    world, blend, _ = analog_world()
    if history_hours == 99:
        world.meter_mwh[LEVEL_WARMUP_DAYS * 24 + 16] = np.nan
    chain = ChainMatrices(blend.power_mw, blend.clear_mw)
    chains = {Member.ICON_GLOBAL: chain, Member.IFS025: chain}

    result = issue_day(world, chains, world.days[-1])

    assert result.status == "issued"
    assert [hour.source for hour in result.hours[16:20]] == ["low_sun"] * 4
    assert [hour.power_mw for hour in result.hours[16:20]] == pytest.approx([expected_mw] * 4)
    stages = result.stages
    assert stages is not None
    assert stages.pooled_mw[16:20] == (1.0,) * 4
    assert stages.corrected_mw[16:20] == stages.floored_mw[16:20] == (expected_mw,) * 4
    assert tuple(hour.power_mw for hour in result.hours[16:20]) == (expected_mw,) * 4


def test_low_sun_keeps_the_blend_until_the_first_analog_median() -> None:
    world, blend, target = analog_world()
    blend.clear_mw[target] = 1.0
    chain = ChainMatrices(blend.power_mw, blend.clear_mw)
    chains = {Member.ICON_GLOBAL: chain, Member.IFS025: chain}

    result = issue_day(world, chains, world.days[-1])

    assert result.status == "issued"
    assert result.diagnostics.analog_history_hours == 400
    assert result.hours[0].source == "blend"
    assert result.hours[0].power_mw == pytest.approx(10.0)
    stages = result.stages
    assert stages is not None
    assert stages.corrected_mw[0] is stages.floored_mw[0] is None


def test_analog_floor_and_cap_apply_to_each_substep(monkeypatch: pytest.MonkeyPatch) -> None:
    world, blend, target = analog_world()
    history = ~target & (blend.hard_mw == 10.0)
    world.meter_mwh[history & np.isfinite(world.meter_mwh)] = 8.0
    first, second = np.flatnonzero(target)[:2]
    blend.power_mw[first, 0] = 1.0
    blend.power_mw[second, 0] = 90.0
    monkeypatch.setattr(open_blend, "fit_levels", lambda *_: np.ones(len(world.days)))
    chain = ChainMatrices(blend.power_mw, blend.clear_mw)

    result = issue_day(world, {Member.ICON_GLOBAL: chain, Member.IFS025: chain}, world.days[-1])

    stages = result.stages
    assert stages is not None
    corrected, floored = stages.corrected_mw[0], stages.floored_mw[0]
    assert result.hours[0].source == "analog"
    assert corrected is not None
    assert floored is not None
    assert floored > corrected
    assert result.hours[0].power_mw == floored
    issued = result.hours[1].power_mw
    floored = stages.floored_mw[1]
    assert result.hours[1].source == "analog"
    assert issued is not None
    assert floored is not None
    assert floored > issued


def test_low_sun_records_the_negative_correction_before_its_floor(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    world, blend, target = analog_world()
    low_sun_history = ~target & world.daylight & (blend.hard_mw == 0)
    blend.power_mw[low_sun_history] = 4.0
    monkeypatch.setattr(open_blend, "fit_levels", lambda *_: np.ones(len(world.days)))
    chain = ChainMatrices(blend.power_mw, blend.clear_mw)

    result = issue_day(world, {Member.ICON_GLOBAL: chain, Member.IFS025: chain}, world.days[-1])

    stages = result.stages
    assert stages is not None
    assert result.hours[16].source == "low_sun"
    assert stages.corrected_mw[16] == -1.0
    assert stages.floored_mw[16] == result.hours[16].power_mw == 0.0


@pytest.mark.parametrize("case", ["clipping", "low-sun-100", "low-sun-99", "fallback", "short"])
def test_analog_issues_the_same_values_as_the_reference(case: str) -> None:
    world, blend, target = analog_world(usable=399 if case == "short" else 400)
    meter = np.where(world.day_index >= LEVEL_WARMUP_DAYS, world.meter_mwh, np.nan)
    if case == "clipping":
        meter[(blend.hard_mw == 10.0) & np.isfinite(meter)] = 8.0
        first, second = np.flatnonzero(target)[:2]
        blend.power_mw[first, 0] = 1.0
        blend.power_mw[second, 0] = 90.0
    if case == "low-sun-99":
        meter[LEVEL_WARMUP_DAYS * 24 + 16] = np.nan
    if case == "fallback":
        blend.clear_mw[target] = 1.0

    expected = reference_analog_day(world, blend, target, meter)
    actual = analog_day(world, blend, target, meter, minimum_reference_mw=LEGACY_MIN_REFERENCE_MW)

    assert np.array_equal(actual.p50_mw, expected.p50_mw, equal_nan=True)
    assert np.array_equal(actual.usable, expected.usable)


def test_missing_daylight_blend_has_no_total_and_keeps_zero_night_hours() -> None:
    world, blend, target = analog_world()
    daylight = target & world.daylight
    blend.power_mw[daylight] = np.nan
    blend.clear_mw[daylight] = np.nan
    chain = ChainMatrices(blend.power_mw, blend.clear_mw)
    chains = {Member.ICON_GLOBAL: chain, Member.IFS025: chain}

    result = issue_day(world, chains, world.days[-1])

    assert result.status == "missing_hours"
    assert len(result.hours) == 24
    assert all(hour.source == "missing" and hour.power_mw is None for hour in result.hours[:20])
    assert all(hour.source == "blend" and hour.power_mw == 0.0 for hour in result.hours[20:])
    assert result.diagnostics.blend_mwh is None


def test_censored_tail_uses_the_clear_sky_ceiling_without_decreasing_the_median() -> None:
    world, blend, target = analog_world()
    meter = np.where(world.day_index >= LEVEL_WARMUP_DAYS, world.meter_mwh, np.nan)
    history = np.isfinite(meter) & (blend.hard_mw == 10.0)
    meter[history] = 70.0
    bare = analog_day(
        replace(world, mid_elevation=np.full(len(target), 15.0)),
        blend,
        target,
        meter,
        minimum_reference_mw=LEGACY_MIN_REFERENCE_MW,
    )

    assert bare.history_hours == 400
    np.testing.assert_allclose(bare.p50_mw[:16], 13.0, atol=1e-10)

    all_censored = np.where(np.isfinite(meter), 70.0, np.nan)
    with_fallback = analog_day(
        world, blend, target, all_censored, minimum_reference_mw=LEGACY_MIN_REFERENCE_MW
    )
    np.testing.assert_allclose(with_fallback.p50_mw[:16], 10.5, atol=1e-10)

    meter[np.flatnonzero(history)[:135]] = 32
    with_observations = analog_day(
        world, blend, target, meter, minimum_reference_mw=LEGACY_MIN_REFERENCE_MW
    )

    np.testing.assert_allclose(with_observations.p50_mw[:16], 25.0, atol=1e-8)


def test_analog_day_boundary_is_inclusive_at_single_ulp() -> None:
    boundary = 0.015625
    world, blend, target = analog_world()
    meter = np.where(world.day_index >= LEVEL_WARMUP_DAYS, world.meter_mwh, np.nan)
    target_rows = np.flatnonzero(target)
    below = float(np.nextafter(boundary, -np.inf))
    above = float(np.nextafter(boundary, np.inf))
    blend.clear_mw[target_rows[0], :] = below
    blend.clear_mw[target_rows[1], :] = boundary
    blend.clear_mw[target_rows[2], :] = above

    result = analog_day(world, blend, target, meter, minimum_reference_mw=boundary)

    assert result.usable[0] is np.bool_(False)
    assert result.usable[1] is np.bool_(True)
    assert result.usable[2] is np.bool_(True)
# Run once beside this change.
