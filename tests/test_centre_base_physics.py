import gc
import weakref
from collections import deque
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import date, timedelta
from threading import Barrier
from typing import Any, cast
from unittest.mock import patch

import numpy as np
import numpy.typing as npt
import pytest

from pyracast.forecast_method import chain
from pyracast.forecast_method.contract import (
    DatedFacts,
    DatedLayout,
    DayForecast,
    FixedMount,
    FloatArray,
    Member,
    MemberRun,
    MethodInput,
    PanelArray,
    SingleAxisMount,
    WeatherHour,
)
from pyracast.shared_correction import centre_base, centre_light
from pyracast.shared_correction.base_record import (
    BaseRecord,
    InverterAcInService,
    PanelDcInService,
)
from pyracast.shared_correction.centre_base import (
    _RECORD_PHYSICS,
    ENSEMBLE,
    MET_OFFICE,
    WEATHERNEXT,
    CentreBase,
    _Recent,
)
from pyracast.shared_correction.centre_light import (
    CentreWeather,
    HourSky,
    MetOfficeLight,
)
from pyracast.shared_correction.centre_version import (
    CENTRE_VERSIONS,
    OPEN_BLEND_V6,
    OPEN_BLEND_V7,
    DayAtIssue,
    DayMembers,
    apply_day,
    centre_forecast,
    centre_net,
    prepare_day_past,
)
from pyracast.shared_correction.version import BasedDay
from tests.support import centre_weather as invented
from tests.support.shared_correction import (
    AC_MW,
    DAY,
    DC_MW,
    HOUR,
    SITE,
    TARGETS,
    invented_plant,
    local_day,
    midnight,
    with_facts,
    without_runs,
)

TOMORROW, AFTER = TARGETS[0], TARGETS[1]
HISTORY_DAYS = 36
(V6_FIT,) = CENTRE_VERSIONS[OPEN_BLEND_V6].fits
DECEMBER_FIT, SERVED_FIT, *_ = CENTRE_VERSIONS[OPEN_BLEND_V7].fits


def _assert_array_bits(
    actual: npt.NDArray[Any], expected: npt.NDArray[Any], label: str = ""
) -> None:
    assert actual.dtype == expected.dtype, label
    assert actual.shape == expected.shape, label
    assert actual.tobytes() == expected.tobytes(), label


def _root_array(values: npt.NDArray[Any]) -> npt.NDArray[Any]:
    root = values
    while isinstance(root.base, np.ndarray):
        root = root.base
    return root


def _assert_centre_base_bits(shared: CentreBase, fresh: CentreBase, day: int) -> None:
    assert set(shared._chains) == set(fresh._chains)
    for model, matrices in shared._chains.items():
        other = fresh._chains[model]
        _assert_array_bits(matrices.power_mw, other.power_mw, f"{model}:power_mw")
        _assert_array_bits(matrices.clear_mw, other.clear_mw, f"{model}:clear_mw")
    _assert_array_bits(shared.spread, fresh.spread, "spread")
    _assert_array_bits(
        shared.clear_share_of_weathernext,
        fresh.clear_share_of_weathernext,
        "clear_share_of_weathernext",
    )
    assert shared.base.in_hand(day) == fresh.base.in_hand(day)
    assert shared.base.levelled(day) == fresh.base.levelled(day)
    assert shared.rests_on_a_run(None) == fresh.rests_on_a_run(None)
    _assert_array_bits(shared.base.past_mw(day), fresh.base.past_mw(day), "past_mw")

    shared_day, fresh_day = shared.base.on(day), fresh.base.on(day)
    if shared_day is None or fresh_day is None:
        assert shared_day is fresh_day
        return
    _assert_array_bits(shared_day.power_mw, fresh_day.power_mw, "base_day.power_mw")
    _assert_array_bits(shared_day.blend_mw, fresh_day.blend_mw, "base_day.blend_mw")
    _assert_array_bits(shared_day.uncapped_mw, fresh_day.uncapped_mw, "base_day.uncapped_mw")
    _assert_array_bits(shared_day.compared, fresh_day.compared, "base_day.compared")
    _assert_array_bits(shared_day.low_sun, fresh_day.low_sun, "base_day.low_sun")
    assert shared_day.similar_hours == fresh_day.similar_hours
    assert shared_day.levels == fresh_day.levels
    assert shared_day.recent_from == fresh_day.recent_from


def _forecast_hours_mw(forecast: DayForecast) -> FloatArray:
    return np.array(
        [np.nan if hour.power_mw is None else hour.power_mw for hour in forecast.hours],
        dtype=np.float64,
    )


def _assert_forecast_bits(shared: DayForecast, fresh: DayForecast) -> None:
    assert isinstance(shared, BasedDay)
    assert isinstance(fresh, BasedDay)
    assert (shared.uncapped_mw is None) == (fresh.uncapped_mw is None)
    if shared.uncapped_mw is not None and fresh.uncapped_mw is not None:
        _assert_array_bits(shared.uncapped_mw, fresh.uncapped_mw, "forecast.uncapped_mw")
    assert shared.day == fresh.day
    assert shared.status == fresh.status
    assert shared.members_used == fresh.members_used
    assert shared.diagnostics == fresh.diagnostics
    assert shared.stages == fresh.stages
    assert [hour.start for hour in shared.hours] == [hour.start for hour in fresh.hours]
    assert [hour.source for hour in shared.hours] == [hour.source for hour in fresh.hours]
    _assert_array_bits(_forecast_hours_mw(shared), _forecast_hours_mw(fresh), "forecast.hours")


def _full_centre(days: Sequence[date]) -> CentreWeather:
    base = invented.centre_weather(SITE, days)
    weathernext = {
        day: invented.weathernext_light(SITE, day, 0.08 + 0.9 * invented.cloud_of(day))
        for day in days
    }
    clouds = {day: np.full((3, 24), 35.0) for day in days[-3:]}
    return replace(base, clouds=clouds, weathernext=weathernext)


@pytest.fixture(scope="module")
def horizon_inputs() -> MethodInput:
    return invented_plant((TOMORROW, AFTER), HISTORY_DAYS)


@pytest.fixture(scope="module")
def full_centre(horizon_inputs: MethodInput) -> CentreWeather:
    # `AFTER` is day+2 beyond weather-centre runs, matching real morning ahead horizons.
    days = [TOMORROW - offset * DAY for offset in range(HISTORY_DAYS - 3, -1, -1)]
    return _full_centre(days)


