from dataclasses import replace
from datetime import date, timedelta
from functools import cache
from zoneinfo import ZoneInfo

import numpy as np
import pytest
from hypothesis import example, given, settings
from hypothesis import strategies as st

from pyracast.forecast_method import blend, chain, levels, method, open_blend, sun
from pyracast.forecast_method.analog import MIN_HISTORY_HOURS
from pyracast.forecast_method.contract import (
    BoolArray,
    ChainMatrices,
    DatedFacts,
    DatedLayout,
    DayForecast,
    DayStages,
    FixedMount,
    FloatArray,
    Member,
    MemberRun,
    MethodInput,
    MethodOutput,
    PanelArray,
    Site,
)
from pyracast.forecast_method.method import (
    OPEN_BLEND_V2,
    OPEN_BLEND_V3,
    choose_version,
    forecast,
)
from pyracast.forecast_method.open_blend import World, build_world, issue_day, world_hours
from tests.support.open_blend import fixed_weather_inputs, sub_steps, synthetic_day_inputs

LEVEL_WARMUP_DAYS = 8
REFERENCE_CAP_MW = 99.85
LEGACY_BOUNDARY_MW = 2.0
BOUNDARY_SHARE = LEGACY_BOUNDARY_MW / REFERENCE_CAP_MW
EAST_WEST_ROOF = (
    PanelArray(0.5, FixedMount(10.0, 90.0), -0.0035, 20.0, 0.0),
    PanelArray(0.5, FixedMount(10.0, 270.0), -0.0035, 20.0, 0.0),
)
SITE = Site(39.0, 35.0, 1000.0)
TIMEZONE = "Europe/Istanbul"


def _scale_inputs(inputs: MethodInput, factor: float) -> MethodInput:
    facts = tuple(
        DatedFacts(fact.first_day, fact.dc_mw * factor, fact.export_limit_mw * factor)
        for fact in inputs.plant.facts_by_date
    )
    meter = tuple(replace(hour, energy_mwh=hour.energy_mwh * factor) for hour in inputs.meter)
    return replace(inputs, plant=replace(inputs.plant, facts_by_date=facts), meter=meter)


def _blank_hours(
    runs: tuple[MemberRun, ...], targets: dict[date, tuple[int, ...]]
) -> tuple[MemberRun, ...]:
    edited = []
    for run in runs:
        indices = targets.get(run.day)
        if not indices:
            edited.append(run)
            continue
        hours = list(run.hours)
        for index in indices:
            hours[index] = replace(
                hours[index], ghi_wm2=None, dni_wm2=None, dhi_wm2=None, temperature_c=None
            )
        edited.append(replace(run, hours=tuple(hours)))
    return tuple(edited)


@cache
def _shape_baseline(shape: str) -> tuple[MethodInput, MethodOutput]:
    if shape == "incomplete_inputs":
        targets: tuple[date, ...] = (date(2026, 11, 29), date(2026, 11, 30))
    else:
        targets = (date(2026, 11, 30),)
    base = fixed_weather_inputs(targets, 80, SITE, TIMEZONE)
    first_day = base.plant.facts_by_date[0].first_day
    if shape == "tracker":
        inputs = base
    elif shape == "east_west_roof":
        inputs = replace(
            base,
            plant=replace(base.plant, layouts_by_date=(DatedLayout(first_day, EAST_WEST_ROOF),)),
        )
    elif shape == "dated_cap_step":
        step_day = first_day + timedelta(days=40)
        inputs = replace(
            base,
            plant=replace(
                base.plant,
                facts_by_date=(
                    DatedFacts(first_day, 80.0, 60.0),
                    DatedFacts(step_day, 100.0, 70.0),
                ),
            ),
        )
    elif shape == "incomplete_inputs":
        d1, d2 = targets
        inputs = replace(
            base,
            plant=replace(base.plant, layouts_by_date=(DatedLayout(first_day, EAST_WEST_ROOF),)),
            history=_blank_hours(base.history, {first_day + timedelta(days=20): (12,)}),
            runs=_blank_hours(base.runs, {d1: (-2, -1), d2: (12,)}),
            meter=tuple(hour for index, hour in enumerate(base.meter) if index % 23 != 0),
        )
    else:
        raise ValueError(f"Unknown shape: {shape}")
    version = choose_version(inputs.plant.layouts_by_date)
    return inputs, forecast(version, inputs)


