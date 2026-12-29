from collections import Counter
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from typing import Any, cast

import numpy as np
import numpy.typing as npt
import pytest

from pyracast.forecast_method import chain, spa, sun
from pyracast.forecast_method.contract import (
    ChainMatrices,
    DatedFacts,
    DatedLayout,
    DayForecast,
    FixedMount,
    FloatArray,
    Member,
    MethodInput,
    PanelArray,
    Site,
)
from pyracast.shared_correction import level_fits, repaired_base
from pyracast.shared_correction.base_record import (
    BaseRecord,
    InverterAcInService,
    PanelDcInService,
    _validate_series,
)
from pyracast.shared_correction.centre_light import CentreWeather, HourSky, MetOfficeLight
from pyracast.shared_correction.centre_version import (
    OPEN_BLEND_V6,
    OPEN_BLEND_V7,
    centre_forecast,
)
from pyracast.shared_correction.level_fits import LevelFits
from pyracast.shared_correction.repaired_base import (
    BaseDay,
    SharedBase,
    YearBase,
)
from pyracast.shared_correction.version import BasedDay, base_forecast
from tests.support.open_blend import with_layouts
from tests.support.shared_correction import (
    AC_MW,
    BASE_CASES,
    DC_MW,
    HOUR,
    SITE,
    invented_plant,
    local_day,
    midnight,
    with_facts,
    with_meter,
    without_meter_days,
    without_runs,
)

DAY = timedelta(days=1)
TOMORROW = date(2026, 12, 22)
AFTER = TOMORROW + DAY
TODAY = TOMORROW - DAY


def _pair_inputs(
    history_days: int = 45,
    *,
    tomorrow: date = TOMORROW,
    site: Site = SITE,
    timezone: str = "Europe/Istanbul",
) -> tuple[MethodInput, MethodInput]:
    today_day = tomorrow - DAY
    ahead = invented_plant((tomorrow, tomorrow + DAY), history_days, site=site, timezone=timezone)
    today_runs = tuple(run for run in ahead.history if run.day == today_day)
    today_history = tuple(run for run in ahead.history if run.day < today_day)
    today = replace(ahead, target_days=(today_day,), runs=today_runs, history=today_history)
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
    assert np.array_equal(left.uncapped_mw, right.uncapped_mw, equal_nan=True)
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
    t0 = datetime(2026, 7, 1, 8, 0, tzinfo=UTC)
    with pytest.raises(ValueError, match="strictly increasing"):
        _validate_series((t0, t0), (50.0, 40.0), "panel_dc")
    with pytest.raises(ValueError, match="finite and positive"):
        _validate_series((t0,), (0.0,), "panel_dc")
    with pytest.raises(ValueError, match="finite and positive"):
        _validate_series((t0,), (float("inf"),), "panel_dc")


def _spy_spa(monkeypatch: pytest.MonkeyPatch) -> list[FloatArray]:
    calls: list[FloatArray] = []
    original = spa.geometric_position

    def counted(moments: FloatArray, *site: float) -> tuple[FloatArray, FloatArray]:
        calls.append(moments)
        return original(moments, *site)

    monkeypatch.setattr(spa, "geometric_position", counted)
    return calls


def _assert_readonly_array_equal(
    got: npt.NDArray[Any], expected: npt.NDArray[Any], *, label: str
) -> None:
    assert got.dtype == expected.dtype, label
    assert got.shape == expected.shape, label
    assert got.tobytes() == expected.tobytes(), label
    assert got.flags.writeable is False, label
    if got.base is not None:
        assert got.base.flags.writeable is False, f"{label}.base"
    if got.size:
        index = (0,) * got.ndim
        with pytest.raises(ValueError, match="read-only"):
            got[index] = got[index]


def _assert_geometry_matches_fresh(shared_record: BaseRecord, fresh_record: BaseRecord) -> None:
    _assert_readonly_array_equal(
        shared_record.world.daylight, fresh_record.world.daylight, label="daylight"
    )
    _assert_readonly_array_equal(
        shared_record.world.mid_elevation, fresh_record.world.mid_elevation, label="mid_elevation"
    )
    assert shared_record.sun_path.altitude_m == fresh_record.sun_path.altitude_m
    _assert_readonly_array_equal(
        shared_record.sun_path.elevation, fresh_record.sun_path.elevation, label="elevation"
    )
    _assert_readonly_array_equal(
        shared_record.sun_path.azimuth, fresh_record.sun_path.azimuth, label="azimuth"
    )