def test_same_record_reuses_physics_across_days_and_fits_with_readonly_arrays(
    horizon_inputs: MethodInput, full_centre: CentreWeather
) -> None:
    shared_record = BaseRecord(horizon_inputs)
    _ = shared_record.chains
    tomorrow_idx = shared_record.world.days.index(TOMORROW)
    after_idx = shared_record.world.days.index(AFTER)

    with (
        patch.object(chain.ArrayPower, "under", wraps=chain.ArrayPower.under) as arrays_calls,
        patch.object(HourSky, "over", wraps=HourSky.over) as sky_calls,
        patch.object(
            _Recent, "power_by_share", autospec=True, side_effect=_Recent.power_by_share
        ) as share_calls,
        patch.object(
            centre_base, "met_office_light", wraps=centre_light.met_office_light
        ) as met_calls,
    ):
        v7_tomorrow = centre_forecast(OPEN_BLEND_V7, shared_record, full_centre, TOMORROW)
        v7_after = centre_forecast(
            OPEN_BLEND_V7, shared_record, full_centre, AFTER, needs_a_run=False
        )
        v6_tomorrow = centre_forecast(OPEN_BLEND_V6, shared_record, full_centre, TOMORROW)
        cb_served = CentreBase(
            shared_record, full_centre, centre_net(SERVED_FIT).direct_share, tomorrow_idx
        )
        cb_december = CentreBase(
            shared_record, full_centre, centre_net(DECEMBER_FIT).direct_share, after_idx
        )
        cb_v6 = CentreBase(
            shared_record, full_centre, centre_net(V6_FIT).direct_share, tomorrow_idx
        )
        _ = cb_served.base, cb_december.base, cb_v6.base

    assert arrays_calls.call_count == 1
    assert sky_calls.call_count == 1
    assert share_calls.call_count == 1
    assert met_calls.call_count == 1

    _assert_forecast_bits(
        v7_tomorrow,
        centre_forecast(OPEN_BLEND_V7, BaseRecord(horizon_inputs), full_centre, TOMORROW),
    )
    _assert_forecast_bits(
        v7_after,
        centre_forecast(
            OPEN_BLEND_V7, BaseRecord(horizon_inputs), full_centre, AFTER, needs_a_run=False
        ),
    )
    _assert_forecast_bits(
        v6_tomorrow,
        centre_forecast(OPEN_BLEND_V6, BaseRecord(horizon_inputs), full_centre, TOMORROW),
    )
    assert not np.array_equal(_forecast_hours_mw(v7_tomorrow), _forecast_hours_mw(v6_tomorrow))
    assert not np.array_equal(_forecast_hours_mw(v7_tomorrow), _forecast_hours_mw(v7_after))

    _assert_centre_base_bits(
        cb_served,
        CentreBase(
            BaseRecord(horizon_inputs),
            full_centre,
            centre_net(SERVED_FIT).direct_share,
            tomorrow_idx,
        ),
        tomorrow_idx,
    )
    _assert_centre_base_bits(
        cb_december,
        CentreBase(
            BaseRecord(horizon_inputs),
            full_centre,
            centre_net(DECEMBER_FIT).direct_share,
            after_idx,
        ),
        after_idx,
    )
    _assert_centre_base_bits(
        cb_v6,
        CentreBase(
            BaseRecord(horizon_inputs), full_centre, centre_net(V6_FIT).direct_share, tomorrow_idx
        ),
        tomorrow_idx,
    )

    table, clear = cb_served._power_by_share
    days, sky = cb_served._sky
    met = cb_served._met_office
    assert met is not None
    recent = cb_served._recent
    span_weather = recent._arrays.spans[0].weather
    for cached_array in (
        table,
        clear,
        days,
        sky.clear,
        sky.above_air,
        sky.sine,
        met.power_mw,
        met.clear_mw,
        recent.world.starts,
        recent.world.day_index,
        recent.world.daylight,
        recent.world.mid_elevation,
        recent.world.cap_mw,
        recent.world.dc_mw,
        recent.world.meter_mwh,
        recent._air[0],
        recent._air[1],
        recent._arrays.sky.position.azimuth,
        recent._arrays.sky.clear.ghi,
        span_weather.starts,
        span_weather.ghi,
        span_weather.dni,
        span_weather.dhi,
        span_weather.temperature_c,
        span_weather.wind_ms,
        recent._arrays.spans[0].arrays[0][0].dc_mw,
        recent._arrays.spans[0].arrays[0][1].aoi,
    ):
        assert cached_array.flags.c_contiguous
        assert not cached_array.flags.writeable
        assert not _root_array(cached_array).flags.writeable
        with pytest.raises(ValueError, match="read-only"):
            cached_array.flat[0] = cached_array.flat[0]

    # Updated plant inputs construct a new `BaseRecord`, which gets isolated `_RecordPhysics`.
    first_fact = horizon_inputs.plant.facts_by_date[0]
    replaced_inputs = with_facts(horizon_inputs, replace(first_fact, dc_mw=first_fact.dc_mw * 1.08))
    replaced_record = BaseRecord(replaced_inputs)
    replaced_forecast = centre_forecast(OPEN_BLEND_V7, replaced_record, full_centre, TOMORROW)
    assert _RECORD_PHYSICS[replaced_record] is not _RECORD_PHYSICS[shared_record]
    assert not np.array_equal(
        _forecast_hours_mw(replaced_forecast), _forecast_hours_mw(v7_tomorrow)
    )