def _assert_scaled_optional_series(
    actual: tuple[float | None, ...], expected: tuple[float | None, ...], factor: float
) -> None:
    assert len(actual) == len(expected)
    assert [value is None for value in actual] == [value is None for value in expected]
    actual_values = [value for value in actual if value is not None]
    expected_values = [value * factor for value in expected if value is not None]
    if expected_values:
        np.testing.assert_allclose(actual_values, expected_values, rtol=1e-10, atol=1e-12 * factor)


def _assert_scaled_stages(
    actual: DayStages | None, expected: DayStages | None, factor: float
) -> None:
    if expected is None:
        assert actual is None
        return
    assert actual is not None
    assert actual.daylight == expected.daylight
    for field_name in (
        "unity_mw",
        "blend_mw",
        "pooled_mw",
        "uncapped_mw",
        "corrected_mw",
        "floored_mw",
    ):
        _assert_scaled_optional_series(
            getattr(actual, field_name), getattr(expected, field_name), factor
        )


def _assert_scaled_day(actual: DayForecast, expected: DayForecast, factor: float) -> None:
    assert actual.day == expected.day
    assert actual.status == expected.status
    assert actual.members_used == expected.members_used
    assert actual.diagnostics.analog_history_hours == expected.diagnostics.analog_history_hours
    assert actual.diagnostics.meter_days == expected.diagnostics.meter_days
    assert dict(actual.diagnostics.runs) == dict(expected.diagnostics.runs)
    assert list(actual.diagnostics.levels) == list(expected.diagnostics.levels)
    if expected.diagnostics.levels:
        np.testing.assert_allclose(
            list(actual.diagnostics.levels.values()),
            list(expected.diagnostics.levels.values()),
            rtol=1e-12,
            atol=0.0,
        )
    if expected.diagnostics.blend_mwh is None:
        assert actual.diagnostics.blend_mwh is None
    else:
        assert actual.diagnostics.blend_mwh is not None
        np.testing.assert_allclose(
            actual.diagnostics.blend_mwh,
            expected.diagnostics.blend_mwh * factor,
            rtol=1e-10,
            atol=1e-12 * factor,
        )
    assert [hour.start for hour in actual.hours] == [hour.start for hour in expected.hours]
    assert [hour.source for hour in actual.hours] == [hour.source for hour in expected.hours]
    _assert_scaled_optional_series(
        tuple(hour.power_mw for hour in actual.hours),
        tuple(hour.power_mw for hour in expected.hours),
        factor,
    )
    _assert_scaled_stages(actual.stages, expected.stages, factor)


@pytest.mark.parametrize(
    "shape", ["tracker", "east_west_roof", "dated_cap_step", "incomplete_inputs"]
)
@settings(max_examples=8)
@given(factor=st.floats(min_value=1e-3, max_value=20.0, allow_nan=False, allow_infinity=False))
@example(factor=0.8 / 70.0)
@example(factor=14.0 / 70.0)
@example(factor=99.85 / 70.0)
@example(factor=3.5)
def test_method_output_scales_linearly_with_plant_size(shape: str, factor: float) -> None:
    base_inputs, base_output = _shape_baseline(shape)
    scaled_inputs = _scale_inputs(base_inputs, factor)

    scaled_output = forecast(choose_version(scaled_inputs.plant.layouts_by_date), scaled_inputs)

    assert len(scaled_output.days) == len(base_output.days)
    for scaled_day, base_day in zip(scaled_output.days, base_output.days, strict=True):
        _assert_scaled_day(scaled_day, base_day, factor)


