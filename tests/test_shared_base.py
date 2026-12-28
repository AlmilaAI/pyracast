from collections import Counter
from dataclasses import replace
from datetime import date, timedelta
from typing import Any, cast

import numpy as np
import pytest

from pyracast.forecast_method.contract import ChainMatrices, Member, MethodInput
from pyracast.shared_correction import level_fits, repaired_base
from pyracast.shared_correction.base_record import BaseRecord
from pyracast.shared_correction.level_fits import LevelFits
from pyracast.shared_correction.repaired_base import (
    BaseDay,
    SharedBase,
    YearBase,
)
from tests.support.shared_correction import BASE_CASES, invented_plant, with_meter, without_runs

DAY = timedelta(days=1)
TOMORROW = date(2026, 12, 22)
AFTER = TOMORROW + DAY
TODAY = TOMORROW - DAY


def _pair_inputs(history_days: int = 45) -> tuple[MethodInput, MethodInput]:
    ahead = invented_plant((TOMORROW, AFTER), history_days)
    today_runs = tuple(run for run in ahead.history if run.day == TODAY)
    today_history = tuple(run for run in ahead.history if run.day < TODAY)
    today = replace(ahead, target_days=(TODAY,), runs=today_runs, history=today_history)
    return ahead, today


def _assert_fits_equal(left: LevelFits, right: LevelFits) -> None:
    assert np.array_equal(left.grid, right.grid, equal_nan=True)
    assert np.array_equal(left.loss, right.loss, equal_nan=True)
    assert np.array_equal(left.hours, right.hours)
    assert np.array_equal(left.counted, right.counted)


def _assert_base_day_equal(left: BaseDay | None, right: BaseDay | None) -> None:
    if left is None or right is None:
        assert left is right
        return
    assert np.array_equal(left.power_mw, right.power_mw, equal_nan=True)
    assert np.array_equal(left.blend_mw, right.blend_mw, equal_nan=True)
    assert np.array_equal(left.compared, right.compared)
    assert np.array_equal(left.low_sun, right.low_sun)
    assert left.similar_hours == right.similar_hours
    assert left.levels == right.levels
    assert left.recent_from == right.recent_from


def test_shared_level_fits_pad_and_trim_equal_fresh_bit_for_bit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ahead_in, today_in = _pair_inputs()
    ahead, today = BaseRecord(ahead_in), BaseRecord(today_in)
    member = Member.IFS025

    calls = 0
    original = LevelFits.of

    def counted_of(cls: type[LevelFits], world: Any, power: Any) -> LevelFits:
        nonlocal calls
        calls += 1
        return original(world, power)

    monkeypatch.setattr(level_fits.LevelFits, "of", classmethod(counted_of))

    # Shorter span first, then longer span padded.
    shared_short_first = SharedBase()
    short_fit = shared_short_first.level_fits(today.world, today.chains[member].power_mw)
    padded_fit = shared_short_first.level_fits(ahead.world, ahead.chains[member].power_mw)
    assert calls == 1
    fresh_ahead = original(ahead.world, ahead.chains[member].power_mw)
    fresh_today = original(today.world, today.chains[member].power_mw)
    _assert_fits_equal(short_fit, fresh_today)
    _assert_fits_equal(padded_fit, fresh_ahead)
    assert np.array_equal(
        padded_fit.levels(0, len(ahead.world.days) - 1),
        fresh_ahead.levels(0, len(ahead.world.days) - 1),
        equal_nan=True,
    )

    # Longer span first, then shorter span trimmed, then same length exact hit.
    calls = 0
    shared_long_first = SharedBase()
    long_fit = shared_long_first.level_fits(ahead.world, ahead.chains[member].power_mw)
    same_fit = shared_long_first.level_fits(ahead.world, ahead.chains[member].power_mw)
    trimmed_fit = shared_long_first.level_fits(today.world, today.chains[member].power_mw)
    assert calls == 1
    _assert_fits_equal(long_fit, fresh_ahead)
    _assert_fits_equal(same_fit, fresh_ahead)
    _assert_fits_equal(trimmed_fit, fresh_today)
    assert np.array_equal(
        trimmed_fit.levels(0, len(today.world.days) - 1),
        fresh_today.levels(0, len(today.world.days) - 1),
        equal_nan=True,
    )

    # Cached fit arrays are read-only so callers cannot corrupt shared state.
    with pytest.raises(ValueError, match="read-only"):
        trimmed_fit.loss[0, 0] = -1.0