def test_direct_share_reuses_identical_bytes_and_replaces_slot_on_any_bit_dtype_or_shape_change(
    horizon_inputs: MethodInput, full_centre: CentreWeather
) -> None:
    shared_record = BaseRecord(horizon_inputs)
    _ = shared_record.chains
    day_idx = shared_record.world.days.index(TOMORROW)
    original = centre_net(SERVED_FIT).direct_share
    equal_copy = np.array(original, order="C", copy=True)
    readonly_c = np.array(original, order="C", copy=True)
    readonly_c.flags.writeable = False
    fortran_copy = np.asfortranarray(original)
    readonly_fortran = np.asfortranarray(original)
    readonly_fortran.flags.writeable = False
    negative_stride = np.ascontiguousarray(original[::-1, ::-1])[::-1, ::-1]
    writeable_backing = np.array(original, order="C", copy=True)
    readonly_view_of_writeable = writeable_backing[:]
    readonly_view_of_writeable.flags.writeable = False

    assert equal_copy.flags.c_contiguous
    assert not fortran_copy.flags.c_contiguous
    assert fortran_copy.flags.f_contiguous
    assert not negative_stride.flags.c_contiguous
    assert all(step < 0 for step in negative_stride.strides)

    for candidate_view in (
        readonly_c,
        fortran_copy,
        readonly_fortran,
        negative_stride,
        readonly_view_of_writeable,
    ):
        snap = centre_base._snapshot(candidate_view)
        assert snap.flags.c_contiguous
        assert not snap.flags.writeable
        assert not _root_array(snap).flags.writeable
        _assert_array_bits(snap, original)
    assert centre_base._snapshot(readonly_c) is readonly_c

    bit_flipped = np.array(original, copy=True)
    bit_flipped.view(np.uint64)[18, 9] ^= np.uint64(1)

    scaled = np.clip(original * 0.45, 0.0, 1.0)
    float32_share = original.astype(np.float32)
    trimmed_shape = original[:-2, :-1]

    with (
        patch.object(chain.ArrayPower, "under", wraps=chain.ArrayPower.under) as arrays_calls,
        patch.object(HourSky, "over", wraps=HourSky.over) as sky_calls,
        patch.object(
            _Recent, "power_by_share", autospec=True, side_effect=_Recent.power_by_share
        ) as share_calls,
    ):
        first = CentreBase(shared_record, full_centre, original, day_idx)
        _ = first.base
        assert share_calls.call_count == 1

        equal_layouts = (
            equal_copy,
            readonly_c,
            fortran_copy,
            readonly_fortran,
            negative_stride,
            readonly_view_of_writeable,
        )
        equal_bases: list[CentreBase] = []
        for same_share in equal_layouts:
            same_cb = CentreBase(shared_record, full_centre, same_share, day_idx)
            _ = same_cb.base
            assert share_calls.call_count == 1
            equal_bases.append(same_cb)

        variants: list[FloatArray] = [
            bit_flipped,
            scaled,
            cast(FloatArray, float32_share),
            trimmed_shape,
        ]
        built: list[CentreBase] = []
        for expected_calls, share_table in enumerate(variants, start=2):
            candidate = CentreBase(shared_record, full_centre, share_table, day_idx)
            _ = candidate.base
            assert share_calls.call_count == expected_calls
            built.append(candidate)

        # `_recent` and `_sky` stayed cached across every `direct_share` slot replacement.
        assert arrays_calls.call_count == 1
        assert sky_calls.call_count == 1

    for same_cb in equal_bases:
        _assert_centre_base_bits(first, same_cb, day_idx)
    assert not np.array_equal(
        first._chains[ENSEMBLE].power_mw, built[1]._chains[ENSEMBLE].power_mw, equal_nan=True
    )
    for share_table, candidate in zip(variants, built, strict=True):
        fresh = CentreBase(BaseRecord(horizon_inputs), full_centre, share_table, day_idx)
        _assert_centre_base_bits(candidate, fresh, day_idx)


def test_mutable_direct_share_and_met_office_arrays_are_snapshotted_against_toctou_mutation(
    horizon_inputs: MethodInput, full_centre: CentreWeather
) -> None:
    record = BaseRecord(horizon_inputs)
    day_idx = record.world.days.index(TOMORROW)
    original_share = np.array(centre_net(SERVED_FIT).direct_share, order="C", copy=True)
    caller_share = np.array(original_share, order="C", copy=True)

    original_power_by_share = _Recent.power_by_share

    def mutating_power_by_share(
        recent: _Recent, days: Any, sky: HourSky, share: FloatArray
    ) -> tuple[FloatArray, FloatArray]:
        assert share.flags.c_contiguous
        assert not share.flags.writeable
        caller_share[:] = 0.0
        return original_power_by_share(recent, days, sky, share)

    caller_total = np.array(full_centre.met_office[TOMORROW].total, order="C", copy=True)
    caller_direct = np.array(full_centre.met_office[TOMORROW].direct, order="C", copy=True)
    mutable_centre = replace(
        full_centre,
        met_office={
            **full_centre.met_office,
            TOMORROW: MetOfficeLight(
                caller_total,
                caller_direct,
                at_the_stamp=full_centre.met_office[TOMORROW].at_the_stamp,
            ),
        },
    )
    original_met_light = centre_light.met_office_light

    def mutating_met_light(site: Any, days: Any, held: list[MetOfficeLight], sky: HourSky) -> Any:
        for item in held:
            assert item.total.flags.c_contiguous
            assert item.direct.flags.c_contiguous
            assert not item.total.flags.writeable
            assert not item.direct.flags.writeable
        caller_total[:] = 0.0
        caller_direct[:] = 0.0
        return original_met_light(site, days, held, sky)

    with (
        patch.object(_Recent, "power_by_share", autospec=True, side_effect=mutating_power_by_share),
        patch.object(centre_base, "met_office_light", side_effect=mutating_met_light),
    ):
        snapshotted = CentreBase(record, mutable_centre, caller_share, day_idx)
        _ = snapshotted.base

    assert np.all(caller_share == 0.0)
    assert np.all(caller_total == 0.0)
    assert np.all(caller_direct == 0.0)

    clean_baseline = CentreBase(BaseRecord(horizon_inputs), full_centre, original_share, day_idx)
    _assert_centre_base_bits(snapshotted, clean_baseline, day_idx)

    # Subsequent lookup with clean original inputs hits the uncorrupted cached snapshot,
    # whereas lookup with the now-zeroed caller arrays misses and computes the zeroed values.
    with (
        patch.object(
            _Recent, "power_by_share", autospec=True, side_effect=_Recent.power_by_share
        ) as share_calls,
        patch.object(
            centre_base, "met_office_light", wraps=centre_light.met_office_light
        ) as met_calls,
    ):
        clean_hit = CentreBase(record, full_centre, original_share, day_idx)
        _ = clean_hit.base
        assert share_calls.call_count == 0
        assert met_calls.call_count == 0

        zeroed_miss = CentreBase(record, mutable_centre, caller_share, day_idx)
        _ = zeroed_miss.base
        assert share_calls.call_count == 1
        assert met_calls.call_count == 1

    _assert_centre_base_bits(
        zeroed_miss,
        CentreBase(BaseRecord(horizon_inputs), mutable_centre, caller_share, day_idx),
        day_idx,
    )