def test_eight_hundred_kw_roof_issues_bounded_nonzero_daylight_hours() -> None:
    base = fixed_weather_inputs((date(2026, 11, 30),), 365, SITE, TIMEZONE)
    first_day = base.plant.facts_by_date[0].first_day
    inputs = replace(
        base,
        plant=replace(
            base.plant,
            facts_by_date=(DatedFacts(first_day, 1.0, 0.8),),
            layouts_by_date=(DatedLayout(first_day, EAST_WEST_ROOF),),
        ),
        meter=tuple(replace(hour, energy_mwh=hour.energy_mwh * 0.01) for hour in base.meter),
    )

    (day,) = forecast(choose_version(inputs.plant.layouts_by_date), inputs).days

    assert day.status == "issued"
    assert len(day.hours) == 24
    assert day.diagnostics.analog_history_hours >= MIN_HISTORY_HOURS
    assert day.stages is not None
    daylight_hours = [
        hour
        for hour, is_daylight in zip(day.hours, day.stages.daylight, strict=True)
        if is_daylight
    ]
    night_hours = [
        hour
        for hour, is_daylight in zip(day.hours, day.stages.daylight, strict=True)
        if not is_daylight
    ]
    assert {hour.source for hour in daylight_hours} == {"analog", "low_sun"}
    assert all(hour.source == "blend" and hour.power_mw == 0.0 for hour in night_hours)
    daylight_power = [hour.power_mw for hour in daylight_hours]
    assert all(
        power is not None and np.isfinite(power) and 0.0 <= power <= 0.8 for power in daylight_power
    )
    assert sum(power for power in daylight_power if power is not None) > 0.0


def _target_clear_reference_mw(inputs: MethodInput) -> tuple[FloatArray, BoolArray]:
    validated, day_starts = method._validated_inputs(inputs)
    hours = world_hours(validated)
    world = build_world(
        validated,
        sun.daylight_hours(validated.plant.site, hours),
        sun.hour_mid_elevation(validated.plant.site, hours),
    )
    layouts = open_blend.layouts_in_service(world, validated.plant.layouts_by_date)
    by_member: dict[Member, list[MemberRun]] = {run.member: [] for run in validated.runs}
    for run in (*validated.history, *validated.runs):
        if run.member in by_member:
            by_member[run.member].append(run)
    chains = {
        member: chain.hourly_chain(
            validated.plant.site, layouts, method._member_weather(hours, runs, day_starts)
        )
        for member, runs in by_member.items()
    }
    day_index = world.days.index(validated.target_days[0])
    target = world.day_index == day_index
    meter = np.where(world.day_index <= day_index - levels.METER_LAG_DAYS, world.meter_mwh, np.nan)
    fitted = {
        member: levels.fit_levels(world, chains[member].power_mw, meter) for member in by_member
    }
    blended = blend.blend_members(chains, fitted, world.day_index, world.cap_mw)
    return blended.clear_mw.mean(axis=1)[target], world.daylight[target]


def test_fourteen_mw_roof_moves_shoulder_hours_from_low_sun_to_analog() -> None:
    base = fixed_weather_inputs((date(2026, 11, 30),), 80, SITE, TIMEZONE)
    first_day = base.plant.facts_by_date[0].first_day
    inputs = replace(
        base,
        plant=replace(
            base.plant,
            facts_by_date=(DatedFacts(first_day, 16.0, 14.0),),
            layouts_by_date=(DatedLayout(first_day, EAST_WEST_ROOF),),
        ),
        meter=tuple(replace(hour, energy_mwh=hour.energy_mwh * 0.16) for hour in base.meter),
    )
    boundary = 14.0 * BOUNDARY_SHARE
    target_clear, target_daylight = _target_clear_reference_mw(inputs)
    shoulder_indices = [
        index
        for index, (is_daylight, clear_mw) in enumerate(
            zip(target_daylight, target_clear, strict=True)
        )
        if is_daylight and np.isfinite(clear_mw) and boundary <= clear_mw < LEGACY_BOUNDARY_MW
    ]
    low_sun_indices = [
        index
        for index, (is_daylight, clear_mw) in enumerate(
            zip(target_daylight, target_clear, strict=True)
        )
        if is_daylight and np.isfinite(clear_mw) and clear_mw < boundary
    ]
    assert shoulder_indices
    assert low_sun_indices

    (v3_day,) = forecast(OPEN_BLEND_V3, inputs).days
    (actual_day,) = forecast(choose_version(inputs.plant.layouts_by_date), inputs).days

    assert v3_day.status == actual_day.status == "issued"
    assert all(v3_day.hours[index].source == "low_sun" for index in shoulder_indices)
    assert all(actual_day.hours[index].source == "analog" for index in shoulder_indices)
    assert all(actual_day.hours[index].source == "low_sun" for index in low_sun_indices)
    assert actual_day.diagnostics.analog_history_hours > v3_day.diagnostics.analog_history_hours


