import hashlib
import json
from dataclasses import fields, replace
from datetime import date, datetime
from math import isfinite

import numpy as np
import pytest

from pyracast.forecast_method import open_blend
from pyracast.forecast_method.analog import LEGACY_MIN_REFERENCE_MW
from pyracast.forecast_method.contract import (
    SUB_STEPS,
    ChainMatrices,
    DayForecast,
    FloatArray,
    Member,
    MethodInput,
    Site,
)
from pyracast.forecast_method.levels import fit_levels
from pyracast.forecast_method.method import open_blend_v2
from pyracast.forecast_method.open_blend import World, build_world, issue_day
from tests.support.open_blend import (
    FIXTURES,
    ExpectedDay,
    ParityFixture,
    case_chains,
    case_inputs,
    fixed_weather_inputs,
    read_parity,
    synthetic_day_inputs,
)


@pytest.fixture(scope="module")
def parity() -> ParityFixture:
    return read_parity()


def prepared(
    fixture: ParityFixture, name: str
) -> tuple[MethodInput, World, dict[Member, ChainMatrices], list[ExpectedDay]]:
    case = next(case for case in fixture["cases"] if case["name"] == name)
    inputs = case_inputs(fixture, case)
    daylight, elevation, chains = case_chains(inputs)
    return inputs, build_world(inputs, daylight, elevation), chains, case["expected"]


def assert_expected(actual: DayForecast, expected: ExpectedDay) -> None:
    assert actual.day == date.fromisoformat(expected["day"])
    assert actual.status == expected["status"]
    assert actual.members_used == tuple(expected["members_used"])
    diagnostics = actual.diagnostics
    assert dict(diagnostics.levels) == pytest.approx(expected["levels"], rel=1e-9)
    if expected["blend_mwh"] is None:
        assert diagnostics.blend_mwh is None
    else:
        assert diagnostics.blend_mwh == pytest.approx(expected["blend_mwh"], abs=1e-6)
    assert diagnostics.analog_history_hours == expected["analog_history_hours"]
    assert diagnostics.meter_days == expected["meter_days"]
    assert len(actual.hours) == len(expected["hours"])
    for hour, entry in zip(actual.hours, expected["hours"], strict=True):
        assert hour.start == datetime.fromisoformat(entry["start"])
        assert hour.source == entry["source"]
        if entry["power_mw"] is None:
            assert hour.power_mw is None
        else:
            assert hour.power_mw == pytest.approx(entry["power_mw"], abs=1e-6)


@pytest.mark.parametrize(
    "name",
    ["full", "icon_missing", "lone_member", "partial_slot_day", "short_analog", "short_meter"],
)
def test_day_forecast_matches_the_synthetic_reference(parity: ParityFixture, name: str) -> None:
    inputs, world, chains, expected = prepared(parity, name)

    for day, expected_day in zip(inputs.target_days, expected, strict=True):
        actual = issue_day(world, chains, day, minimum_reference_mw=LEGACY_MIN_REFERENCE_MW)
        assert_expected(actual, expected_day)
        assert dict(actual.diagnostics.runs) == {
            run.member: run.initialised_at
            for run in inputs.runs
            if run.day == day and run.member in actual.members_used
        }


@pytest.mark.parametrize(
    "name",
    ["full", "icon_missing", "lone_member", "partial_slot_day", "short_analog", "short_meter"],
)
def test_each_calculation_stage_matches_its_forecast_hours(
    parity: ParityFixture, name: str
) -> None:
    inputs, world, chains, _ = prepared(parity, name)
    for day in inputs.target_days:
        result = issue_day(world, chains, day, minimum_reference_mw=LEGACY_MIN_REFERENCE_MW)
        stages = result.stages
        assert stages is not None
        assert len(fields(stages)) == 7
        assert all(
            len(getattr(stages, stage.name)) == len(result.hours) for stage in fields(stages)
        )
        if not result.hours:
            continue
        target = world.day_index == world.days.index(day)
        assert stages.daylight == tuple(map(bool, world.daylight[target]))
        blend = np.asarray(stages.blend_mw, dtype=np.float64)
        finite_daylight = blend[np.asarray(stages.daylight, dtype=bool) & np.isfinite(blend)]
        assert result.diagnostics.blend_mwh == (
            finite_daylight.sum() if len(finite_daylight) else None
        )
        for index, hour in enumerate(result.hours):
            if not stages.daylight[index]:
                assert (hour.source, hour.power_mw) == ("blend", 0.0)
            corrected, floored = stages.corrected_mw[index], stages.floored_mw[index]
            if hour.source == "blend":
                assert corrected is floored is None
            else:
                for power in (
                    stages.pooled_mw[index],
                    stages.uncapped_mw[index],
                    corrected,
                    floored,
                ):
                    assert power is not None
                    assert isfinite(power)
                if hour.source == "low_sun":
                    assert floored is not None
                    assert hour.power_mw == min(floored, world.cap_mw[target][index])
        for stage in fields(stages)[1:]:
            assert all(value is None or isfinite(value) for value in getattr(stages, stage.name))