def test_changing_met_office_irradiance_or_stamp_flag_on_identical_dates_never_collides(
    horizon_inputs: MethodInput, full_centre: CentreWeather
) -> None:
    """Identical site, layouts, DC, air, `direct_share` and UTC dates, differing only in Met Office
    `total` (700 vs 200 W/m²), `direct` or `at_the_stamp`."""
    shared_record = BaseRecord(horizon_inputs)
    _ = shared_record.chains
    day_idx = shared_record.world.days.index(TOMORROW)
    direct_share = centre_net(SERVED_FIT).direct_share
    stamps = len(full_centre.met_office[TOMORROW].total)

    def with_tomorrow_met(
        total_wm2: float, direct_wm2: float, *, at_the_stamp: bool
    ) -> CentreWeather:
        light = MetOfficeLight(
            np.full(stamps, total_wm2, dtype=np.float64),
            np.full(stamps, direct_wm2, dtype=np.float64),
            at_the_stamp=at_the_stamp,
        )
        return replace(full_centre, met_office={**full_centre.met_office, TOMORROW: light})

    # Reference entry has `direct <= total` under every single-field mutation below, and we
    # re-prime `met_ref` immediately before each single-field change so omitting any one of
    # `total`, `direct` or `at_the_stamp` from the cache key fails independently.
    met_ref = with_tomorrow_met(700.0, 150.0, at_the_stamp=False)
    met_total_200 = with_tomorrow_met(200.0, 150.0, at_the_stamp=False)
    met_direct_420 = with_tomorrow_met(700.0, 420.0, at_the_stamp=False)
    met_at_stamp = with_tomorrow_met(700.0, 150.0, at_the_stamp=True)

    flipped_total = np.array(met_ref.met_office[TOMORROW].total, copy=True)
    flipped_total.view(np.uint64)[6] ^= np.uint64(1)
    met_total_ulp = replace(
        met_ref,
        met_office={
            **met_ref.met_office,
            TOMORROW: replace(met_ref.met_office[TOMORROW], total=flipped_total),
        },
    )

    flipped_direct = np.array(met_ref.met_office[TOMORROW].direct, copy=True)
    flipped_direct.view(np.uint64)[6] ^= np.uint64(1)
    met_direct_ulp = replace(
        met_ref,
        met_office={
            **met_ref.met_office,
            TOMORROW: replace(met_ref.met_office[TOMORROW], direct=flipped_direct),
        },
    )

    neg_stride_total = np.ascontiguousarray(met_ref.met_office[TOMORROW].total[::-1])[::-1]
    neg_stride_direct = np.ascontiguousarray(met_ref.met_office[TOMORROW].direct[::-1])[::-1]
    assert neg_stride_total.strides[0] < 0
    assert neg_stride_direct.strides[0] < 0
    met_ref_neg_stride = replace(
        met_ref,
        met_office={
            **met_ref.met_office,
            TOMORROW: MetOfficeLight(neg_stride_total, neg_stride_direct, at_the_stamp=False),
        },
    )

    single_field_variants = (
        met_total_200,
        met_total_ulp,
        met_direct_420,
        met_direct_ulp,
        met_at_stamp,
    )
    with (
        patch.object(chain.ArrayPower, "under", wraps=chain.ArrayPower.under) as arrays_calls,
        patch.object(HourSky, "over", wraps=HourSky.over) as sky_calls,
        patch.object(
            _Recent, "power_by_share", autospec=True, side_effect=_Recent.power_by_share
        ) as share_calls,
        patch.object(
            centre_base, "met_office_light", wraps=centre_light.met_office_light
        ) as met_calls,
    ):
        ref_forecast = centre_forecast(OPEN_BLEND_V7, shared_record, met_ref, TOMORROW)
        assert met_calls.call_count == 1
        neg_stride_hit = centre_forecast(OPEN_BLEND_V7, shared_record, met_ref_neg_stride, TOMORROW)
        assert met_calls.call_count == 1

        variant_forecasts: list[DayForecast] = []
        expected_met_calls = 1
        for variant in single_field_variants:
            changed = centre_forecast(OPEN_BLEND_V7, shared_record, variant, TOMORROW)
            expected_met_calls += 1
            assert met_calls.call_count == expected_met_calls
            variant_forecasts.append(changed)

            # Re-prime `met_ref` before the next single-field variant.
            reprimed = centre_forecast(OPEN_BLEND_V7, shared_record, met_ref, TOMORROW)
            expected_met_calls += 1
            assert met_calls.call_count == expected_met_calls
            _assert_forecast_bits(reprimed, ref_forecast)

        repeat_ref = centre_forecast(OPEN_BLEND_V7, shared_record, met_ref, TOMORROW)
        assert met_calls.call_count == expected_met_calls
        assert arrays_calls.call_count == 1
        assert sky_calls.call_count == 1
        assert share_calls.call_count == 1

    _assert_forecast_bits(ref_forecast, neg_stride_hit)
    _assert_forecast_bits(ref_forecast, repeat_ref)
    assert (
        _forecast_hours_mw(ref_forecast).sum()
        > _forecast_hours_mw(variant_forecasts[0]).sum() + 3.0
    )
    assert not np.array_equal(
        _forecast_hours_mw(ref_forecast), _forecast_hours_mw(variant_forecasts[2])
    )
    assert not np.array_equal(
        _forecast_hours_mw(ref_forecast), _forecast_hours_mw(variant_forecasts[4])
    )

    for variant, forecast in (
        (met_ref, ref_forecast),
        *zip(single_field_variants, variant_forecasts, strict=True),
    ):
        fresh_record = BaseRecord(horizon_inputs)
        _assert_forecast_bits(
            forecast, centre_forecast(OPEN_BLEND_V7, fresh_record, variant, TOMORROW)
        )
        shared_cb = CentreBase(shared_record, variant, direct_share, day_idx)
        fresh_cb = CentreBase(BaseRecord(horizon_inputs), variant, direct_share, day_idx)
        _assert_centre_base_bits(shared_cb, fresh_cb, day_idx)