def _small_plant_world(
    *, cap_mw: float = 0.8, usable_hours: int = 400
) -> tuple[World, dict[Member, ChainMatrices]]:
    meter = np.full((LEVEL_WARMUP_DAYS + 25, 24), np.nan)
    meter[:, :16] = 0.10
    meter[:, 16:20] = 0.02
    if usable_hours == 399:
        meter[LEVEL_WARMUP_DAYS, 0] = np.nan
    base_inputs = synthetic_day_inputs(len(meter), meter)
    first_day = base_inputs.plant.facts_by_date[0].first_day
    inputs = replace(
        base_inputs,
        plant=replace(
            base_inputs.plant, facts_by_date=(DatedFacts(first_day, cap_mw * 1.25, cap_mw),)
        ),
    )
    hours = len(world_hours(inputs))
    hour = np.arange(hours) % 24
    daylight = hour < 20
    world = build_world(inputs, daylight, np.full(hours, 5.0))
    target = world.day_index == len(world.days) - 1
    power = np.where(hour < 16, 0.10, np.where(target & daylight, 0.01, 0.0))
    clear = np.where(hour < 16, 0.10, np.where(daylight, 0.01, 0.0))
    matrices = ChainMatrices(sub_steps(power), sub_steps(clear))
    return world, {Member.ICON_GLOBAL: matrices, Member.IFS025: matrices}


@pytest.mark.parametrize(
    ("eligible_hours", "status"), [(399, "short_analog_history"), (400, "issued")]
)
def test_small_plant_analog_requires_four_hundred_history_hours(
    eligible_hours: int, status: str
) -> None:
    world, chains = _small_plant_world(usable_hours=eligible_hours)

    result = issue_day(world, chains, world.days[-1])

    assert result.status == status
    assert result.diagnostics.analog_history_hours == eligible_hours
    if eligible_hours == 399:
        assert result.hours == ()
    else:
        assert result.hours[0].source == "analog"
        assert result.hours[0].power_mw == pytest.approx(0.10, abs=1e-8)


@pytest.mark.parametrize(("low_sun_hours", "expected_mw"), [(99, 0.01), (100, 0.03)])
def test_small_plant_low_sun_uses_median_residual_at_one_hundred_hours(
    low_sun_hours: int, expected_mw: float
) -> None:
    world, chains = _small_plant_world()
    if low_sun_hours == 99:
        world.meter_mwh[LEVEL_WARMUP_DAYS * 24 + 16] = np.nan

    result = issue_day(world, chains, world.days[-1])

    assert result.status == "issued"
    assert [hour.source for hour in result.hours[16:20]] == ["low_sun"] * 4
    assert [hour.power_mw for hour in result.hours[16:20]] == pytest.approx([expected_mw] * 4)


def test_small_plant_boundary_is_inclusive_at_exact_dyadic_cap() -> None:
    cap_mw = REFERENCE_CAP_MW / 128.0
    boundary = 2.0 / 128.0
    meter = np.full((LEVEL_WARMUP_DAYS + 25, 24), np.nan)
    meter[:, :16] = 0.125
    meter[:, 16:20] = 0.0078125
    base_inputs = synthetic_day_inputs(len(meter), meter)
    first_day = base_inputs.plant.facts_by_date[0].first_day
    inputs = replace(
        base_inputs,
        plant=replace(base_inputs.plant, facts_by_date=(DatedFacts(first_day, 1.0, cap_mw),)),
    )
    hours = len(world_hours(inputs))
    hour = np.arange(hours) % 24
    daylight = hour < 20
    world = build_world(inputs, daylight, np.full(hours, 15.0))
    power = np.where(hour < 16, 0.125, np.where(daylight, 0.0078125, 0.0))
    clear = power.copy()
    target_rows = np.flatnonzero(world.day_index == len(world.days) - 1)
    just_below = boundary * (1.0 - 1e-6)
    just_above = boundary * (1.0 + 1e-6)
    for offset, value in enumerate((just_below, boundary, just_above)):
        power[target_rows[offset]] = value
        clear[target_rows[offset]] = value
    matrices = ChainMatrices(sub_steps(power), sub_steps(clear))
    chains = {Member.ICON_GLOBAL: matrices, Member.IFS025: matrices}

    result = issue_day(world, chains, world.days[-1])

    assert result.status == "issued"
    assert dict(result.diagnostics.levels) == {Member.ICON_GLOBAL: 1.0, Member.IFS025: 1.0}
    assert result.hours[0].source == "low_sun"
    assert result.hours[1].source == "analog"
    assert result.hours[2].source == "analog"