def _assert_day_forecast_equal(got: DayForecast, expected: DayForecast) -> None:
    assert type(got) is type(expected)
    assert got == expected
    got_uncapped = got.uncapped_mw if isinstance(got, BasedDay) else None
    exp_uncapped = expected.uncapped_mw if isinstance(expected, BasedDay) else None
    assert (got_uncapped is None) == (exp_uncapped is None)
    if got_uncapped is not None and exp_uncapped is not None:
        assert got_uncapped.dtype == exp_uncapped.dtype
        assert got_uncapped.shape == exp_uncapped.shape
        assert got_uncapped.tobytes() == exp_uncapped.tobytes()


def _assert_record_outputs_equal(
    shared_record: BaseRecord,
    fresh_record: BaseRecord,
    *,
    centre: CentreWeather,
    target: date,
) -> None:
    _assert_geometry_matches_fresh(shared_record, fresh_record)
    sw, fw = shared_record.world, fresh_record.world
    assert sw.days == fw.days
    assert sw.runs == fw.runs
    for name in ("starts", "day_index", "dc_mw", "cap_mw", "meter_mwh"):
        got, exp = getattr(sw, name), getattr(fw, name)
        assert got.dtype == exp.dtype
        assert got.shape == exp.shape
        assert got.tobytes() == exp.tobytes()

    assert shared_record.weather_inputs.keys() == fresh_record.weather_inputs.keys()
    for key, got_arr in shared_record.weather_inputs.items():
        exp_arr = fresh_record.weather_inputs[key]
        assert got_arr.dtype == exp_arr.dtype
        assert got_arr.shape == exp_arr.shape
        assert got_arr.tobytes() == exp_arr.tobytes()

    assert shared_record.chains.keys() == fresh_record.chains.keys()
    for member, got_chain in shared_record.chains.items():
        exp_chain = fresh_record.chains[member]
        for matrix_name in ("power_mw", "clear_mw"):
            got_m, exp_m = getattr(got_chain, matrix_name), getattr(exp_chain, matrix_name)
            assert got_m.dtype == exp_m.dtype
            assert got_m.shape == exp_m.shape
            assert got_m.tobytes() == exp_m.tobytes()

    got_base = base_forecast(shared_record, target)
    exp_base = base_forecast(fresh_record, target)
    _assert_day_forecast_equal(got_base, exp_base)
    assert isinstance(got_base, BasedDay)
    assert got_base.uncapped_mw is not None
    for version in (OPEN_BLEND_V6, OPEN_BLEND_V7):
        got_day = centre_forecast(version, shared_record, centre, target)
        exp_day = centre_forecast(version, fresh_record, centre, target)
        _assert_day_forecast_equal(got_day, exp_day)
        assert got_day.status == "issued"
        assert isinstance(got_day, BasedDay)
        assert got_day.uncapped_mw is not None


def _pure_centre_weather(site: Site, first_day: date, last_day: date) -> CentreWeather:
    days = [first_day + offset * DAY for offset in range((last_day - first_day).days + 1)]
    ensemble: dict[date, FloatArray] = {}
    met_office: dict[date, MetOfficeLight] = {}
    weathernext: dict[date, FloatArray] = {}
    for day in days:
        share = 0.45 + 0.5 * ((day.toordinal() * 7) % 10) / 10
        clear = HourSky.over(site, np.array([day], "datetime64[s]")).clear
        blocks = clear.reshape(8, 3).mean(axis=1)[1:6]
        ensemble[day] = blocks[:, None] * share * np.linspace(0.9, 1.1, 10)
        total = clear[3:18] * share
        met_office[day] = MetOfficeLight(total, 0.6 * total, at_the_stamp=False)
        weathernext[day] = clear * share
    return CentreWeather(
        ensemble,
        met_office,
        {days[-1]: np.full((3, 24), 40.0)},
        weathernext,
    )