def test_source_combinations_and_gfs_substitution_match_unshared_record_bit_for_bit(
    horizon_inputs: MethodInput, full_centre: CentreWeather
) -> None:
    shared_record = BaseRecord(horizon_inputs)
    day_idx = shared_record.world.days.index(TOMORROW)
    direct_share = centre_net(SERVED_FIT).direct_share
    gap_day = TOMORROW - 6 * DAY

    partial_met = replace(
        full_centre,
        met_office={d: run for d, run in full_centre.met_office.items() if d != gap_day},
    )
    variants: tuple[CentreWeather, ...] = (
        full_centre,
        replace(full_centre, weathernext={}),
        replace(full_centre, met_office={}, weathernext={}),
        replace(full_centre, ensemble={}, weathernext={}),
        replace(full_centre, ensemble={}),
        replace(full_centre, met_office={}),
        partial_met,
        CentreWeather({}, {}, {}),
    )

    for variant in variants:
        shared_cb = CentreBase(shared_record, variant, direct_share, day_idx)
        fresh_cb = CentreBase(BaseRecord(horizon_inputs), variant, direct_share, day_idx)
        _assert_centre_base_bits(shared_cb, fresh_cb, day_idx)

        in_hand = shared_cb.base.in_hand(day_idx)
        assert (MET_OFFICE in in_hand) == (TOMORROW in variant.met_office)
        assert (Member.GFS in in_hand) == (TOMORROW not in variant.met_office)
        assert (ENSEMBLE in in_hand) == (TOMORROW in variant.ensemble)
        assert (WEATHERNEXT in in_hand) == (TOMORROW in variant.weathernext)

        shared_forecast = centre_forecast(
            OPEN_BLEND_V7, shared_record, variant, TOMORROW, needs_a_run=False
        )
        fresh_forecast = centre_forecast(
            OPEN_BLEND_V7, BaseRecord(horizon_inputs), variant, TOMORROW, needs_a_run=False
        )
        _assert_forecast_bits(shared_forecast, fresh_forecast)

    gap_idx = shared_record.world.days.index(gap_day)
    partial_cb = CentreBase(shared_record, partial_met, direct_share, day_idx)
    assert Member.GFS in partial_cb.base.in_hand(gap_idx)
    assert Member.GFS not in partial_cb.base.in_hand(day_idx)


def test_missing_ifs_level_day_levels_override_and_apply_day_preserve_exact_outputs(
    horizon_inputs: MethodInput, full_centre: CentreWeather
) -> None:
    direct_share = centre_net(SERVED_FIT).direct_share

    without_ifs_inputs = without_runs(horizon_inputs, lambda run: run.member is Member.IFS025)
    shared_no_ifs = BaseRecord(without_ifs_inputs)
    no_ifs_idx = shared_no_ifs.world.days.index(TOMORROW)
    shared_cb_no_ifs = CentreBase(shared_no_ifs, full_centre, direct_share, no_ifs_idx)
    fresh_cb_no_ifs = CentreBase(
        BaseRecord(without_ifs_inputs), full_centre, direct_share, no_ifs_idx
    )
    assert set(shared_cb_no_ifs._chains) == {MET_OFFICE}
    assert np.isnan(shared_cb_no_ifs.spread).all()
    assert np.isfinite(shared_cb_no_ifs.clear_share_of_weathernext).any()
    _assert_centre_base_bits(shared_cb_no_ifs, fresh_cb_no_ifs, no_ifs_idx)
    _assert_forecast_bits(
        centre_forecast(OPEN_BLEND_V7, shared_no_ifs, full_centre, TOMORROW),
        centre_forecast(OPEN_BLEND_V7, BaseRecord(without_ifs_inputs), full_centre, TOMORROW),
    )

    tomorrow_runs = tuple(run for run in horizon_inputs.runs if run.day == TOMORROW)
    one_day_inputs = MethodInput(
        horizon_inputs.plant, horizon_inputs.slot_at, (TOMORROW,), tomorrow_runs, (), ()
    )
    one_day_centre = CentreWeather(
        {TOMORROW: full_centre.ensemble[TOMORROW]},
        {TOMORROW: full_centre.met_office[TOMORROW]},
        {TOMORROW: full_centre.clouds[TOMORROW]},
        {TOMORROW: full_centre.weathernext[TOMORROW]},
    )
    shared_record = BaseRecord(one_day_inputs)
    _ = shared_record.chains
    day_idx = 0
    level_overrides: tuple[dict[Member, float], ...] = (
        {Member.IFS025: 0.78, Member.ICON_GLOBAL: 1.0},
        {Member.IFS025: 1.25, Member.ICON_GLOBAL: 1.0},
        {Member.IFS025: 1.25, Member.ICON_GLOBAL: 0.9},
        {Member.ICON_GLOBAL: 1.0},
    )
    with (
        patch.object(chain.ArrayPower, "under", wraps=chain.ArrayPower.under) as arrays_calls,
        patch.object(HourSky, "over", wraps=HourSky.over) as sky_calls,
        patch.object(
            _Recent, "power_by_share", autospec=True, side_effect=_Recent.power_by_share
        ) as share_calls,
        patch.object(
            centre_base, "met_office_light", wraps=centre_light.met_office_light
        ) as met_calls,
    ):
        override_bases = [
            CentreBase(shared_record, one_day_centre, direct_share, day_idx, day_levels=levels)
            for levels in level_overrides
        ]
        for cb in override_bases:
            _ = cb.base
        assert arrays_calls.call_count == 1
        assert sky_calls.call_count == 1
        assert share_calls.call_count == 1
        assert met_calls.call_count == 1

    assert not np.array_equal(
        override_bases[0]._chains[ENSEMBLE].power_mw,
        override_bases[1]._chains[ENSEMBLE].power_mw,
        equal_nan=True,
    )
    assert set(override_bases[3]._chains) == {MET_OFFICE}
    for levels, cb in zip(level_overrides, override_bases, strict=True):
        fresh_cb = CentreBase(
            BaseRecord(one_day_inputs), one_day_centre, direct_share, day_idx, day_levels=levels
        )
        _assert_centre_base_bits(cb, fresh_cb, day_idx)

    # `prepare_day_past` + `apply_day` exercises `day_levels` through the public entry point.
    single_inputs = invented_plant((TOMORROW,), 25)
    single_centre = _full_centre([TOMORROW - offset * DAY for offset in range(22, -1, -1)])
    history_only = replace(single_inputs, runs=())
    history_centre = CentreWeather(
        {d: v for d, v in single_centre.ensemble.items() if d < TOMORROW},
        {d: v for d, v in single_centre.met_office.items() if d < TOMORROW},
        {},
        {d: v for d, v in single_centre.weathernext.items() if d < TOMORROW},
    )
    full_record = BaseRecord(single_inputs)
    members = DayMembers(
        full_record.base.in_hand(full_record.world.days.index(TOMORROW)),
        (Member.ICON_GLOBAL, Member.IFS025, Member.AIFS025, ENSEMBLE, MET_OFFICE, WEATHERNEXT),
    )
    past = prepare_day_past(
        OPEN_BLEND_V7, BaseRecord(history_only), history_centre, TOMORROW, members
    )
    target_centre = CentreWeather(
        {TOMORROW: single_centre.ensemble[TOMORROW]},
        {TOMORROW: single_centre.met_office[TOMORROW]},
        {TOMORROW: single_centre.clouds[TOMORROW]},
        {TOMORROW: single_centre.weathernext[TOMORROW]},
    )
    issued = apply_day(
        past,
        DayAtIssue(single_inputs.slot_at, single_inputs.runs, target_centre, None),
        single_inputs.plant,
    )
    expected = centre_forecast(OPEN_BLEND_V7, BaseRecord(single_inputs), single_centre, TOMORROW)
    assert isinstance(issued, BasedDay)
    assert issued.uncapped_mw is not None
    _assert_forecast_bits(issued, expected)