def test_small_plant_ignores_meter_readings_after_d_minus_two_lag() -> None:
    world, chains = _small_plant_world()
    day = world.days[-1]
    day_index = world.days.index(day)
    late_meter = np.where(world.day_index >= day_index - 1, 0.8, world.meter_mwh)

    expected = issue_day(world, chains, day)
    actual = issue_day(replace(world, meter_mwh=late_meter), chains, day)

    assert expected.status == "issued"
    assert actual == expected


def test_small_plant_counts_zero_meter_readings_and_excludes_missing() -> None:
    world_zero, chains = _small_plant_world()
    world_zero.meter_mwh[LEVEL_WARMUP_DAYS * 24 + 0] = 0.0
    world_zero.meter_mwh[LEVEL_WARMUP_DAYS * 24 + 16] = 0.0

    with_zero = issue_day(world_zero, chains, world_zero.days[-1])

    assert with_zero.status == "issued"
    assert with_zero.diagnostics.analog_history_hours == 400
    assert with_zero.hours[16].source == "low_sun"
    level = with_zero.diagnostics.levels[Member.ICON_GLOBAL]
    assert with_zero.hours[16].power_mw == pytest.approx(0.01 * level + 0.02, rel=1e-12)

    world_missing_low_sun = replace(world_zero, meter_mwh=world_zero.meter_mwh.copy())
    world_missing_low_sun.meter_mwh[LEVEL_WARMUP_DAYS * 24 + 16] = np.nan
    missing_low_sun = issue_day(world_missing_low_sun, chains, world_missing_low_sun.days[-1])

    assert missing_low_sun.status == "issued"
    assert missing_low_sun.diagnostics.analog_history_hours == 400
    assert missing_low_sun.diagnostics.levels[Member.ICON_GLOBAL] == level
    assert missing_low_sun.hours[16].source == "low_sun"
    assert missing_low_sun.hours[16].power_mw == pytest.approx(0.01 * level, rel=1e-12)

    world_missing_analog = replace(world_zero, meter_mwh=world_zero.meter_mwh.copy())
    world_missing_analog.meter_mwh[LEVEL_WARMUP_DAYS * 24 + 0] = np.nan
    missing_analog = issue_day(world_missing_analog, chains, world_missing_analog.days[-1])

    assert missing_analog.status == "short_analog_history"
    assert missing_analog.diagnostics.analog_history_hours == 399