def test_shared_solar_geometry_call_orders_and_lazy_sun_path(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ahead_in, today_in = _pair_inputs(history_days=12)
    ahead_fresh, today_fresh = BaseRecord(ahead_in), BaseRecord(today_in)
    _ = ahead_fresh.sun_path, today_fresh.sun_path

    calls = _spy_spa(monkeypatch)

    # 1. Long -> short -> equal-length: only the first long record calls SPA.
    shared_long_first = SharedBase()
    long_rec = BaseRecord(ahead_in, shared=shared_long_first)
    short_rec = BaseRecord(today_in, shared=shared_long_first)
    equal_rec = BaseRecord(ahead_in, shared=shared_long_first)

    # Lazy sun_path: building worlds calls daylight_hours + hour_mid_elevation once (2 calls),
    # never computing sub-hour sun_path until requested.
    _ = long_rec.world, short_rec.world, equal_rec.world
    assert len(calls) == 2
    assert all(moments.shape != (len(long_rec.world.starts), 6) for moments in calls)

    _ = long_rec.sun_path
    assert len(calls) == 3
    _ = short_rec.sun_path, equal_rec.sun_path
    assert len(calls) == 3
    _assert_geometry_matches_fresh(long_rec, ahead_fresh)
    _assert_geometry_matches_fresh(short_rec, today_fresh)
    _assert_geometry_matches_fresh(equal_rec, ahead_fresh)

    # 2. Short -> long -> short: longer record computes normally and replaces the single slot,
    # after which a shorter record reuses the new longer slot with zero SPA calls.
    calls.clear()
    shared_short_first = SharedBase()
    first_short = BaseRecord(today_in, shared=shared_short_first)
    later_long = BaseRecord(ahead_in, shared=shared_short_first)
    reused_short = BaseRecord(today_in, shared=shared_short_first)

    _assert_geometry_matches_fresh(first_short, today_fresh)
    assert len(calls) == 3
    _assert_geometry_matches_fresh(later_long, ahead_fresh)
    assert len(calls) == 6
    _assert_geometry_matches_fresh(reused_short, today_fresh)
    assert len(calls) == 6

    # 3. Lazy prefix sun_path when long world did not request sun_path yet, followed by extension
    # and an evicted-slot sun_path fallback.
    calls.clear()
    shared_lazy = SharedBase()
    lazy_long = BaseRecord(ahead_in, shared=shared_lazy)
    lazy_short_1 = BaseRecord(today_in, shared=shared_lazy)
    lazy_short_2 = BaseRecord(today_in, shared=shared_lazy)
    _ = lazy_long.world, lazy_short_1.world
    assert len(calls) == 2
    _ = lazy_short_1.sun_path
    assert len(calls) == 3
    assert calls[-1].shape == (len(today_fresh.world.starts), 6)
    _ = lazy_short_2.sun_path
    assert len(calls) == 3
    _ = lazy_long.sun_path
    assert len(calls) == 4
    assert calls[-1].shape == (len(ahead_fresh.world.starts), 6)
    _assert_geometry_matches_fresh(lazy_short_1, today_fresh)
    _assert_geometry_matches_fresh(lazy_short_2, today_fresh)
    _assert_geometry_matches_fresh(lazy_long, ahead_fresh)

    other_site_in = invented_plant((TOMORROW,), 5, site=Site(41.0, 29.0, 120.0))
    evicted_a = BaseRecord(today_in, shared=shared_lazy)
    evicting_b = BaseRecord(other_site_in, shared=shared_lazy)
    _ = evicted_a.world
    _ = evicting_b.world
    calls_before_evicted_path = len(calls)
    _ = evicted_a.sun_path
    assert len(calls) == calls_before_evicted_path + 1
    assert np.array_equal(evicted_a.sun_path.elevation, today_fresh.sun_path.elevation)
    assert np.array_equal(evicted_a.sun_path.azimuth, today_fresh.sun_path.azimuth)


@pytest.mark.parametrize(
    ("tomorrow", "site", "timezone", "expected_today_hours"),
    [
        # DST spring-forward 23h day in Berlin (2026-03-29 is today; ahead adds 24h days).
        (date(2026, 3, 30), Site(48.14, 11.58, 520.0), "Europe/Berlin", 23),
        # DST spring-forward 23h day in the ahead suffix beyond 24h today (2026-03-28).
        (date(2026, 3, 29), Site(48.14, 11.58, 520.0), "Europe/Berlin", 24),
        # Ordinary 24h day.
        (date(2026, 6, 22), SITE, "Europe/Istanbul", 24),
        # DST autumn fall-back 25h day in Berlin (2026-10-25 is today; ahead adds 24h days).
        (date(2026, 10, 26), Site(52.52, 13.40, 34.0), "Europe/Berlin", 25),
        # DST autumn fall-back 25h day in the ahead suffix beyond 24h today (2026-10-24).
        (date(2026, 10, 25), Site(52.52, 13.40, 34.0), "Europe/Berlin", 24),
        # Year boundary: today is 2026-12-31, ahead crosses into 2027-01-01 and 2027-01-02.
        (date(2027, 1, 1), Site(48.14, 11.58, 520.0), "Europe/Berlin", 24),
    ],
)
def test_shared_solar_geometry_across_dst_year_boundary_and_out_of_record_sun_path_at(
    monkeypatch: pytest.MonkeyPatch,
    tomorrow: date,
    site: Site,
    timezone: str,
    expected_today_hours: int,
) -> None:
    ahead_in, today_in = _pair_inputs(
        history_days=8, tomorrow=tomorrow, site=site, timezone=timezone
    )
    ahead_fresh, today_fresh = BaseRecord(ahead_in), BaseRecord(today_in)
    _ = ahead_fresh.sun_path, today_fresh.sun_path
    last_today_idx = len(today_fresh.world.days) - 1
    assert int(np.count_nonzero(today_fresh.world.day_index == last_today_idx)) == (
        expected_today_hours
    )

    calls = _spy_spa(monkeypatch)
    shared = SharedBase()
    ahead_shared = BaseRecord(ahead_in, shared=shared)
    today_shared = BaseRecord(today_in, shared=shared)

    _assert_geometry_matches_fresh(ahead_shared, ahead_fresh)
    assert len(calls) == 3
    _assert_geometry_matches_fresh(today_shared, today_fresh)
    assert len(calls) == 3

    # sun_path_at() with UTC hours before record, inside today, in ahead suffix, and beyond ahead.
    starts = today_shared.world.starts
    probe_hours = np.array(
        [
            starts[0] - np.timedelta64(6, "h"),
            starts[0],
            starts[len(starts) // 2],
            starts[-1],
            starts[-1] + np.timedelta64(5, "h"),
            ahead_shared.world.starts[-1] + np.timedelta64(9, "h"),
        ],
        dtype="datetime64[s]",
    )
    got_at = today_shared.sun_path_at(probe_hours)
    assert len(calls) == 4  # Only the 3 out-of-today hours were computed by today_shared.
    assert calls[-1].shape == (3, 6)
    fresh_at = today_fresh.sun_path_at(probe_hours)
    direct_at = chain.sun_path(site, probe_hours)
    for reference in (fresh_at, direct_at):
        assert got_at.altitude_m == reference.altitude_m
        assert got_at.elevation.dtype == reference.elevation.dtype
        assert got_at.elevation.shape == reference.elevation.shape
        assert got_at.elevation.tobytes() == reference.elevation.tobytes()
        assert got_at.azimuth.dtype == reference.azimuth.dtype
        assert got_at.azimuth.shape == reference.azimuth.shape
        assert got_at.azimuth.tobytes() == reference.azimuth.tobytes()


def test_shared_solar_geometry_rejects_site_timestamp_gap_shifted_start_and_bad_arrays(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ahead_in, _ = _pair_inputs(history_days=10)
    # Shifted start date: 1 fewer history day so starts[0] is one day later.
    shifted_in, _ = _pair_inputs(history_days=9)
    # Same lat/lon, different elevation (altitude_m).
    diff_alt_site = Site(SITE.latitude, SITE.longitude, SITE.altitude_m + 650.0)
    diff_alt_in, _ = _pair_inputs(history_days=10, site=diff_alt_site)
    # Different lat/lon, same elevation and starts.
    diff_lat_site = Site(SITE.latitude + 1.25, SITE.longitude, SITE.altitude_m)
    diff_lon_site = Site(SITE.latitude, SITE.longitude - 2.5, SITE.altitude_m)
    diff_lat_in, _ = _pair_inputs(history_days=10, site=diff_lat_site)
    diff_lon_in, _ = _pair_inputs(history_days=10, site=diff_lon_site)

    base_fresh = BaseRecord(ahead_in)
    _ = base_fresh.sun_path
    variant_pairs = [
        (shifted_in, BaseRecord(shifted_in)),
        (diff_alt_in, BaseRecord(diff_alt_in)),
        (diff_lat_in, BaseRecord(diff_lat_in)),
        (diff_lon_in, BaseRecord(diff_lon_in)),
    ]
    for _, fresh_rec in variant_pairs:
        _ = fresh_rec.sun_path

    # Test each single-field difference against a fresh SharedBase primed with ahead_in so only
    # one key component (start date, altitude_m, latitude, or longitude) changes at a time.
    calls = _spy_spa(monkeypatch)
    for variant_in, fresh_rec in variant_pairs:
        calls.clear()
        isolated_shared = SharedBase()
        primed_rec = BaseRecord(ahead_in, shared=isolated_shared)
        _assert_geometry_matches_fresh(primed_rec, base_fresh)
        assert len(calls) == 3
        variant_rec = BaseRecord(variant_in, shared=isolated_shared)
        _assert_geometry_matches_fresh(variant_rec, fresh_rec)
        assert len(calls) == 6

    # Confirm different elevation and different coordinates actually produce distinct geometry.
    _, alt_fresh = variant_pairs[1]
    _, lat_fresh = variant_pairs[2]
    _, lon_fresh = variant_pairs[3]
    assert base_fresh.sun_path.elevation.tobytes() != alt_fresh.sun_path.elevation.tobytes()
    assert base_fresh.sun_path.elevation.tobytes() != lat_fresh.sun_path.elevation.tobytes()
    assert base_fresh.sun_path.azimuth.tobytes() != lon_fresh.sun_path.azimuth.tobytes()

    # Signed zero in Site.altitude_m (+0.0 vs -0.0) reuses SPA geometry while preserving signbit.
    pos_zero_site = Site(SITE.latitude, SITE.longitude, 0.0)
    neg_zero_site = Site(SITE.latitude, SITE.longitude, -0.0)
    pos_zero_in, _ = _pair_inputs(history_days=10, site=pos_zero_site)
    neg_zero_in, _ = _pair_inputs(history_days=10, site=neg_zero_site)
    pos_zero_fresh, neg_zero_fresh = BaseRecord(pos_zero_in), BaseRecord(neg_zero_in)
    _ = pos_zero_fresh.sun_path, neg_zero_fresh.sun_path
    calls.clear()
    signed_zero_shared = SharedBase()
    pos_zero_shared = BaseRecord(pos_zero_in, shared=signed_zero_shared)
    neg_zero_shared = BaseRecord(neg_zero_in, shared=signed_zero_shared)
    _assert_geometry_matches_fresh(pos_zero_shared, pos_zero_fresh)
    assert len(calls) == 3
    _assert_geometry_matches_fresh(neg_zero_shared, neg_zero_fresh)
    assert len(calls) == 3
    assert bool(np.signbit(pos_zero_shared.sun_path.altitude_m)) is False
    assert bool(np.signbit(neg_zero_shared.sun_path.altitude_m)) is True

    # Gap in timestamps: strictly increasing valid UTC hour starts with one hour omitted must miss.
    shared_direct = SharedBase()
    mutable_starts = base_fresh.world.starts[:24].copy()
    calls.clear()
    daylight_full, mid_full = shared_direct.hour_sun(SITE, mutable_starts)
    path_full = shared_direct.sun_path(SITE, mutable_starts)
    assert len(calls) == 3
    assert shared_direct._solar is not None
    assert shared_direct._solar.starts.base is None
    assert shared_direct._solar.starts.flags.writeable is False
    with pytest.raises(ValueError, match="read-only"):
        shared_direct._solar.starts[0] = mutable_starts[0]
    # Mutating caller's input starts array afterwards must not corrupt cached starts.
    saved_first = mutable_starts[0]
    mutable_starts[0] = mutable_starts[0] - np.timedelta64(24, "h")
    _ = shared_direct.hour_sun(SITE, base_fresh.world.starts[:12])
    _ = shared_direct.sun_path(SITE, base_fresh.world.starts[:12])
    assert len(calls) == 3
    mutable_starts[0] = saved_first

    gapped = np.concatenate([mutable_starts[:6], mutable_starts[7:16]])
    gapped_daylight, gapped_mid = shared_direct.hour_sun(SITE, gapped)
    gapped_path = shared_direct.sun_path(SITE, gapped)
    assert len(calls) == 6
    _assert_readonly_array_equal(gapped_daylight, sun.daylight_hours(SITE, gapped), label="gap_dl")
    _assert_readonly_array_equal(gapped_mid, sun.hour_mid_elevation(SITE, gapped), label="gap_mid")
    expected_gap_path = chain.sun_path(SITE, gapped)
    _assert_readonly_array_equal(gapped_path.elevation, expected_gap_path.elevation, label="gap_el")
    _assert_readonly_array_equal(gapped_path.azimuth, expected_gap_path.azimuth, label="gap_az")
    assert daylight_full[:15].tobytes() != gapped_daylight.tobytes() or (
        mid_full[:15].tobytes() != gapped_mid.tobytes()
    )
    assert path_full.elevation[:15].tobytes() != gapped_path.elevation.tobytes()

    # Invalid dtype, ndim, off-hour, NaT, unsorted timestamps, and BaseRecord._valid errors
    # must raise ValueError without calling SPA or disturbing the cached slot.
    calls.clear()
    ms_starts = gapped.astype("datetime64[ms]")
    two_d_starts = gapped[:, None]
    zero_d_starts = np.array(gapped[0], dtype="datetime64[s]")
    off_hour = gapped.copy()
    off_hour[2] = off_hour[2] + np.timedelta64(15, "m")
    with_nat = gapped.copy()
    with_nat[2] = np.datetime64("NaT", "s")
    unsorted = gapped.copy()
    unsorted[3], unsorted[4] = unsorted[4], unsorted[3]

    for bad_starts in (ms_starts, two_d_starts, zero_d_starts, off_hour, with_nat, unsorted):
        with pytest.raises(ValueError, match="Hour starts"):
            shared_direct.hour_sun(SITE, cast(Any, bad_starts))
        with pytest.raises(ValueError, match="Hour starts"):
            shared_direct.sun_path(SITE, cast(Any, bad_starts))

    bad_ac = (InverterAcInService(datetime(2026, 12, 22, 10, tzinfo=UTC), 0.0),)
    with pytest.raises(ValueError, match="Inverter capacity must be finite and positive"):
        _ = BaseRecord(ahead_in, bad_ac, shared=shared_direct).world
    assert len(calls) == 0

    # Cached valid slot on shared_direct is still intact after all rejected calls.
    _ = shared_direct.hour_sun(SITE, gapped[:8])
    _ = shared_direct.sun_path(SITE, gapped[:8])
    assert len(calls) == 0


def test_shared_solar_geometry_preserves_outputs_across_meter_capacity_layout_and_provisional(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ahead_in, today_in = _pair_inputs(history_days=65)
    first_day = ahead_in.plant.facts_by_date[0].first_day
    centre = _pure_centre_weather(SITE, first_day, AFTER)

    # Build distinct plant/meter variations sharing identical (site, starts) or prefix starts:
    scaled_meter_in = with_meter(ahead_in, lambda hour: hour.energy_mwh * 0.78)
    # Provisional meter mask: drop the last 5 meter days before TODAY, keeping first_day intact.
    provisional_masked_ahead_in = without_meter_days(ahead_in, lambda day: day >= TODAY - 6 * DAY)
    provisional_masked_today_in = without_meter_days(today_in, lambda day: day >= TODAY - 6 * DAY)
    changed_facts_ac_in = with_facts(
        ahead_in,
        DatedFacts(first_day, DC_MW, AC_MW),
        DatedFacts(TOMORROW - 10 * DAY, DC_MW, 0.92 * AC_MW),
    )
    ac_outage = (
        InverterAcInService(
            midnight(ahead_in, TOMORROW) + 10 * HOUR + timedelta(minutes=20), 0.85 * AC_MW
        ),
        InverterAcInService(midnight(ahead_in, TOMORROW) + 15 * HOUR, None),
    )
    changed_facts_dc_in = with_facts(
        ahead_in,
        DatedFacts(first_day, DC_MW, AC_MW),
        DatedFacts(TOMORROW - 10 * DAY, 1.08 * DC_MW, AC_MW),
    )
    dc_loss = (
        PanelDcInService(
            midnight(ahead_in, TOMORROW) + 9 * HOUR + timedelta(minutes=15), 0.92 * DC_MW
        ),
        PanelDcInService(midnight(ahead_in, TOMORROW) + 14 * HOUR, None),
    )
    fixed_panel = PanelArray(
        dc_share=1.0,
        mount=FixedMount(tilt=28.0, azimuth=180.0),
        gamma_pdc=-0.0035,
        u_c=29.0,
        u_v=0.0,
    )
    changed_layout_in = with_layouts(
        ahead_in,
        ahead_in.plant.layouts_by_date[0],
        DatedLayout(TOMORROW - 12 * DAY, (fixed_panel,)),
    )
    assert any(local_day(ahead_in, h.start) >= TODAY - 6 * DAY for h in ahead_in.meter)
    assert not any(
        local_day(provisional_masked_ahead_in, h.start) >= TODAY - 6 * DAY
        for h in provisional_masked_ahead_in.meter
    )

    variants: list[
        tuple[
            str,
            MethodInput,
            tuple[InverterAcInService, ...],
            tuple[PanelDcInService, ...],
            date,
        ]
    ] = [
        ("ahead", ahead_in, (), (), TOMORROW),
        ("today", today_in, (), (), TODAY),
        ("meter", scaled_meter_in, (), (), TOMORROW),
        ("provisional_ahead", provisional_masked_ahead_in, (), (), TOMORROW),
        ("provisional_today", provisional_masked_today_in, (), (), TODAY),
        ("ac", changed_facts_ac_in, ac_outage, (), TOMORROW),
        ("dc", changed_facts_dc_in, (), dc_loss, TOMORROW),
        ("layout", changed_layout_in, (), (), TOMORROW),
    ]

    # Compute unshared references first and record total unshared SPA calls for the record geometry.
    unshared_calls = _spy_spa(monkeypatch)
    fresh_by_name: dict[str, BaseRecord] = {}
    for name, inp, ac, dc, _target in variants:
        rec = BaseRecord(inp, ac, panel_dc=dc)
        _ = rec.chains
        fresh_by_name[name] = rec
    assert len(unshared_calls) == 3 * len(variants)  # 24 SPA calls without sharing

    # Now compute all 8 records with a single job-scoped SharedBase: only the first record's
    # geometry (3 SPA calls) is computed; the remaining 7 records add 0 record-geometry SPA calls!
    shared_calls = _spy_spa(monkeypatch)
    shared = SharedBase()
    shared_by_name: dict[str, BaseRecord] = {}
    for name, inp, ac, dc, _target in variants:
        rec = BaseRecord(inp, ac, panel_dc=dc, shared=shared)
        _ = rec.chains
        shared_by_name[name] = rec
    assert len(shared_calls) == 3

    for name, _inp, _ac, _dc, target in variants:
        _assert_record_outputs_equal(
            shared_by_name[name], fresh_by_name[name], centre=centre, target=target
        )

    # Confirm non-geometry state was never cached across variants: each variant differs from ahead.
    baseline = shared_by_name["ahead"]
    assert not np.array_equal(
        baseline.world.meter_mwh, shared_by_name["meter"].world.meter_mwh, equal_nan=True
    )
    assert not np.array_equal(
        baseline.world.meter_mwh,
        shared_by_name["provisional_ahead"].world.meter_mwh,
        equal_nan=True,
    )
    assert not np.array_equal(baseline.world.cap_mw, shared_by_name["ac"].world.cap_mw)
    assert not np.array_equal(baseline.world.dc_mw, shared_by_name["dc"].world.dc_mw)
    assert not np.array_equal(
        baseline.chains[Member.IFS025].power_mw,
        shared_by_name["layout"].chains[Member.IFS025].power_mw,
        equal_nan=True,
    )
    base_tomorrow = base_forecast(baseline, TOMORROW)
    for varied in ("meter", "provisional_ahead", "ac", "dc", "layout"):
        assert base_forecast(shared_by_name[varied], TOMORROW) != base_tomorrow

    # Also verify non-issued base_forecast (where uncapped_mw is None) reuses geometry cleanly.
    no_meter_in = replace(ahead_in, meter=())
    calls_before_refusal = len(shared_calls)
    no_meter_shared = BaseRecord(no_meter_in, shared=shared)
    got_refusal = base_forecast(no_meter_shared, TOMORROW)
    assert len(shared_calls) == calls_before_refusal
    exp_refusal = base_forecast(BaseRecord(no_meter_in), TOMORROW)
    _assert_day_forecast_equal(got_refusal, exp_refusal)
    assert got_refusal.status == "short_meter_history"
    assert not isinstance(got_refusal, BasedDay)