def test_capacity_splits_multi_array_mounts_and_dated_layouts_keep_bit_equality() -> None:
    inputs = invented_plant((TOMORROW, AFTER), HISTORY_DAYS)
    first_fact = inputs.plant.facts_by_date[0]
    backtrack_tracker = PanelArray(
        0.45,
        SingleAxisMount(axis_azimuth=180.0, gcr=0.42, max_angle=55.0, backtrack=True),
        gamma_pdc=-0.0034,
        u_c=28.0,
        u_v=1.2,
    )
    plain_tracker = PanelArray(
        0.30,
        SingleAxisMount(axis_azimuth=175.0, gcr=0.38, max_angle=50.0, backtrack=False),
        gamma_pdc=-0.0038,
        u_c=26.0,
        u_v=0.8,
    )
    east_fixed = PanelArray(
        0.25,
        FixedMount(tilt=24.0, azimuth=105.0),
        gamma_pdc=-0.0040,
        u_c=22.0,
        u_v=1.5,
    )
    west_fixed = PanelArray(
        0.55,
        FixedMount(tilt=31.0, azimuth=255.0),
        gamma_pdc=-0.0032,
        u_c=24.0,
        u_v=1.0,
    )
    plant = replace(
        inputs.plant,
        facts_by_date=(
            first_fact,
            DatedFacts(TOMORROW - 14 * DAY, DC_MW * 1.06, AC_MW * 0.96),
            DatedFacts(TOMORROW, DC_MW * 1.04, AC_MW * 0.95),
        ),
        layouts_by_date=(
            DatedLayout(first_fact.first_day, (backtrack_tracker, plain_tracker, east_fixed)),
            DatedLayout(
                TOMORROW - 10 * DAY, (west_fixed, replace(backtrack_tracker, dc_share=0.45))
            ),
        ),
    )
    rich_inputs = replace(inputs, plant=plant)
    centre = _full_centre([TOMORROW - offset * DAY for offset in range(HISTORY_DAYS - 3, -1, -1)])

    # Intraday splits at :15, :30 and :45 exercise fractional-hour AC and DC weighting.
    tomorrow_noon = midnight(rich_inputs, TOMORROW) + 11 * HOUR
    past_noon = midnight(rich_inputs, TOMORROW - 5 * DAY) + 10 * HOUR
    inverter_ac = (
        InverterAcInService(past_noon + timedelta(minutes=15), 0.78 * AC_MW),
        InverterAcInService(past_noon + 3 * HOUR + timedelta(minutes=45), None),
        InverterAcInService(tomorrow_noon + timedelta(minutes=20), 0.80 * AC_MW),
        InverterAcInService(tomorrow_noon + 2 * HOUR + timedelta(minutes=40), None),
    )
    panel_dc = (
        PanelDcInService(past_noon + timedelta(minutes=30), 0.84 * DC_MW),
        PanelDcInService(past_noon + 4 * HOUR, None),
        PanelDcInService(tomorrow_noon + timedelta(minutes=30), 0.88 * DC_MW),
        PanelDcInService(tomorrow_noon + 2 * HOUR, None),
    )

    shared_record = BaseRecord(rich_inputs, inverter_ac, panel_dc=panel_dc)
    _ = shared_record.chains
    with (
        patch.object(chain.ArrayPower, "under", wraps=chain.ArrayPower.under) as arrays_calls,
        patch.object(
            _Recent, "power_by_share", autospec=True, side_effect=_Recent.power_by_share
        ) as share_calls,
    ):
        v7_tomorrow = centre_forecast(OPEN_BLEND_V7, shared_record, centre, TOMORROW)
        v7_after = centre_forecast(OPEN_BLEND_V7, shared_record, centre, AFTER, needs_a_run=False)
        v6_tomorrow = centre_forecast(OPEN_BLEND_V6, shared_record, centre, TOMORROW)
        assert arrays_calls.call_count == 1
        assert share_calls.call_count == 1

    _assert_forecast_bits(
        v7_tomorrow,
        centre_forecast(
            OPEN_BLEND_V7, BaseRecord(rich_inputs, inverter_ac, panel_dc=panel_dc), centre, TOMORROW
        ),
    )
    _assert_forecast_bits(
        v7_after,
        centre_forecast(
            OPEN_BLEND_V7,
            BaseRecord(rich_inputs, inverter_ac, panel_dc=panel_dc),
            centre,
            AFTER,
            needs_a_run=False,
        ),
    )
    _assert_forecast_bits(
        v6_tomorrow,
        centre_forecast(
            OPEN_BLEND_V6, BaseRecord(rich_inputs, inverter_ac, panel_dc=panel_dc), centre, TOMORROW
        ),
    )

    tomorrow_idx = shared_record.world.days.index(TOMORROW)
    _assert_centre_base_bits(
        CentreBase(shared_record, centre, centre_net(SERVED_FIT).direct_share, tomorrow_idx),
        CentreBase(
            BaseRecord(rich_inputs, inverter_ac, panel_dc=panel_dc),
            centre,
            centre_net(SERVED_FIT).direct_share,
            tomorrow_idx,
        ),
        tomorrow_idx,
    )

    unreduced = centre_forecast(OPEN_BLEND_V7, BaseRecord(rich_inputs), centre, TOMORROW)
    ac_only = centre_forecast(OPEN_BLEND_V7, BaseRecord(rich_inputs, inverter_ac), centre, TOMORROW)
    dc_only = centre_forecast(
        OPEN_BLEND_V7, BaseRecord(rich_inputs, panel_dc=panel_dc), centre, TOMORROW
    )
    assert not np.array_equal(_forecast_hours_mw(v7_tomorrow), _forecast_hours_mw(unreduced))
    assert not np.array_equal(_forecast_hours_mw(ac_only), _forecast_hours_mw(dc_only))