def test_target_days_straddling_a_cap_step_use_each_targets_own_boundary() -> None:
    targets = (date(2026, 11, 29), date(2026, 11, 30))
    d1, d2 = targets
    base = fixed_weather_inputs(targets, 75, SITE, TIMEZONE)
    first_day = base.plant.facts_by_date[0].first_day
    step_day = first_day + timedelta(days=65)
    zone = ZoneInfo(TIMEZONE)
    scaled_meter = tuple(
        replace(
            hour,
            energy_mwh=hour.energy_mwh
            * (0.01 if hour.start.astimezone(zone).date() < step_day else 0.12),
        )
        for hour in base.meter
    )
    pair_inputs = replace(
        base,
        plant=replace(
            base.plant,
            facts_by_date=(
                DatedFacts(first_day, 1.0, 10.0),
                DatedFacts(step_day, 12.0, 10.0),
                DatedFacts(d2, 60.0, 50.0),
            ),
            layouts_by_date=(DatedLayout(first_day, EAST_WEST_ROOF),),
        ),
        meter=scaled_meter,
    )
    d1_only_inputs = replace(
        pair_inputs,
        plant=replace(
            pair_inputs.plant,
            facts_by_date=(
                DatedFacts(first_day, 1.0, 10.0),
                DatedFacts(step_day, 12.0, 10.0),
            ),
        ),
        target_days=(d1,),
        runs=tuple(run for run in pair_inputs.runs if run.day == d1),
    )

    version = choose_version(pair_inputs.plant.layouts_by_date)
    d1_pair, d2_pair = forecast(version, pair_inputs).days
    (d1_alone,) = forecast(version, d1_only_inputs).days

    assert d1_pair.status == "issued"
    assert d1_pair.diagnostics.analog_history_hours >= MIN_HISTORY_HOURS
    assert d2_pair.status == "short_analog_history"
    assert d2_pair.diagnostics.analog_history_hours < MIN_HISTORY_HOURS
    assert repr(d1_pair) == repr(d1_alone)


def test_historical_days_keep_their_own_cap_across_a_cap_step() -> None:
    meter = np.full((LEVEL_WARMUP_DAYS + 25, 24), np.nan)
    meter[:, :16] = 9.9
    meter[:, 16:20] = 0.5
    base_inputs = synthetic_day_inputs(len(meter), meter)
    first_day = base_inputs.plant.facts_by_date[0].first_day
    target_day = base_inputs.target_days[0]
    stepped_inputs = replace(
        base_inputs,
        plant=replace(
            base_inputs.plant,
            facts_by_date=(
                DatedFacts(first_day, 15.0, 10.0),
                DatedFacts(target_day, 60.0, 50.0),
            ),
        ),
    )
    flat_50_inputs = replace(
        base_inputs,
        plant=replace(
            base_inputs.plant,
            facts_by_date=(DatedFacts(first_day, 15.0, 50.0),),
        ),
    )
    hours = len(world_hours(stepped_inputs))
    hour = np.arange(hours) % 24
    daylight = hour < 20
    stepped_world = build_world(stepped_inputs, daylight, np.full(hours, 5.0))
    flat_world = build_world(flat_50_inputs, daylight, np.full(hours, 5.0))
    power = np.where(hour < 16, 9.9, np.where(daylight, 0.5, 0.0))
    clear = power.copy()
    matrices = ChainMatrices(sub_steps(power), sub_steps(clear))
    chains = {Member.ICON_GLOBAL: matrices, Member.IFS025: matrices}

    stepped = issue_day(stepped_world, chains, target_day)
    flat = issue_day(flat_world, chains, target_day)

    assert stepped.status == "issued"
    assert flat.status == "issued"
    assert (
        dict(stepped.diagnostics.levels)
        == dict(flat.diagnostics.levels)
        == {
            Member.ICON_GLOBAL: 1.0,
            Member.IFS025: 1.0,
        }
    )
    assert stepped.hours[0].source == "analog"
    assert stepped.hours[0].power_mw == pytest.approx(9.9 * 1.05, abs=1e-6)
    assert flat.hours[0].power_mw == pytest.approx(9.9, abs=1e-6)


def test_open_blend_v4_reproduces_v2_and_v3_bit_for_bit_at_first_plant_cap_step() -> None:
    base = fixed_weather_inputs((date(2026, 11, 30),), 80, SITE, TIMEZONE)
    first_day = base.plant.facts_by_date[0].first_day
    step_day = first_day + timedelta(days=40)
    inputs = replace(
        base,
        plant=replace(
            base.plant,
            facts_by_date=(
                DatedFacts(first_day, 121.08, 92.84),
                DatedFacts(step_day, 130.48, REFERENCE_CAP_MW),
            ),
        ),
    )

    v2 = forecast(OPEN_BLEND_V2, inputs)
    v3 = forecast(OPEN_BLEND_V3, inputs)
    v4 = forecast("open-blend-v4", inputs)

    assert v4.days[0].status == "issued"
    assert repr(v4.days) == repr(v2.days) == repr(v3.days)
# Run once beside this change.