def test_shared_level_fits_does_not_share_unequal_readings_or_spans(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ahead_in, _ = _pair_inputs()
    changed_in = with_meter(
        ahead_in,
        lambda hour: hour.energy_mwh + 1.5 if hour == ahead_in.meter[12] else hour.energy_mwh,
    )
    record_a = BaseRecord(ahead_in)
    record_b = BaseRecord(changed_in)
    member = Member.GFS

    calls = 0
    original = LevelFits.of

    def counted_of(cls: type[LevelFits], world: Any, power: Any) -> LevelFits:
        nonlocal calls
        calls += 1
        return original(world, power)

    monkeypatch.setattr(level_fits.LevelFits, "of", classmethod(counted_of))

    shared = SharedBase()
    fit_a = shared.level_fits(record_a.world, record_a.chains[member].power_mw)
    fit_b = shared.level_fits(record_b.world, record_b.chains[member].power_mw)
    # Different first day also misses even with zero readings.
    no_meter_a = replace(record_a.world, meter_mwh=np.full_like(record_a.world.meter_mwh, np.nan))
    shifted_days = tuple(day + DAY for day in record_a.world.days)
    no_meter_b = replace(no_meter_a, days=shifted_days)
    fit_empty_a = shared.level_fits(no_meter_a, record_a.chains[member].power_mw)
    fit_empty_b = shared.level_fits(no_meter_b, record_a.chains[member].power_mw)

    assert calls == 4
    _assert_fits_equal(fit_a, original(record_a.world, record_a.chains[member].power_mw))
    _assert_fits_equal(fit_b, original(record_b.world, record_b.chains[member].power_mw))
    _assert_fits_equal(fit_empty_a, original(no_meter_a, record_a.chains[member].power_mw))
    _assert_fits_equal(fit_empty_b, original(no_meter_b, record_a.chains[member].power_mw))
    assert not np.array_equal(fit_a.loss, fit_b.loss)


def test_shared_repaired_base_equals_fresh_bit_for_bit_and_isolates_mutations(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ahead_in, today_in = _pair_inputs(history_days=45)
    shared = SharedBase()
    ahead_shared = BaseRecord(ahead_in, shared=shared)
    today_shared = BaseRecord(today_in, shared=shared)
    ahead_fresh = BaseRecord(ahead_in)
    today_fresh = BaseRecord(today_in)

    counts: Counter[str] = Counter()
    original_step = repaired_base._repaired_step
    original_fit = LevelFits.of

    def spy_step(*args: Any, **kwargs: Any) -> BaseDay:
        counts["step"] += 1
        return original_step(*args, **kwargs)

    def spy_fit(cls: type[LevelFits], world: Any, power: Any) -> LevelFits:
        counts["fit"] += 1
        return original_fit(world, power)

    monkeypatch.setattr(repaired_base, "_repaired_step", spy_step)
    monkeypatch.setattr(level_fits.LevelFits, "of", classmethod(spy_fit))

    # Compute a range of past days including days with None (early record) and with recent window.
    sample_days = [0, 2, 12, 25, 38, 40, 42]
    ahead_results = [ahead_shared.base.on(day) for day in sample_days]
    steps_after_ahead = counts["step"]
    fits_after_ahead = counts["fit"]
    assert fits_after_ahead == len(Member)
    assert steps_after_ahead > 0

    # Shared BaseDay arrays are read-only so callers cannot corrupt cached state.
    returned = ahead_results[-1]
    assert returned is not None
    for array in (returned.power_mw, returned.blend_mw, returned.compared, returned.low_sun):
        assert not array.flags.writeable
    with pytest.raises(ValueError, match="read-only"):
        returned.power_mw[0] = -999.0

    # Second BaseRecord (today) hits both LevelFits and RepairedBase.on(day) for all sample days.
    today_results = [today_shared.base.on(day) for day in sample_days]
    assert counts["fit"] == fits_after_ahead
    assert counts["step"] == steps_after_ahead

    # Verify bit-for-bit equality against fresh unshared calculations.
    for day, got in zip(sample_days, today_results, strict=True):
        _assert_base_day_equal(got, today_fresh.base.on(day))
        _assert_base_day_equal(got, ahead_fresh.base.on(day))


def test_shared_repaired_base_does_not_share_unequal_inputs_or_year_base(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ahead_in, _ = _pair_inputs(history_days=45)
    target_day = 40

    # 1. Readings that differ before target_day.
    diff_reading_in = with_meter(
        ahead_in,
        lambda hour: (
            hour.energy_mwh * 0.6 if hour.start >= ahead_in.meter[-240].start else hour.energy_mwh
        ),
    )
    # 2. A model missing on one day (target_day).
    missing_day = ahead_in.history[target_day].day
    missing_model_in = without_runs(
        ahead_in, lambda run: run.member == Member.GFS and run.day == missing_day
    )

    counts: Counter[str] = Counter()
    original_step = repaired_base._repaired_step

    def spy_step(*args: Any, **kwargs: Any) -> BaseDay:
        counts["step"] += 1
        return original_step(*args, **kwargs)

    monkeypatch.setattr(repaired_base, "_repaired_step", spy_step)

    shared = SharedBase()
    base_a = BaseRecord(ahead_in, shared=shared).base
    base_diff_reading = BaseRecord(diff_reading_in, shared=shared).base
    base_missing_model = BaseRecord(missing_model_in, shared=shared).base

    got_a = base_a.on(target_day)
    steps_1 = counts["step"]
    got_diff_reading = base_diff_reading.on(target_day)
    steps_2 = counts["step"]
    got_missing_model = base_missing_model.on(target_day)
    steps_3 = counts["step"]
    assert steps_1 > 0
    assert steps_2 > steps_1
    assert steps_3 > steps_2

    # 3. Different extra-model order in with_models must not share.
    extra_1 = cast(Member, "extra_one")
    extra_2 = cast(Member, "extra_two")
    chain_1 = ChainMatrices(
        base_a._chains[Member.IFS025].power_mw * 0.98,
        base_a._chains[Member.IFS025].clear_mw,
    )
    chain_2 = ChainMatrices(
        base_a._chains[Member.GFS].power_mw * 1.02,
        base_a._chains[Member.GFS].clear_mw,
    )
    extra_runs = {
        **base_a._world.runs,
        **{(m, day): None for m in (extra_1, extra_2) for day in base_a._world.days},
    }
    world_extra = replace(base_a._world, runs=extra_runs)
    order_1 = base_a.with_models(world_extra, {extra_1: chain_1, extra_2: chain_2})
    order_2 = base_a.with_models(world_extra, {extra_2: chain_2, extra_1: chain_1})
    got_order_1 = order_1.on(target_day)
    steps_4 = counts["step"]
    got_order_2 = order_2.on(target_day)
    steps_5 = counts["step"]
    assert steps_4 > steps_3
    assert steps_5 > steps_4

    # 4. YearBase is never shared with RepairedBase.
    year_base = YearBase(base_a, target_day, target_day - 2)
    got_year = year_base.on(target_day)
    steps_6 = counts["step"]
    assert steps_6 > steps_5

    # Compare every case bit for bit against fresh unshared runs.
    fresh_a = BaseRecord(ahead_in).base
    fresh_diff_reading = BaseRecord(diff_reading_in).base
    fresh_missing_model = BaseRecord(missing_model_in).base
    fresh_order_1 = fresh_a.with_models(world_extra, {extra_1: chain_1, extra_2: chain_2})
    fresh_order_2 = fresh_a.with_models(world_extra, {extra_2: chain_2, extra_1: chain_1})
    fresh_year = YearBase(fresh_a, target_day, target_day - 2)

    _assert_base_day_equal(got_a, fresh_a.on(target_day))
    _assert_base_day_equal(got_diff_reading, fresh_diff_reading.on(target_day))
    _assert_base_day_equal(got_missing_model, fresh_missing_model.on(target_day))
    _assert_base_day_equal(got_order_1, fresh_order_1.on(target_day))
    _assert_base_day_equal(got_order_2, fresh_order_2.on(target_day))
    _assert_base_day_equal(got_year, fresh_year.on(target_day))

    assert got_a is not None
    assert got_diff_reading is not None
    assert got_missing_model is not None
    assert not np.array_equal(got_a.power_mw, got_diff_reading.power_mw)
    assert not np.array_equal(got_a.power_mw, got_missing_model.power_mw)
    assert got_year is not None
    assert not np.array_equal(got_a.power_mw, got_year.power_mw)


@pytest.mark.parametrize(
    ("name", "similar", "recent"),
    [("hours_39", False, False), ("counted_300", True, True)],
)
def test_the_steps_before_the_cap_add_up_to_the_base(
    name: str, similar: bool, recent: bool
) -> None:
    """A loss is laid on these steps, so they must hold what the cap leaves of every weather
    model."""
    inputs = BASE_CASES[name]().inputs
    bright = inputs.runs[0].member
    runs = tuple(
        replace(
            run, hours=tuple(replace(hour, ghi_wm2=3 * (hour.ghi_wm2 or 0)) for hour in run.hours)
        )
        if run.member == bright
        else run
        for run in inputs.runs
    )
    record = BaseRecord(replace(inputs, runs=runs))
    last = len(record.world.days) - 1

    base = record.base.on(last)

    assert base is not None
    assert (base.similar_hours >= repaired_base.MIN_SIMILAR_HOURS) is similar
    assert (base.recent_from is not None) is recent
    cap = record.world.cap_mw[record.world.day_index == last]
    assert (np.nanmax(base.uncapped_mw, axis=1) > cap).any()
    np.testing.assert_allclose(
        np.nanmean(np.minimum(base.uncapped_mw, cap[:, None]), axis=1), base.power_mw, atol=1e-9
    )


def test_the_recent_record_keeps_half_of_the_weight_whatever_its_steps() -> None:
    whole, recent = np.full((24, 6), 2.0), np.tile([4.0, 8.0], (24, 9))

    steps = repaired_base._side_by_side(whole, recent)

    assert steps.mean(axis=1).tolist() == [4.0] * 24


def test_series_validation_rejects_unsorted_or_non_positive_entries() -> None:
    from datetime import UTC, datetime

    from pyracast.shared_correction.base_record import _validate_series

    t0 = datetime(2026, 7, 1, 8, 0, tzinfo=UTC)
    with pytest.raises(ValueError, match="strictly increasing"):
        _validate_series((t0, t0), (50.0, 40.0), "panel_dc")
    with pytest.raises(ValueError, match="finite and positive"):
        _validate_series((t0,), (0.0,), "panel_dc")
    with pytest.raises(ValueError, match="finite and positive"):
        _validate_series((t0,), (float("inf"),), "panel_dc")