def _with_missing_air(inputs: MethodInput) -> MethodInput:
    """Drops IFS temperature/wind on one day, all wind on an hour, and all temperature on a dark
    hour so `_filled_air` exercises fallback averaging, wind default and NaN propagation."""
    ifs_gap_day = TOMORROW - 3 * DAY
    no_wind_hour = midnight(inputs, TOMORROW) + 10 * HOUR
    no_temp_dark_hour = midnight(inputs, TOMORROW - 4 * DAY) + 1 * HOUR

    def adjust(run: MemberRun) -> MemberRun:
        hours: list[WeatherHour] = []
        for hour in run.hours:
            temp: float | None = hour.temperature_c
            wind: float | None = hour.wind_speed_ms
            if run.member is Member.IFS025 and local_day(inputs, hour.start) == ifs_gap_day:
                temp, wind = None, None
            if hour.start == no_wind_hour:
                wind = None
            if hour.start == no_temp_dark_hour:
                temp = None
            hours.append(replace(hour, temperature_c=temp, wind_speed_ms=wind))
        return replace(run, hours=tuple(hours))

    return replace(
        inputs,
        runs=tuple(adjust(run) for run in inputs.runs),
        history=tuple(adjust(run) for run in inputs.history),
    )


def test_missing_air_distinct_nan_patterns_and_positions_and_first_day_shifts(
    horizon_inputs: MethodInput, full_centre: CentreWeather
) -> None:
    gapped_inputs = _with_missing_air(horizon_inputs)
    shared_record = BaseRecord(gapped_inputs)
    day_idx = shared_record.world.days.index(TOMORROW)
    direct_share = centre_net(SERVED_FIT).direct_share

    nan_a = np.array([0x7FF8000000000001], dtype=np.uint64).view(np.float64)[0]
    nan_b = np.array([0x7FF8000000000002], dtype=np.uint64).view(np.float64)[0]
    assert np.isnan(nan_a)
    assert np.isnan(nan_b)
    assert np.array([nan_a]).tobytes() != np.array([nan_b]).tobytes()

    base_met = full_centre.met_office[TOMORROW]

    def centre_with_met_nan(nan_value: float, position: int) -> CentreWeather:
        total = np.array(base_met.total, copy=True)
        total[position] = nan_value
        ens = np.array(full_centre.ensemble[TOMORROW - 2 * DAY], copy=True)
        ens[1, 0] = nan_a
        wn = np.array(full_centre.weathernext[TOMORROW - 2 * DAY], copy=True)
        wn[9] = nan_a
        return replace(
            full_centre,
            ensemble={**full_centre.ensemble, TOMORROW - 2 * DAY: ens},
            met_office={**full_centre.met_office, TOMORROW: replace(base_met, total=total)},
            weathernext={**full_centre.weathernext, TOMORROW - 2 * DAY: wn},
        )

    met_nan_a_pos4 = centre_with_met_nan(nan_a, 4)
    met_nan_a_pos4_copy = centre_with_met_nan(nan_a, 4)
    met_nan_b_pos4 = centre_with_met_nan(nan_b, 4)
    met_nan_a_pos6 = centre_with_met_nan(nan_a, 6)

    with patch.object(
        centre_base, "met_office_light", wraps=centre_light.met_office_light
    ) as met_calls:
        cb_a4 = CentreBase(shared_record, met_nan_a_pos4, direct_share, day_idx)
        _ = cb_a4._met_office
        assert met_calls.call_count == 1

        cb_a4_hit = CentreBase(shared_record, met_nan_a_pos4_copy, direct_share, day_idx)
        _ = cb_a4_hit._met_office
        assert met_calls.call_count == 1

        cb_b4 = CentreBase(shared_record, met_nan_b_pos4, direct_share, day_idx)
        _ = cb_b4._met_office
        assert met_calls.call_count == 2

        cb_a6 = CentreBase(shared_record, met_nan_a_pos6, direct_share, day_idx)
        _ = cb_a6._met_office
        assert met_calls.call_count == 3

    for variant, cb in (
        (met_nan_a_pos4, cb_a4),
        (met_nan_b_pos4, cb_b4),
        (met_nan_a_pos6, cb_a6),
    ):
        fresh = CentreBase(BaseRecord(gapped_inputs), variant, direct_share, day_idx)
        _assert_centre_base_bits(cb, fresh, day_idx)

    # Distinct NaN payloads and positions in `direct_share` also miss cleanly.
    share_nan_a = np.array(direct_share, copy=True)
    share_nan_a[0, 0] = nan_a
    share_nan_b = np.array(direct_share, copy=True)
    share_nan_b[0, 0] = nan_b
    share_nan_pos = np.array(direct_share, copy=True)
    share_nan_pos[0, 1] = nan_a
    with patch.object(
        _Recent, "power_by_share", autospec=True, side_effect=_Recent.power_by_share
    ) as share_calls:
        _ = CentreBase(shared_record, full_centre, share_nan_a, day_idx)._power_by_share
        _ = CentreBase(shared_record, full_centre, share_nan_a.copy(), day_idx)._power_by_share
        assert share_calls.call_count == 1
        _ = CentreBase(shared_record, full_centre, share_nan_b, day_idx)._power_by_share
        assert share_calls.call_count == 2
        _ = CentreBase(shared_record, full_centre, share_nan_pos, day_idx)._power_by_share
        assert share_calls.call_count == 3

    # Shifting the first available centre day replaces `_RecordPhysics.recent` single slot cleanly.
    cutoff = TOMORROW - 22 * DAY
    later_centre = CentreWeather(
        {d: v for d, v in full_centre.ensemble.items() if d >= cutoff},
        {d: v for d, v in full_centre.met_office.items() if d >= cutoff},
        full_centre.clouds,
        {d: v for d, v in full_centre.weathernext.items() if d >= cutoff},
    )
    earliest_centre = _full_centre(list(shared_record.world.days[:-1]))
    with patch.object(chain.ArrayPower, "under", wraps=chain.ArrayPower.under) as arrays_calls:
        cb_later = CentreBase(shared_record, later_centre, direct_share, day_idx)
        _ = cb_later.base
        assert arrays_calls.call_count == 1
        cb_later_hit = CentreBase(shared_record, later_centre, direct_share, day_idx)
        _ = cb_later_hit.base
        assert arrays_calls.call_count == 1
        cb_earliest = CentreBase(shared_record, earliest_centre, direct_share, day_idx)
        _ = cb_earliest.base
        assert arrays_calls.call_count == 2

    _assert_centre_base_bits(
        cb_later,
        CentreBase(BaseRecord(gapped_inputs), later_centre, direct_share, day_idx),
        day_idx,
    )
    _assert_centre_base_bits(
        cb_earliest,
        CentreBase(BaseRecord(gapped_inputs), earliest_centre, direct_share, day_idx),
        day_idx,
    )