def test_unity_reference_matches_a_blend_with_unity_levels(
    parity: ParityFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    inputs, world, chains, _ = prepared(parity, "full")

    def unity(world: World, power: FloatArray, meter: FloatArray) -> FloatArray:
        levels = fit_levels(world, power, meter)
        return np.where(np.isfinite(levels), 1.0, levels)

    monkeypatch.setattr(open_blend, "fit_levels", unity)
    for day in inputs.target_days:
        stages = issue_day(world, chains, day, minimum_reference_mw=LEGACY_MIN_REFERENCE_MW).stages
        assert stages is not None
        assert stages.unity_mw == stages.blend_mw


def test_hourly_stages_distinguish_levels_pooling_and_clipping(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    meter = np.full((20, 24), 8.0)
    inputs = synthetic_day_inputs(len(meter), meter)
    hours = len(open_blend.world_hours(inputs))
    world = build_world(inputs, np.ones(hours, dtype=bool), np.full(hours, 30.0))
    world = replace(world, cap_mw=np.full(hours, 10.0))
    first_power = np.tile([16.0, 32.0], (hours, SUB_STEPS // 2))
    second_power = np.full_like(first_power, 6.0)
    clear = np.full_like(first_power, 32.0)
    chains = {
        Member.ICON_GLOBAL: ChainMatrices(first_power, clear),
        Member.IFS025: ChainMatrices(second_power, clear),
    }

    def levels(world: World, power: FloatArray, meter: FloatArray) -> FloatArray:
        return np.full(len(world.days), 0.75 if power is first_power else 0.5)

    monkeypatch.setattr(open_blend, "fit_levels", levels)
    result = issue_day(world, chains, inputs.target_days[0])
    assert result.status == "issued"
    stages = result.stages
    assert stages is not None
    assert stages.unity_mw[0] == 8.0
    assert stages.blend_mw[0] == 6.5
    assert stages.pooled_mw[0] == 8.75
    assert stages.uncapped_mw[0] == 10.5


@pytest.mark.parametrize(("day", "hours"), [(date(2026, 3, 29), 23), (date(2026, 10, 25), 25)])
def test_stage_hours_follow_the_local_clock_change(day: date, hours: int) -> None:
    inputs = fixed_weather_inputs((day,), 85, Site(46, 14, 300), "Europe/Ljubljana")
    (result,) = open_blend_v2(inputs).days
    assert result.status == "issued"
    stages = result.stages
    assert stages is not None
    assert len(result.hours) == hours
    assert all(len(getattr(stages, stage.name)) == hours for stage in fields(stages))


def test_meter_after_the_cutoff_cannot_change_a_day_or_its_daylight_coverage(
    parity: ParityFixture,
) -> None:
    inputs, world, chains, _ = prepared(parity, "full")
    day = inputs.target_days[0]
    day_index = world.days.index(day)
    late_meter = np.where(world.day_index >= day_index - 1, 50.0, world.meter_mwh)

    expected = issue_day(world, chains, day)
    actual = issue_day(replace(world, meter_mwh=late_meter), chains, day)

    assert actual == expected
    daylight = world.daylight[world.day_index == day_index]
    assert daylight.any()
    assert all(
        hour.power_mw is not None
        for hour, sun_up in zip(actual.hours, daylight, strict=True)
        if sun_up
    )


def test_partial_slot_day_does_not_change_tomorrow(parity: ParityFixture) -> None:
    inputs, world, chains, _ = prepared(parity, "full")
    _, partial, partial_chains, _ = prepared(parity, "partial_slot_day")
    tomorrow = inputs.target_days[0]

    assert issue_day(world, chains, tomorrow) == issue_day(partial, partial_chains, tomorrow)


def test_one_member_cannot_issue_hours(parity: ParityFixture) -> None:
    inputs, world, chains, _ = prepared(parity, "lone_member")

    actual = issue_day(world, chains, inputs.target_days[-1])

    assert actual.status == "too_few_members"
    assert actual.hours == ()


def test_identical_inputs_give_identical_forecasts(parity: ParityFixture) -> None:
    inputs, world, chains, _ = prepared(parity, "full")
    day = inputs.target_days[-1]

    first = issue_day(world, chains, day)
    second = issue_day(world, chains, day)

    assert first == second


def test_missing_weather_at_the_end_of_the_second_target_night_still_gives_a_complete_day(
    parity: ParityFixture,
) -> None:
    inputs, world, chains, _ = prepared(parity, "full")
    day = inputs.target_days[-1]
    tail = np.flatnonzero(world.day_index == world.days.index(day))[-3:]
    assert not world.daylight[tail].any()
    for chain in chains.values():
        chain.power_mw[tail] = np.nan
        chain.clear_mw[tail] = np.nan

    actual = issue_day(world, chains, day)

    assert actual.status == "issued"
    assert [(hour.power_mw, hour.source) for hour in actual.hours[-3:]] == [(0, "blend")] * 3


def test_missing_daylight_returns_all_hours_with_the_gap_marked(parity: ParityFixture) -> None:
    inputs, world, chains, _ = prepared(parity, "full")
    day = inputs.target_days[-1]
    rows = np.flatnonzero(world.day_index == world.days.index(day))
    hour_index = int(np.flatnonzero(world.daylight[rows])[4])
    for chain in chains.values():
        chain.power_mw[rows[hour_index]] = np.nan
        chain.clear_mw[rows[hour_index]] = np.nan

    actual = issue_day(world, chains, day)

    assert actual.status == "missing_hours"
    assert len(actual.hours) == len(rows)
    assert actual.hours[hour_index].source == "missing"
    assert actual.hours[hour_index].power_mw is None
    assert actual.stages is None


def test_synthetic_fixtures_match_their_manifest_and_size_limit() -> None:
    manifest_path = FIXTURES / "open_blend_parity.manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert set(manifest["files"]) == {"open_blend_parity.json", "open_blend_chain.npz"}
    total = manifest_path.stat().st_size
    for filename, metadata in manifest["files"].items():
        contents = (FIXTURES / filename).read_bytes()
        assert hashlib.sha256(contents).hexdigest() == metadata["sha256"]
        assert len(contents) == metadata["bytes"]
        total += len(contents)
    assert total <= 1_500_000
# Run once beside this change.