def _reachable_instances(root: object, target_types: tuple[type, ...]) -> list[object]:
    seen: set[int] = {id(root)}
    queue: deque[object] = deque([root])
    found: list[object] = []
    while queue:
        current = queue.popleft()
        if isinstance(current, target_types):
            found.append(current)
        if isinstance(current, (str, bytes, int, float, np.ndarray)):
            continue
        for child in gc.get_referents(current):
            if isinstance(child, type):
                continue
            child_id = id(child)
            if child_id not in seen:
                seen.add(child_id)
                queue.append(child)
    return found


def test_record_physics_holds_zero_reference_cycle_and_frees_immediately_on_del(
    horizon_inputs: MethodInput, full_centre: CentreWeather
) -> None:
    gc.collect()

    def build_and_inspect() -> tuple[weakref.ReferenceType[BaseRecord], weakref.ReferenceType[Any]]:
        record = BaseRecord(horizon_inputs)
        forecast = centre_forecast(OPEN_BLEND_V7, record, full_centre, TOMORROW)
        assert forecast.status == "issued"
        physics = _RECORD_PHYSICS[record]
        assert physics.recent is not None
        assert physics.sky is not None
        assert physics.power_by_share is not None
        assert physics.met_office is not None
        assert _reachable_instances(physics, (BaseRecord, _Recent)) == []
        return weakref.ref(record), weakref.ref(physics)

    was_enabled = gc.isenabled()
    gc.disable()
    try:
        record_ref, physics_ref = build_and_inspect()
        # With zero reference cycle, CPython reference counting frees both objects immediately
        # when `build_and_inspect` returns, before any cyclic `gc.collect()` runs.
        assert record_ref() is None
        assert physics_ref() is None
    finally:
        if was_enabled:
            gc.enable()
    gc.collect()
    assert record_ref() is None
    assert physics_ref() is None


def test_concurrent_threads_sharing_and_replacing_slots_match_fresh_records_bit_for_bit(
    horizon_inputs: MethodInput, full_centre: CentreWeather
) -> None:
    shared_record = BaseRecord(horizon_inputs)
    _ = shared_record.chains
    tomorrow_idx = shared_record.world.days.index(TOMORROW)
    after_idx = shared_record.world.days.index(AFTER)
    served_share = centre_net(SERVED_FIT).direct_share
    alt_share = np.clip(served_share * 0.75, 0.0, 1.0)
    alt_centre = replace(full_centre, weathernext={})

    def run_alt_share(rec: BaseRecord) -> DayForecast:
        _assert_centre_base_bits(
            CentreBase(rec, full_centre, alt_share, tomorrow_idx),
            CentreBase(BaseRecord(horizon_inputs), full_centre, alt_share, tomorrow_idx),
            tomorrow_idx,
        )
        return centre_forecast(OPEN_BLEND_V7, rec, full_centre, TOMORROW)

    def run_own_record(_rec: BaseRecord) -> DayForecast:
        own = BaseRecord(horizon_inputs)
        _assert_centre_base_bits(
            CentreBase(own, full_centre, served_share, after_idx),
            CentreBase(BaseRecord(horizon_inputs), full_centre, served_share, after_idx),
            after_idx,
        )
        return centre_forecast(OPEN_BLEND_V7, own, full_centre, AFTER, needs_a_run=False)

    tasks: tuple[Callable[[BaseRecord], DayForecast], ...] = (
        lambda rec: centre_forecast(OPEN_BLEND_V7, rec, full_centre, TOMORROW),
        lambda rec: centre_forecast(OPEN_BLEND_V7, rec, full_centre, AFTER, needs_a_run=False),
        lambda rec: centre_forecast(OPEN_BLEND_V6, rec, alt_centre, TOMORROW),
        lambda rec: centre_forecast(OPEN_BLEND_V7, rec, alt_centre, TOMORROW),
        run_alt_share,
        run_own_record,
    )
    expected = [
        centre_forecast(OPEN_BLEND_V7, BaseRecord(horizon_inputs), full_centre, TOMORROW),
        centre_forecast(
            OPEN_BLEND_V7, BaseRecord(horizon_inputs), full_centre, AFTER, needs_a_run=False
        ),
        centre_forecast(OPEN_BLEND_V6, BaseRecord(horizon_inputs), alt_centre, TOMORROW),
        centre_forecast(OPEN_BLEND_V7, BaseRecord(horizon_inputs), alt_centre, TOMORROW),
        centre_forecast(OPEN_BLEND_V7, BaseRecord(horizon_inputs), full_centre, TOMORROW),
        centre_forecast(
            OPEN_BLEND_V7, BaseRecord(horizon_inputs), full_centre, AFTER, needs_a_run=False
        ),
    ]

    workers = len(tasks)
    barrier = Barrier(workers, timeout=30.0)

    def worker(slot: int) -> list[DayForecast]:
        barrier.wait()
        return [tasks[(slot + step) % workers](shared_record) for step in range(3)]

    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = [pool.submit(worker, slot) for slot in range(workers)]
        results = [future.result(timeout=60.0) for future in futures]

    for slot, slot_results in enumerate(results):
        for step, actual in enumerate(slot_results):
            assert isinstance(actual, BasedDay)
            assert actual.uncapped_mw is not None
            _assert_forecast_bits(actual, expected[(slot + step) % workers])
