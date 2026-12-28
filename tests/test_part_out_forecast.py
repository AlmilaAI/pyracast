"""What a forecast says of a day on which stations or panels are out."""

import json
from dataclasses import replace
from datetime import UTC, date, timedelta
from itertools import pairwise
from typing import Any

import numpy as np
import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from pyracast.forecast_method.contract import DayForecast, FloatArray, MethodInput
from pyracast.incidents.capacity_timeline import PartialOutage, capacity_timeline
from pyracast.local_time import local_day_bounds
from pyracast.method_forecasts.calculation import Calculation
from pyracast.method_forecasts.inputs import Prepared
from pyracast.method_forecasts.issue import compute
from pyracast.method_forecasts.part_out import DayWithoutLosses, PartOutDay, recorded_stages
from pyracast.plants.capacity import Row
from pyracast.shared_correction.centre_version import OPEN_BLEND_V7
from pyracast.shared_correction.part_out import PartInService, WholeHour
from tests.support.shared_correction import AC_MW, DC_MW, invented_plant

SUMMER = date(2026, 6, 20)
DAY = timedelta(days=1)
STATIONS = 28
BASE_ALONE = Calculation(OPEN_BLEND_V7, corrected=False)


def out(first: date, *stations: int, until: date | None = None, **values: Any) -> PartialOutage:
    zone = "Europe/Istanbul"
    loss = PartialOutage(
        local_day_bounds(first, zone)[0],
        None if until is None else local_day_bounds(until, zone)[0],
        frozenset(stations),
        None,
    )
    return replace(loss, **values)


def prepared(inputs: MethodInput, *losses: PartialOutage, ac_mw: float | None = None) -> Prepared:
    """As `prepare` builds it: the plant's facts already hold the losses."""
    from pyracast.incidents.capacity_in_service import dated_facts_in_service

    first = inputs.plant.facts_by_date[0].first_day
    rows = (Row(1, first, AC_MW, DC_MW, STATIONS, inverter_capacity_mw=ac_mw),)
    zone = inputs.plant.timezone
    facts = dated_facts_in_service(rows, losses, zone, "net_export")
    return Prepared(
        replace(inputs, plant=replace(inputs.plant, facts_by_date=facts)),
        {},
        {},
        {},
        0,
        capacity_periods=capacity_timeline(rows, losses, zone).periods,
    )


def forecast(
    inputs: MethodInput, *losses: PartialOutage, ac_mw: float | None = None
) -> DayForecast:
    (day,) = compute(BASE_ALONE, prepared(inputs, *losses, ac_mw=ac_mw), inputs.target_days)
    assert isinstance(day, DayForecast)
    return day


def mw(day: DayForecast) -> FloatArray:
    return np.array([hour.power_mw for hour in day.hours], np.float64)


@pytest.fixture(scope="module")
def plant() -> MethodInput:
    return invented_plant((SUMMER,), 69)


def test_a_loss_is_laid_over_the_whole_plants_day_and_keeps_that_day_beside_it(
    plant: MethodInput,
) -> None:
    whole = forecast(plant)

    day = forecast(plant, out(SUMMER, 1, 2, 3, 4))

    assert isinstance(day, PartOutDay)
    assert [hour.power_mw for hour in day.without_losses.whole.hours] == mw(whole).tolist()
    np.testing.assert_allclose(mw(day), mw(whole) * 24 / 28, rtol=1e-12)
    assert day.diagnostics == whole.diagnostics


def test_no_station_more_makes_the_forecast_jump(plant: MethodInput) -> None:
    whole = mw(forecast(plant)).sum()

    totals = [
        mw(forecast(plant, out(SUMMER, *range(1, count + 1)), ac_mw=1.1 * AC_MW)).sum()
        for count in range(1, STATIONS)
    ]

    steps = [before - after for before, after in pairwise([whole, *totals])]
    assert min(steps) >= 0
    assert max(steps) <= 1.2 * whole / STATIONS
    assert totals[-1] == pytest.approx(whole / STATIONS, rel=0.1)


def test_panels_out_leave_the_hours_at_the_limit_more_than_their_share(plant: MethodInput) -> None:
    whole = forecast(plant)

    day = forecast(plant, out(SUMMER, panels_mw=0.9 * DC_MW))

    assert (mw(day) <= mw(whole)).all()
    assert (mw(day) >= 0.9 * mw(whole) - 1e-12).all()
    noon = mw(whole).argmax()
    assert mw(day)[noon] == mw(whole)[noon] == pytest.approx(AC_MW)


def test_only_the_hours_of_the_loss_change(plant: MethodInput) -> None:
    noon = local_day_bounds(SUMMER, "Europe/Istanbul")[0] + timedelta(hours=12)
    whole = mw(forecast(plant))

    left = mw(forecast(plant, out(SUMMER, 1, 2, 3, 4, starts_at=noon)))

    assert left[:12].tobytes() == whole[:12].tobytes()
    np.testing.assert_allclose(left[12:], whole[12:] * 24 / 28, rtol=1e-12)


def test_the_past_of_a_long_loss_stays_what_it_was(plant: MethodInput) -> None:
    """Readings of a plant without some stations teach the whole plant, not a poorer one."""
    first = SUMMER - 30 * DAY
    zone = plant.plant.timezone
    start = local_day_bounds(first, zone)[0]
    readings = tuple(
        replace(hour, energy_mwh=hour.energy_mwh * 21 / 28) if hour.start >= start else hour
        for hour in plant.meter
    )

    day = forecast(replace(plant, meter=readings), out(first, *range(1, 8)), ac_mw=AC_MW)

    np.testing.assert_allclose(mw(day), 0.75 * mw(forecast(plant)), rtol=0, atol=0.02 * AC_MW)


def test_a_loss_that_should_end_before_the_day_leaves_the_whole_day_ready_for_it(
    plant: MethodInput,
) -> None:
    day = forecast(plant, out(SUMMER - 5 * DAY, 1, until=SUMMER))

    assert isinstance(day, PartOutDay)
    assert set(day.parts) == {None}
    assert mw(day).tolist() == [hour.power_mw for hour in day.without_losses.whole.hours]


def test_two_days_with_a_loss_take_one_calculation_of_the_plant() -> None:
    inputs = invented_plant((SUMMER, SUMMER + DAY), 69)
    held = prepared(inputs, out(SUMMER, 1))

    assert held.record_for(SUMMER) is held.record_for(SUMMER + DAY)
    assert prepared(inputs).record_for(SUMMER) is not held.record_for(SUMMER)


def test_a_reading_of_the_first_day_stays_one_of_a_smaller_plant() -> None:
    """Today can be read by the time the day after tomorrow is forecast."""
    inputs = invented_plant((SUMMER, SUMMER + 2 * DAY), 69)
    start = local_day_bounds(SUMMER, inputs.plant.timezone)[0]
    read = replace(inputs.meter[-1], start=start + timedelta(hours=12))
    held = prepared(replace(inputs, meter=(*inputs.meter, read)), out(SUMMER, 1))

    later = held.record_for(SUMMER + 2 * DAY)

    assert later is not held.record_for(SUMMER)
    panels = {fact.first_day: fact.dc_mw for fact in later.inputs.plant.facts_by_date}
    assert panels[SUMMER] == pytest.approx(DC_MW * 27 / 28)
    assert panels[SUMMER + 2 * DAY] == DC_MW


@pytest.mark.parametrize(
    ("steps", "power", "part", "left"),
    [
        # Cut at the limit all hour: a loss of a tenth of the panels costs nothing.
        ((12.0,) * 12, 10.0, PartInService(0.9, 10.0), 10.0),
        ((12.0,) * 12, 8.0, PartInService(0.9, 10.0), 8.0),
        # Below the limit all hour: the share of the panels.
        ((8.0,) * 12, 6.0, PartInService(0.5, 10.0), 3.0),
        # Half the hour at the limit.
        ((12.0,) * 6 + (8.0,) * 6, 9.0, PartInService(0.5, 10.0), 5.0),
        # The inverters left are the limit.
        ((12.0,) * 12, 10.0, PartInService(0.9, 7.0), 7.0),
        # No base, or one of dawn alone: the share of the panels.
        ((), 6.0, PartInService(0.5, 10.0), 3.0),
        ((-1.0,) * 11 + (0.5,), 1.0, PartInService(0.5, 10.0), 0.5),
        ((), None, PartInService(0.5, 10.0), None),
    ],
)
def test_an_hour_keeps_its_share_of_what_the_base_keeps(
    steps: tuple[float, ...], power: float | None, part: PartInService, left: float | None
) -> None:
    assert WholeHour(power, steps).left_by(part, 10.0) == pytest.approx(left)


def test_a_loss_that_costs_nothing_keeps_the_figure_to_the_last_bit() -> None:
    steps = (12.0,) * 7 + (9.0,) * 5
    for tenth in range(1, 100):
        power = tenth / 10
        assert WholeHour(power, steps).left_by(PartInService(1.0, 10.0), 10.0) == power


def test_the_whole_day_comes_back_from_storage_to_the_last_bit(plant: MethodInput) -> None:
    day = forecast(plant, out(SUMMER, 1))
    assert isinstance(day, PartOutDay)
    stored = json.loads(json.dumps(recorded_stages(day)))
    assert DayWithoutLosses.recorded(stored) == day.without_losses


def test_a_station_takes_its_part_of_the_limit_where_no_inverter_power_is_recorded(
    plant: MethodInput,
) -> None:
    def limit(*losses: PartialOutage, ac_mw: float | None = None) -> float:
        day = forecast(plant, *losses, ac_mw=ac_mw)
        assert isinstance(day, PartOutDay)
        (part,) = set(day.parts)
        assert isinstance(part, PartInService)
        return part.limit_mw

    assert limit(out(SUMMER, 1, 2)) == pytest.approx(AC_MW * 26 / 28)
    assert limit(out(SUMMER, 1), out(SUMMER, 1, 2)) == pytest.approx(AC_MW * 26 / 28)
    assert limit(out(SUMMER, panels_mw=0.5 * DC_MW)) == AC_MW
    assert limit(out(SUMMER, 1), ac_mw=1.1 * AC_MW) == AC_MW


def test_a_loss_ending_mid_hour_counts_by_the_minute_and_leaves_other_hours_bit_equal(
    plant: MethodInput,
) -> None:
    day_start = local_day_bounds(SUMMER, "Europe/Istanbul")[0]
    whole = mw(forecast(plant))
    full_loss = mw(forecast(plant, out(SUMMER, 1, 2, 3, 4)))

    # 4 of 28 stations out from 10:20 to 12:45.
    partial = PartialOutage(
        day_start + timedelta(hours=10, minutes=20),
        day_start + timedelta(hours=12, minutes=45),
        frozenset({1, 2, 3, 4}),
        None,
    )
    left = mw(forecast(plant, partial))

    assert left[:10].tobytes() == whole[:10].tobytes()
    assert left[13:].tobytes() == whole[13:].tobytes()
    assert left[10] == pytest.approx((20 * whole[10] + 40 * full_loss[10]) / 60, rel=1e-12)
    assert left[11] == pytest.approx(full_loss[11], rel=1e-12)
    assert left[12] == pytest.approx((45 * full_loss[12] + 15 * whole[12]) / 60, rel=1e-12)


def test_overlapping_losses_each_count_for_their_own_hours_and_never_double_count_a_station(
    plant: MethodInput,
) -> None:
    day_start = local_day_bounds(SUMMER, "Europe/Istanbul")[0]
    whole = mw(forecast(plant))
    out_12 = mw(forecast(plant, out(SUMMER, 1, 2)))
    out_123 = mw(forecast(plant, out(SUMMER, 1, 2, 3)))
    out_23 = mw(forecast(plant, out(SUMMER, 2, 3)))

    first = PartialOutage(
        day_start + timedelta(hours=9),
        day_start + timedelta(hours=13),
        frozenset({1, 2}),
        None,
    )
    second = PartialOutage(
        day_start + timedelta(hours=11, minutes=30),
        day_start + timedelta(hours=15),
        frozenset({2, 3}),
        None,
    )
    left = mw(forecast(plant, first, second))

    assert left[:9].tobytes() == whole[:9].tobytes()
    assert left[15:].tobytes() == whole[15:].tobytes()
    assert left[9] == pytest.approx(out_12[9], rel=1e-12)
    assert left[10] == pytest.approx(out_12[10], rel=1e-12)
    assert left[11] == pytest.approx(0.5 * out_12[11] + 0.5 * out_123[11], rel=1e-12)
    assert left[12] == pytest.approx(out_123[12], rel=1e-12)
    assert left[13] == pytest.approx(out_23[13], rel=1e-12)
    assert left[14] == pytest.approx(out_23[14], rel=1e-12)


def test_ten_overlapping_losses_with_shared_station_stay_bounded_and_count_each_station_once(
    plant: MethodInput,
) -> None:
    day_start = local_day_bounds(SUMMER, "Europe/Istanbul")[0]
    whole = mw(forecast(plant))
    # Ten records; station 1 appears in three of them.
    losses = tuple(
        PartialOutage(
            day_start + timedelta(hours=7 + idx),
            day_start + timedelta(hours=10 + idx),
            frozenset({1, idx + 2}) if idx < 3 else frozenset({idx + 2}),
            None,
        )
        for idx in range(10)
    )
    left = mw(forecast(plant, *losses))

    assert (left <= whole + 1e-12).all()
    assert (left <= AC_MW + 1e-12).all()
    assert left[:7].tobytes() == whole[:7].tobytes()
    assert left[19:].tobytes() == whole[19:].tobytes()
    # At hour 9, records 0 ({1,2}), 1 ({1,3}), 2 ({1,4}) are active -> 4 distinct stations out.
    expected_h9 = mw(forecast(plant, out(SUMMER, 1, 2, 3, 4)))[9]
    assert left[9] == pytest.approx(expected_h9, rel=1e-12)


@pytest.mark.parametrize(
    ("dst_day", "expected_hours"),
    [(date(2026, 3, 29), 23), (date(2026, 10, 25), 25)],
    ids=["spring_23h", "autumn_25h"],
)
def test_partial_loss_hours_handle_23_and_25_hour_dst_days(
    dst_day: date, expected_hours: int
) -> None:
    zone = "Europe/Berlin"
    inputs = invented_plant((dst_day,), 69, timezone=zone)
    start, _ = local_day_bounds(dst_day, zone)
    whole_day = forecast(inputs)
    whole = mw(whole_day)
    assert len(whole) == expected_hours
    midnight = start + timedelta(hours=expected_hours)
    grid = PartialOutage(start, midnight, frozenset(), None, grid_limit_mw=0)
    assert mw(forecast(inputs, grid)).tolist() == [0] * expected_hours
    assert (
        mw(forecast(inputs, replace(grid, starts_at=midnight, ends_at=None))).tobytes()
        == whole.tobytes()
    )

    loss = PartialOutage(
        start + timedelta(hours=9),
        start + timedelta(hours=11, minutes=30),
        frozenset({1, 2, 3, 4}),
        None,
    )
    full_loss = mw(forecast(inputs, PartialOutage(start, None, frozenset({1, 2, 3, 4}), None)))
    left = mw(forecast(inputs, loss))

    assert len(left) == expected_hours
    assert left[:9].tobytes() == whole[:9].tobytes()
    assert left[12:].tobytes() == whole[12:].tobytes()
    assert left[9] == pytest.approx(full_loss[9], rel=1e-12)
    assert left[10] == pytest.approx(full_loss[10], rel=1e-12)
    assert left[11] == pytest.approx(0.5 * full_loss[11] + 0.5 * whole[11], rel=1e-12)


def test_a_past_day_target_with_intraday_loss_is_calculated_by_the_minute(
    plant: MethodInput,
) -> None:
    past_target = SUMMER - 5 * DAY
    past_inputs = invented_plant((past_target,), 69)
    day_start = local_day_bounds(past_target, past_inputs.plant.timezone)[0]
    whole = mw(forecast(past_inputs))
    full_day = mw(forecast(past_inputs, out(past_target, 1, 2, 3, 4)))
    loss = PartialOutage(
        day_start + timedelta(hours=10, minutes=15),
        day_start + timedelta(hours=12, minutes=45),
        frozenset({1, 2, 3, 4}),
        None,
    )
    left = mw(forecast(past_inputs, loss))

    assert left[:10].tobytes() == whole[:10].tobytes()
    assert left[13:].tobytes() == whole[13:].tobytes()
    assert left[10] == pytest.approx(0.25 * whole[10] + 0.75 * full_day[10], rel=1e-12)
    assert left[11] == pytest.approx(full_day[11], rel=1e-12)
    assert left[12] == pytest.approx(0.75 * full_day[12] + 0.25 * whole[12], rel=1e-12)


def test_a_past_day_with_an_intraday_loss_adjusts_only_those_hours_in_history(
    plant: MethodInput,
) -> None:
    past_day = SUMMER - 5 * DAY
    past_start = local_day_bounds(past_day, plant.plant.timezone)[0]
    loss = PartialOutage(
        past_start + timedelta(hours=10),
        past_start + timedelta(hours=12, minutes=30),
        frozenset({1, 2, 3, 4}),
        None,
    )
    held = prepared(plant, loss, ac_mw=AC_MW)
    world = held.record_for(SUMMER).world
    day_idx = world.days.index(past_day)
    hours = world.day_index == day_idx
    dc = world.dc_mw[hours]
    cap = world.cap_mw[hours]

    reduced_dc = DC_MW * 24 / 28
    reduced_cap = AC_MW * 24 / 28
    np.testing.assert_allclose(dc[:10], DC_MW)
    np.testing.assert_allclose(dc[10:12], reduced_dc)
    assert dc[12] == pytest.approx(0.5 * reduced_dc + 0.5 * DC_MW)
    np.testing.assert_allclose(dc[13:], DC_MW)
    np.testing.assert_allclose(cap[:10], AC_MW)
    np.testing.assert_allclose(cap[10:12], reduced_cap)
    assert cap[12] == pytest.approx(0.5 * reduced_cap + 0.5 * AC_MW)
    np.testing.assert_allclose(cap[13:], AC_MW)

    # Whole target day is unaffected by the past day's loss.
    target_idx = world.days.index(SUMMER)
    np.testing.assert_allclose(world.dc_mw[world.day_index == target_idx], DC_MW)
    np.testing.assert_allclose(world.cap_mw[world.day_index == target_idx], AC_MW)


def test_past_day_station_loss_scales_connection_limit_when_inverter_power_is_missing(
    plant: MethodInput,
) -> None:
    past_day = SUMMER - 5 * DAY
    past_start = local_day_bounds(past_day, plant.plant.timezone)[0]
    half_stations = frozenset(range(1, 15))
    loss = PartialOutage(
        past_start + timedelta(hours=9),
        past_start + timedelta(hours=11, minutes=30),
        half_stations,
        None,
    )
    held = prepared(plant, loss, ac_mw=None)
    grid = replace(loss, stations=frozenset(), grid_limit_mw=0)
    limited = prepared(plant, loss, grid, ac_mw=None)
    assert limited.inverter_ac == held.inverter_ac
    assert limited.panel_dc == held.panel_dc
    world = limited.record_for(SUMMER).world
    day_idx = world.days.index(past_day)
    cap = world.cap_mw[world.day_index == day_idx]

    assert cap[8] == pytest.approx(AC_MW)
    assert cap[9] == pytest.approx(AC_MW / 2.0)
    assert cap[10] == pytest.approx(AC_MW / 2.0)
    assert cap[11] == pytest.approx(0.75 * AC_MW)
    assert cap[12] == pytest.approx(AC_MW)


def test_mid_hour_partial_loss_preserves_quarter_caps(plant: MethodInput) -> None:
    from pyracast.forecast_method.contract import DatedFacts
    from pyracast.method_forecasts.part_out import (
        limits_mw,
        parts_in_service,
        quarter_part_profile,
    )
    from pyracast.plants.quarter_forecast import capped_quarter_energies
    from pyracast.shared_correction.part_out import WholeHour, WholePlantDay

    day_start = local_day_bounds(SUMMER, plant.plant.timezone)[0]
    row = Row(1, SUMMER, 100.0, DC_MW, STATIONS, inverter_capacity_mw=None)
    half_stations = frozenset(range(1, 15))
    loss = PartialOutage(
        day_start + timedelta(hours=9),
        day_start + timedelta(hours=9, minutes=30),
        half_stations,
        None,
    )
    timeline = capacity_timeline((row,), (loss,), plant.plant.timezone)
    hour_start = day_start + timedelta(hours=9)
    cap_mw = 100.0
    parts = parts_in_service(timeline, (hour_start,), cap_mw)
    whole = WholePlantDay(cap_mw, (WholeHour(100.0, ()),))
    q_caps, q_weights = quarter_part_profile(whole, parts)
    allocated = capped_quarter_energies(
        plant.plant.site,
        DatedFacts(SUMMER, row.dc_capacity_mw, cap_mw),
        plant.plant.layouts_by_date[0],
        np.array([np.datetime64(hour_start.astimezone(UTC).replace(tzinfo=None), "s")]),
        np.array([75.0], dtype=np.float64),
        limits_mw(parts, cap_mw),
        quarter_caps_mw=q_caps,
        quarter_weights=q_weights,
    )
    np.testing.assert_allclose(allocated[0], [12.5, 12.5, 25.0, 25.0], atol=1e-12)


def test_whole_hour_and_sliced_quarter_steps_cover_mid_quarter_edges() -> None:
    from datetime import UTC, datetime, timedelta

    from pyracast.method_forecasts.part_out import (
        _split_quarter_interval,
        limits_mw,
        sliced_quarter_steps,
    )
    from pyracast.plants.numerics import PowerInterval
    from pyracast.shared_correction.part_out import (
        PartInService,
        PartSlice,
        WholeHour,
        WholePlantDay,
    )

    part = PartInService(panel_share=0.5, limit_mw=50.0)
    hour = WholeHour(80.0, ())
    assert (
        WholeHour(None, ()).left_by_hour((PartSlice(timedelta(minutes=60), part),), 100.0) is None
    )
    assert hour.left_by_hour((), 100.0) == 80.0
    assert hour.left_by_hour((PartSlice(timedelta(minutes=60), None),), 100.0) == 80.0
    assert hour.left_by_hour((PartSlice(timedelta(minutes=60), part),), 100.0) == 40.0
    assert (
        WholeHour(0.0, ()).left_by_hour(
            (PartSlice(timedelta(minutes=30), part), PartSlice(timedelta(minutes=30), None)), 100.0
        )
        == 0.0
    )
    assert hour.slice_powers(part, 100.0) == ((timedelta(hours=1), 40.0, 50.0),)
    assert hour.slice_powers((), 100.0) == ((timedelta(hours=1), 80.0, 100.0),)
    assert limits_mw(((),), 100.0).tolist() == [100.0]

    h0 = datetime(2026, 7, 1, 6, 0, tzinfo=UTC)
    quarters = tuple(
        PowerInterval(h0 + timedelta(minutes=15 * i), h0 + timedelta(minutes=15 * (i + 1)), 60.0)
        for i in range(4)
    )
    whole = WholePlantDay(100.0, (hour,))
    # Non-split early return.
    assert sliced_quarter_steps(quarters, whole, (None,), (h0,)) == quarters
    # Mid-quarter edge at 06:20 splits [06:15, 06:30) into 5 min (300s) + 10 min (600s).
    split_parts = (
        (PartSlice(timedelta(minutes=20), part), PartSlice(timedelta(minutes=40), None)),
    )
    sliced = sliced_quarter_steps(quarters, whole, split_parts, (h0,))
    assert len(sliced) == 5
    assert sliced[1].start == h0 + timedelta(minutes=15)
    assert sliced[1].end == h0 + timedelta(minutes=20)
    assert sliced[2].start == h0 + timedelta(minutes=20)
    assert sliced[2].end == h0 + timedelta(minutes=30)
    assert sliced[1].power_mw is not None
    assert sliced[2].power_mw is not None
    assert sliced[1].power_mw * (300 / 3600) + sliced[2].power_mw * (600 / 3600) == pytest.approx(
        60.0 / 4.0
    )

    # _split_quarter_interval edge cases: missing power, zero weights, zero caps, clipping.
    q_none = PowerInterval(h0, h0 + timedelta(minutes=15), None)
    ov_base = [
        (h0, h0 + timedelta(minutes=5), 300.0, 0.0, 0.0),
        (h0 + timedelta(minutes=5), h0 + timedelta(minutes=15), 600.0, 0.0, 0.0),
    ]
    assert _split_quarter_interval(q_none, ov_base) == [q_none]
    q_zero = PowerInterval(h0, h0 + timedelta(minutes=15), 10.0)
    assert [p.power_mw for p in _split_quarter_interval(q_zero, ov_base)] == [0.0, 0.0]
    # Zero power weights fall back to caps.
    ov_caps = [
        (h0, h0 + timedelta(minutes=5), 300.0, 0.0, 20.0),
        (h0 + timedelta(minutes=5), h0 + timedelta(minutes=15), 600.0, 0.0, 40.0),
    ]
    res_caps = _split_quarter_interval(PowerInterval(h0, h0 + timedelta(minutes=15), 20.0), ov_caps)
    assert sum(
        (p.power_mw or 0.0) * (p.end - p.start).total_seconds() / 3600 for p in res_caps
    ) == pytest.approx(5.0)
    # Clipping first piece spills remaining energy to zero-weight second piece via its cap.
    ov_clip = [
        (h0, h0 + timedelta(minutes=5), 300.0, 100.0, 12.0),
        (h0 + timedelta(minutes=5), h0 + timedelta(minutes=15), 600.0, 0.0, 60.0),
    ]
    res_clip = _split_quarter_interval(PowerInterval(h0, h0 + timedelta(minutes=15), 20.0), ov_clip)
    assert res_clip[0].power_mw == pytest.approx(12.0)
    assert res_clip[1].power_mw == pytest.approx(24.0)
    # Clipped first piece with zero-cap free second piece hits w_sum <= 0 break.
    ov_dead_free = [
        (h0, h0 + timedelta(minutes=5), 300.0, 100.0, 12.0),
        (h0 + timedelta(minutes=5), h0 + timedelta(minutes=15), 600.0, 0.0, 0.0),
    ]
    res_dead = _split_quarter_interval(
        PowerInterval(h0, h0 + timedelta(minutes=15), 20.0), ov_dead_free
    )
    assert res_dead[0].power_mw == pytest.approx(12.0)
    assert res_dead[1].power_mw == pytest.approx(0.0)
    # Every piece clipped hits `not free` break.
    ov_all_clip = [
        (h0, h0 + timedelta(minutes=5), 300.0, 100.0, 10.0),
        (h0 + timedelta(minutes=5), h0 + timedelta(minutes=15), 600.0, 100.0, 10.0),
    ]
    res_all = _split_quarter_interval(
        PowerInterval(h0, h0 + timedelta(minutes=15), 50.0), ov_all_clip
    )
    assert [p.power_mw for p in res_all] == pytest.approx([10.0, 10.0])


@pytest.mark.parametrize(
    ("power", "share", "powers", "limit", "expected"),
    [
        (30, 1, (30, 30, 30, 30), 25, 25),
        (30, 1, (10, 10, 50, 50), 25, 17.5),
        (30, 0.5, (5, 5, 25, 25), 15, 10),
        (24, 1, (8, 8, 40, 40), 25, 16.5),
    ],
)
def test_grid_limit_clips_equipment_quarters_before_averaging(
    power: float, share: float, powers: tuple[float, ...], limit: float, expected: float
) -> None:
    from pyracast.method_forecasts.part_out import _grid_hour
    from pyracast.plants.numerics import PowerInterval
    from pyracast.solar import Daylight

    start = local_day_bounds(SUMMER, "UTC")[0] + timedelta(hours=12)
    end = start + timedelta(hours=1)
    daylight = Daylight(((start, end),), start, end, "normal")
    quarter = timedelta(minutes=15)
    supply = tuple(
        (i, PowerInterval(start + i * quarter, start + (i + 1) * quarter, mw))
        for i, mw in enumerate(powers)
    )
    hour = WholeHour(power, (10, 50))
    assert hour.left_by(PartInService(share, 100), 100) == sum(powers) / 4
    delivered = _grid_hour(
        100, PartInService(share, 100, limit), supply, daylight, np.array(powers) / 4, False
    )
    assert delivered is not None
    assert delivered.quarters_mwh == tuple(min(mw, limit) / 4 for mw in powers)
    assert hour.left_by_hour(delivered, 100) == expected


def test_grid_limits_preserve_missing_power_and_tighten_without_base_steps(
    plant: MethodInput,
) -> None:
    from pyracast.method_forecasts.part_out import forecast_parts
    from pyracast.shared_correction.part_out import WholePlantDay

    zone = plant.plant.timezone
    start = local_day_bounds(SUMMER, zone)[0] + timedelta(hours=12)
    row = Row(1, SUMMER, 100, DC_MW, STATIONS)
    assert WholeHour(30, (10, 50)).left_by(PartInService(1, 25), 100) == 25
    for steps in ((), (0.2, 0.5), (10.0, 50.0)):
        whole = WholePlantDay(100, (WholeHour(30, steps), WholeHour(None, ())))
        values = []
        for limit in (0, 5, 20, 25, 100):
            timeline = capacity_timeline((row,), (out(SUMMER, grid_limit_mw=limit),), zone)
            parts = forecast_parts(
                timeline, (start, start + timedelta(hours=1)), whole, plant.plant, SUMMER
            )
            energy, missing = whole.left_by(parts)
            assert missing is None
            assert energy is not None
            values.append(energy)
        assert values[0] == 0
        assert values[-1] == 30
        assert values == sorted(values)


@pytest.mark.parametrize("sunrise", [True, False])
def test_grid_clipping_respects_daylight(sunrise: bool) -> None:
    from pyracast.method_forecasts.part_out import (
        _grid_hour,
        parts_in_service,
        quarter_part_profile,
    )
    from pyracast.plants.numerics import PowerInterval
    from pyracast.shared_correction.part_out import WholePlantDay
    from pyracast.solar import Daylight

    start = local_day_bounds(SUMMER, "UTC")[0] + timedelta(hours=6 if sunrise else 18)
    end = start + timedelta(hours=1)
    split = start + timedelta(minutes=15 if sunrise else 45)
    lit, dark = ((split, end), (start, split)) if sunrise else ((start, split), (split, end))
    daylight = Daylight((lit,), *lit, "normal")
    whole = WholePlantDay(100, (WholeHour(2, ()),))

    def restricted(
        period: tuple[Any, Any], grid: float, window: Daylight = daylight
    ) -> tuple[float | None, FloatArray]:
        loss = PartialOutage(*period, frozenset(), None, grid_limit_mw=grid)
        timeline = capacity_timeline((Row(1, SUMMER, 100, 120, 2),), (loss,), "UTC")
        (states,) = parts_in_service(timeline, (start,), 100)
        powers = [0, 8 / 3, 8 / 3, 8 / 3] if sunrise else [8 / 3, 8 / 3, 8 / 3, 0]
        steps = tuple(
            PowerInterval(
                start + timedelta(minutes=q * 15), start + timedelta(minutes=(q + 1) * 15), power
            )
            for q, power in enumerate(powers)
        )
        parts = (
            _grid_hour(
                100,
                states,
                tuple(enumerate(steps)),
                window,
                np.array(powers) / 4,
                False,
            ),
        )
        if parts[0] is None:
            assert period == dark
            return whole.hours[0].power_mw, np.array(powers)
        return whole.left_by(parts)[0], quarter_part_profile(whole, parts)[0][0]

    energy, caps = restricted(lit, 0)
    assert energy == 0
    assert caps.tolist() == [0] * 4
    assert restricted(dark, 0)[0] == 2
    energy, caps = restricted(lit, 1)
    assert energy == 0.75
    assert caps.sum() / 4 == energy

    # Only a limit in daylight can cut the 2/3 MWh allocated to the edge quarter.
    shift = timedelta(minutes=15) - timedelta(seconds=18)
    shorter = (split + shift, end) if sunrise else (start, split - shift)
    energy, caps = restricted(dark, 0, Daylight((shorter,), *shorter, "normal"))
    assert energy == 2
    assert caps[1 if sunrise else 2] / 4 == 2 / 3
    energy, caps = restricted(shorter, 90, Daylight((shorter,), *shorter, "normal"))
    assert caps[1 if sunrise else 2] / 4 == 0.45
    assert energy == pytest.approx(0.45 + 2 * (2 / 3))


def test_overlapping_grid_maxima_do_not_scale_with_stations(plant: MethodInput) -> None:
    start = local_day_bounds(SUMMER, plant.plant.timezone)[0]
    limit = out(
        SUMMER,
        starts_at=start + timedelta(hours=10),
        ends_at=start + timedelta(hours=13),
        grid_limit_mw=5,
    )
    zero = replace(limit, starts_at=start + timedelta(hours=10, minutes=20), grid_limit_mw=0)
    station = out(SUMMER, 1)
    for ac in (None, AC_MW):
        baseline = mw(forecast(plant, station, ac_mw=ac))
        day = forecast(plant, limit, zero, station, ac_mw=ac)
        assert isinstance(day, PartOutDay)
        assert mw(day).tolist() == mw(forecast(plant, station, zero, limit, ac_mw=ac)).tolist()
        assert mw(day)[:10].tolist() == baseline[:10].tolist()
        assert mw(day)[10:13].tolist() == pytest.approx([5 / 3, 0, 0])
        assert mw(day)[13:].tolist() == baseline[13:].tolist()
        assert DayWithoutLosses.recorded(recorded_stages(day)) == day.without_losses


def _grid_quarters(plant: MethodInput, day: PartOutDay) -> tuple[FloatArray, FloatArray]:
    from pyracast.method_forecasts.computed_day import hourly_power
    from pyracast.method_forecasts.payloads import power_payload, quarter_figures
    from pyracast.plants.quarter_forecast import capped_quarter_energies

    starts = np.array(
        [np.datetime64(h.start.astimezone(UTC).replace(tzinfo=None), "s") for h in day.hours]
    )
    site = plant.plant
    args = (site.site, site.facts_by_date[-1], site.layouts_by_date[-1], starts)
    original = capped_quarter_energies(
        *args, mw(forecast(plant)), np.full(len(starts), float(AC_MW))
    )
    steps = hourly_power(day)
    capacity = Row(1, SUMMER, AC_MW, DC_MW, STATIONS)
    hourly = power_payload(steps, SUMMER, site, capacity, 60, "net_export")
    hourly.update(model_version="v", configuration={}, provenance={})
    result: Any = quarter_figures(
        hourly,
        steps,
        SUMMER,
        site,
        AC_MW,
        day.limits_mw,
        whole=day.without_losses.whole,
        parts=day.parts,
    )
    actual = np.array([row["energy_mwh"] for row in result["intervals"]])
    return original, actual.reshape(-1, 4)


def test_an_export_stop_and_a_full_stop_overlap_only_once(plant: MethodInput) -> None:
    from pyracast.method_forecasts.computed_day import hourly_power
    from pyracast.method_forecasts.part_out import sliced_quarter_steps
    from pyracast.method_forecasts.payloads import recorded_steps
    from pyracast.plants.method_outlook import _with_stop_slices
    from pyracast.plants.numerics import PowerInterval

    start = local_day_bounds(SUMMER, plant.plant.timezone)[0] + timedelta(hours=10)
    edge = start + timedelta(minutes=20)
    grid = out(SUMMER, starts_at=edge, ends_at=start + timedelta(hours=1), grid_limit_mw=0)
    day = forecast(plant, grid)
    steps = hourly_power(day)
    rows = recorded_steps(steps, day)
    pieces = _with_stop_slices(steps, rows, 60)
    assert pieces[10].start == start
    assert pieces[11].end == edge
    assert all(piece.power_mw == 0 for piece in pieces[12:15])
    assert pieces[14].end == start + timedelta(hours=1)
    assert isinstance(day, PartOutDay)
    original, actual = _grid_quarters(plant, day)
    np.testing.assert_array_equal(actual[:10], original[:10])
    np.testing.assert_array_equal(actual[11:], original[11:])
    assert actual[10].sum() == pytest.approx(mw(day)[10])
    shaped = tuple(
        PowerInterval(
            step.start + timedelta(minutes=15 * q),
            step.start + timedelta(minutes=15 * (q + 1)),
            float(4 * energy),
        )
        for step, values in zip(steps, actual, strict=True)
        for q, energy in enumerate(values)
    )
    overlaid = _with_stop_slices(shaped, rows, 15)
    assert overlaid == sliced_quarter_steps(
        shaped, day.without_losses.whole, day.parts, [step.start for step in steps]
    )
    assert overlaid[40] == shaped[40]
    assert overlaid[41].end == edge
    assert overlaid[41].power_mw == pytest.approx(actual[10, 1] * 12)
    assert overlaid[42].power_mw == 0
    assert _with_stop_slices(steps[:10], rows[:10], 60) == steps[:10]
    malformed: Any = []
    with pytest.raises(TypeError, match="grouped by hour"):
        _with_stop_slices(steps, rows, 60, malformed)
    slices = rows[10]["grid_slices"]
    assert isinstance(slices, list)
    for missing in (0, 1, len(slices) - 1):
        rows[10]["grid_slices"] = slices[:missing] + slices[missing + 1 :]
        with pytest.raises(ValueError, match="cover their hour"):
            _with_stop_slices(steps, rows, 60)


@pytest.mark.parametrize("limit", [69, 25])
def test_a_grid_limit_preserves_the_clear_sky_quarter_shape(plant: MethodInput, limit: int) -> None:
    start = local_day_bounds(SUMMER, plant.plant.timezone)[0]
    day = forecast(
        plant,
        out(
            SUMMER,
            starts_at=start + timedelta(hours=5),
            ends_at=start + timedelta(hours=9),
            grid_limit_mw=limit,
        ),
    )
    assert isinstance(day, PartOutDay)
    original, actual = _grid_quarters(plant, day)
    assert actual[5, 0] == 0
    if limit == 69:
        np.testing.assert_array_equal(actual, original)
    else:
        assert (actual[6] <= original[6]).all()
        assert actual[6].max() <= limit / 4
        assert actual[6].sum() == pytest.approx(mw(day)[6])


@pytest.mark.parametrize("minute", [0, 7, 20, 30, 48])
def test_tighter_grid_limits_never_move_energy_to_other_quarters(
    plant: MethodInput, minute: int
) -> None:
    start = local_day_bounds(SUMMER, plant.plant.timezone)[0]
    previous = None
    for ceiling in (69, 35, 25, 20, 10, 0):
        losses = tuple(
            out(
                SUMMER,
                starts_at=start + timedelta(hours=h, minutes=minute),
                ends_at=start + timedelta(hours=h + 1),
                grid_limit_mw=ceiling,
            )
            for h in (5, 6, 18, 19, 20)
        )
        day = forecast(plant, *losses)
        assert isinstance(day, PartOutDay)
        original, actual = _grid_quarters(plant, day)
        np.testing.assert_array_less(actual, (original if previous is None else previous) + 1e-12)
        np.testing.assert_allclose(actual.sum(axis=1), mw(day), atol=1e-12)
        np.testing.assert_allclose(
            actual[:, : minute // 15], original[:, : minute // 15], atol=1e-12
        )
        previous = actual
    expected = original[6, : minute // 15].sum()
    expected += original[6, minute // 15] * (minute % 15) / 15
    assert mw(day)[6] == pytest.approx(expected)


@pytest.mark.parametrize(("minute", "stop"), [(0, 30), (20, 30), (20, 37)])
@pytest.mark.parametrize("already_counted", [True, False])
def test_grid_stop_intersections_agree_at_issue_and_replay(
    plant: MethodInput,
    monkeypatch: pytest.MonkeyPatch,
    minute: int,
    stop: int,
    already_counted: bool,
) -> None:
    from pyracast.incidents.evidence import IncidentEvidence
    from pyracast.incidents.models import OutageEffect
    from pyracast.method_forecasts import other_figure, payloads
    from pyracast.plants import method_outlook
    from pyracast.plants.models import MethodIssue, PlantConfiguration

    start = local_day_bounds(SUMMER, plant.plant.timezone)[0] + timedelta(hours=6)
    end = start + timedelta(hours=1)
    now = start + timedelta(minutes=45)
    limit = out(SUMMER, starts_at=start + timedelta(minutes=minute), ends_at=end, grid_limit_mw=25)
    day = forecast(plant, limit)
    capacity = Row(1, SUMMER, AC_MW, DC_MW, STATIONS)
    site = plant.plant.site
    config = PlantConfiguration(
        pk=1,
        plant_id=1,
        revision=1,
        timezone=plant.plant.timezone,
        latitude=site.latitude,
        longitude=site.longitude,
    )
    incident = IncidentEvidence(
        1,
        1,
        1,
        now,
        "grid",
        "",
        "",
        start + timedelta(minutes=stop),
        end,
        OutageEffect.PLANT_STOPPED,
        (),
        None,
        1,
        None,
    )
    monkeypatch.setattr(payloads, "scenario_records", lambda *_: (incident,))
    monkeypatch.setattr(method_outlook, "capacity_for_source", lambda *_: capacity)
    monkeypatch.setattr(other_figure, "capacity_for_source", lambda *_: capacity)
    monkeypatch.setattr(other_figure, "dated_layouts", lambda *_: plant.plant.layouts_by_date)
    assert isinstance(day, PartOutDay)
    issued: Any = payloads.figures(day, plant.plant, capacity, config, "v", now, now, label=now)
    row = MethodIssue(configuration=config, target_date=SUMMER, steps=issued["steps"])
    steps = method_outlook._issue_steps(row.steps)
    before = issued["payloads"]["15"]["intervals"][24:28]
    expected = (
        sum(p["energy_mwh"] for p in before[: stop // 15])
        + before[stop // 15]["energy_mwh"] * (stop % 15) / 15
    )
    for resolution in (60, 15):
        key = str(resolution)
        replay = method_outlook.stops_laid_on(
            row, None, issued["payloads"][key], steps, (incident,), now
        )
        assert replay is not None
        count = 60 // resolution
        trial = other_figure.forecast_under_outages(
            row,
            None,
            losses=(limit,),
            stops=(incident,),
            resolution_minutes=resolution,
            now=now,
            day=day.without_losses if already_counted else replace(day.without_losses, losses=()),
            stored=(issued["payloads"][key], steps),
        )
        for result in (issued["outage_scenarios"][key]["result"], replay["result"], trial):
            values = result["intervals"][6 * count : 7 * count]
            assert sum(p["energy_mwh"] for p in values) == pytest.approx(expected)


def test_recorded_scenario_requires_a_valid_ceiling_only_for_grid_limits() -> None:
    from pyracast.incidents.evidence import decode_scenario_incident

    stored: dict[str, Any] = {
        "incident_id": 1,
        "revision_id": 2,
        "revision": 1,
        "recorded_at": "2026-06-20T06:10:00Z",
        "starts_at": "2026-06-20T06:00:00Z",
        "ends_at": None,
        "cancelled_at": None,
        "declared_configuration_id": 1,
        "kind": "grid",
        "title": "",
        "notes": "",
        "effect": "plant_stopped",
        "stations_out": [],
    }
    assert decode_scenario_incident(stored).grid_limit_mw is None
    with pytest.raises(ValueError, match="recorded effect"):
        decode_scenario_incident(stored | {"grid_limit_mw": 0})
    grid = stored | {"effect": "grid_limit"}
    with pytest.raises(ValueError, match="recorded effect"):
        decode_scenario_incident(grid)
    for value in (False, "0", -1, float("nan"), float("inf")):
        with pytest.raises(ValueError, match="Invalid grid limit"):
            decode_scenario_incident(grid | {"grid_limit_mw": value})
    assert decode_scenario_incident(grid | {"grid_limit_mw": 0}).grid_limit_mw == 0


def test_a_grid_limit_binds_even_when_the_hour_matches_supply_to_roundoff() -> None:
    from pyracast.method_forecasts.part_out import _grid_hour
    from pyracast.plants.numerics import PowerInterval
    from pyracast.solar import Daylight

    start = local_day_bounds(SUMMER, "UTC")[0] + timedelta(hours=12)
    end = start + timedelta(hours=1)
    daylight = Daylight(((start, end),), start, end, "normal")
    # Summing the pieces rounds one bit higher than converting 3300.6 MW seconds once.
    supply = [(0.18, 900), (0.27, 660), (1.91, 240), (1.82, 900), (0.96, 900)]
    cursor = start
    pieces = []
    for power, seconds in supply:
        stop = cursor + timedelta(seconds=seconds)
        pieces.append(
            ((cursor - start) // timedelta(minutes=15), PowerInterval(cursor, stop, power))
        )
        cursor = stop
    original = np.array([0.18, (0.27 * 660 + 1.91 * 240) / 900, 1.82, 0.96]) / 4
    result = _grid_hour(2, PartInService(1, 2, 1.5), pieces, daylight, original, True)
    assert result is not None
    assert result.quarters_mwh == (0.045, (0.27 * 660 + 1.5 * 240) / 3600, 0.375, 0.24)


def _issued_and_tried(
    plant: MethodInput, monkeypatch: pytest.MonkeyPatch, hour: int, *losses: PartialOutage
) -> list[float]:
    from math import fsum

    from pyracast.method_forecasts import other_figure, payloads
    from pyracast.plants import method_outlook
    from pyracast.plants.models import MethodIssue, PlantConfiguration

    day = forecast(plant, *losses)
    capacity = Row(1, SUMMER, AC_MW, DC_MW, STATIONS)
    site = plant.plant.site
    config = PlantConfiguration(
        pk=1,
        plant_id=1,
        revision=1,
        timezone=plant.plant.timezone,
        latitude=site.latitude,
        longitude=site.longitude,
    )
    now = day.hours[hour].start + timedelta(minutes=55)
    monkeypatch.setattr(payloads, "scenario_records", lambda *_: ())
    monkeypatch.setattr(other_figure, "capacity_for_source", lambda *_: capacity)
    monkeypatch.setattr(other_figure, "dated_layouts", lambda *_: plant.plant.layouts_by_date)
    issued: Any = payloads.figures(day, plant.plant, capacity, config, "v", now, now, label=now)
    results = issued["payloads"]
    assert set(results) == {"15", "60"}
    quarters = results["15"]["intervals"]
    assert len(quarters) == 96
    energies = [float(p["energy_mwh"]) for p in quarters[hour * 4 : hour * 4 + 4]]
    assert fsum(energies) == results["60"]["intervals"][hour]["energy_mwh"]
    if losses:
        recorded = DayWithoutLosses.recorded(issued["stages"])
        assert recorded is not None
        assert recorded.losses == losses
        row = MethodIssue(configuration=config, target_date=SUMMER, steps=issued["steps"])
        steps = method_outlook._issue_steps(row.steps)
        assert isinstance(row.steps, list)
        if "grid_slices" in row.steps[hour]:
            pieces = method_outlook._with_stop_slices(steps, row.steps, 60)
            start = steps[hour].start
            for quarter, expected in enumerate(energies):
                left = start + timedelta(minutes=quarter * 15)
                right = left + timedelta(minutes=15)
                replayed = fsum(
                    (piece.power_mw or 0) * ((piece.end - piece.start).total_seconds() / 3600)
                    for piece in pieces
                    if left <= piece.start < right
                )
                assert replayed == pytest.approx(expected, abs=1e-12)
        for resolution in (15, 60):
            result = results[str(resolution)]
            trial = other_figure.forecast_under_outages(
                row,
                None,
                losses=recorded.losses,
                stops=(),
                resolution_minutes=resolution,
                now=now,
                day=replace(recorded, losses=()),
                stored=(result, steps),
            )
            assert trial["intervals"] == result["intervals"]
    return energies


@pytest.mark.parametrize(
    ("hour", "minute", "returning"),
    [(6, 30, False), (18, 30, True), (6, 37, False), (18, 23, True)],
)
@pytest.mark.parametrize("panels", [True, False])
def test_a_loose_grid_limit_preserves_a_changing_plant(
    plant: MethodInput,
    monkeypatch: pytest.MonkeyPatch,
    hour: int,
    minute: int,
    returning: bool,
    panels: bool,
) -> None:
    start = local_day_bounds(SUMMER, plant.plant.timezone)[0] + timedelta(hours=hour)
    edge = start + timedelta(minutes=minute)
    loss = out(SUMMER, panels_mw=DC_MW / 2) if panels else out(SUMMER, *range(1, 15))
    loss = replace(
        loss,
        starts_at=start if returning else edge,
        ends_at=edge if returning else start + timedelta(hours=1),
    )
    limit = out(SUMMER, starts_at=loss.starts_at, ends_at=loss.ends_at, grid_limit_mw=30)
    equipment = _issued_and_tried(plant, monkeypatch, hour, loss)
    assert _issued_and_tried(plant, monkeypatch, hour, loss, limit) == equipment


def test_thirteen_limited_minutes_keep_all_quarters(
    plant: MethodInput, monkeypatch: pytest.MonkeyPatch
) -> None:
    start = local_day_bounds(SUMMER, plant.plant.timezone)[0] + timedelta(hours=15)
    limit = out(
        SUMMER,
        starts_at=start + timedelta(minutes=47),
        ends_at=start + timedelta(hours=1),
        grid_limit_mw=12.345,
    )
    original = _issued_and_tried(plant, monkeypatch, 15)
    actual = _issued_and_tried(plant, monkeypatch, 15, limit)
    assert actual[:3] == original[:3]
    assert actual[3] == pytest.approx(original[3] * 2 / 15 + 12.345 * 13 / 60)


def test_a_mid_hour_grid_limit_clips_only_the_remaining_quarters() -> None:
    from pyracast.method_forecasts.part_out import _grid_hour
    from pyracast.plants.numerics import PowerInterval
    from pyracast.shared_correction.part_out import PartSlice
    from pyracast.solar import Daylight

    start = local_day_bounds(SUMMER, "UTC")[0] + timedelta(hours=12)
    end = start + timedelta(hours=1)
    daylight = Daylight(((start, end),), start, end, "normal")
    hour = WholeHour(30, (10, 50))
    quarter = timedelta(minutes=15)
    for share, limit in [(1, 25), (0.5, 15)]:
        powers = np.array([30, 30, 30 * share, 30 * share])
        supply = tuple(
            PowerInterval(start + i * quarter, start + (i + 1) * quarter, float(power))
            for i, power in enumerate(powers)
        )
        states = (
            PartSlice(timedelta(minutes=30), None),
            PartSlice(timedelta(minutes=30), PartInService(share, 100, limit)),
        )
        delivered = _grid_hour(
            100, states, tuple(enumerate(supply)), daylight, powers / 4, share < 1
        )
        assert delivered is not None
        assert delivered.quarters_mwh == (7.5, 7.5, limit / 4, limit / 4)
        assert hour.left_by_hour(delivered, 100) == 15 + limit / 2


@pytest.mark.parametrize(
    ("hour", "return_minute"),
    [(7, None), (17, None), (17, 44), (17, 45), (17, 46)],
    ids=["sunrise", "sunset", "return-1744", "return-1745", "return-1746"],
)
@pytest.mark.parametrize("ceiling", [0, 0.01, 1])
def test_fractional_daylight_keeps_delivered_energy_in_its_source_quarter(
    monkeypatch: pytest.MonkeyPatch, hour: int, return_minute: int | None, ceiling: float
) -> None:
    from math import fsum

    from pyracast.incidents.evidence import IncidentEvidence
    from pyracast.incidents.models import OutageEffect
    from pyracast.method_forecasts import other_figure, payloads
    from pyracast.plants import method_outlook
    from pyracast.plants.models import MethodIssue, PlantConfiguration
    from pyracast.solar import daylight_window

    target = date(2026, 2, 21) if hour == 7 else date(2026, 1, 11)
    plant = invented_plant((target,), 69)
    site, zone = plant.plant.site, plant.plant.timezone
    start = local_day_bounds(target, zone)[0] + timedelta(hours=hour)
    end = start + timedelta(hours=1)
    now = start + timedelta(minutes=55)
    (lit,) = daylight_window(target, zone, site.latitude, site.longitude).windows
    assert any(start < edge < end and edge.microsecond for edge in lit)
    limit = out(target, starts_at=start, ends_at=end, grid_limit_mw=ceiling)
    losses: tuple[PartialOutage, ...] = (limit,)
    if return_minute is not None:
        stations = out(
            target,
            *range(1, STATIONS),
            starts_at=start,
            ends_at=start + timedelta(minutes=return_minute),
        )
        losses = (stations, limit)
    day = forecast(plant, *losses)
    assert isinstance(day, PartOutDay)
    capacity = Row(1, target, AC_MW, DC_MW, STATIONS)
    config = PlantConfiguration(
        pk=1,
        plant_id=1,
        revision=1,
        timezone=zone,
        latitude=site.latitude,
        longitude=site.longitude,
    )
    if return_minute is None:
        stop_at = start + timedelta(minutes=37 if hour == 7 else 17)
        resume = end
    else:
        stop_at = start + timedelta(minutes=10)
        resume = start + timedelta(minutes=20)
    stop = IncidentEvidence(
        1, 1, 1, now, "grid", "", "", stop_at, resume, OutageEffect.PLANT_STOPPED, (), None, 1, None
    )
    monkeypatch.setattr(payloads, "scenario_records", lambda *_: (stop,))
    monkeypatch.setattr(method_outlook, "capacity_for_source", lambda *_: capacity)
    monkeypatch.setattr(other_figure, "capacity_for_source", lambda *_: capacity)
    monkeypatch.setattr(other_figure, "dated_layouts", lambda *_: plant.plant.layouts_by_date)
    issued: Any = payloads.figures(day, plant.plant, capacity, config, "v", now, now, label=now)
    row = MethodIssue(configuration=config, target_date=target, steps=issued["steps"])
    steps = method_outlook._issue_steps(row.steps)
    pieces = method_outlook._issue_steps(issued["steps"][hour]["grid_slices"])
    results = issued["payloads"]
    assert set(results) == {"15", "60"}
    values = [item["energy_mwh"] for item in results["15"]["intervals"][4 * hour : 4 * hour + 4]]
    assert fsum(values) == results["60"]["intervals"][hour]["energy_mwh"]
    if hour == 7:
        assert values[2:] == [ceiling / 4, ceiling / 4]
    if return_minute == 45:
        # The equipment forecast carries a residual in the entirely dark quarter.
        assert values[-1] == pytest.approx(0.018023940868107102)
        assert fsum(values[:3]) == pytest.approx(ceiling * (lit[1] - start).total_seconds() / 3600)
    stopped = []
    for q, value in enumerate(values):
        left = start + timedelta(minutes=15 * q)
        right = left + timedelta(minutes=15)
        group = [p for p in pieces if left <= p.start < right]
        assert group[0].start == left
        assert group[-1].end == right
        assert all(a.end == b.start for a, b in pairwise(group))
        lit_seconds = max(0, (min(right, lit[1]) - max(left, lit[0])).total_seconds())
        if lit_seconds:
            assert all(p.power_mw is not None and 0 <= p.power_mw <= ceiling for p in group)
            assert 0 <= value <= ceiling * lit_seconds / 3600 + 1e-12
        elif return_minute != 45:
            assert value == 0
        assert value == pytest.approx(
            fsum((p.power_mw or 0) * (p.end - p.start).total_seconds() / 3600 for p in group),
            abs=1e-12,
        )
        stopped.append(
            fsum(
                (p.power_mw or 0)
                * (
                    max(0, (min(stop_at, p.end) - p.start).total_seconds())
                    + max(0, (p.end - max(resume, p.start)).total_seconds())
                )
                / 3600
                for p in group
            )
        )
    if ceiling:
        assert fsum(stopped) > 0

    def trial(resolution: int, stops: tuple[IncidentEvidence, ...]) -> dict[str, Any]:
        return other_figure.forecast_under_outages(
            row,
            None,
            losses=losses,
            stops=stops,
            resolution_minutes=resolution,
            now=now,
            day=replace(day.without_losses, losses=()),
            stored=(results[str(resolution)], steps),
        )

    for resolution, expected in [(15, stopped), (60, [fsum(stopped)])]:
        key = str(resolution)
        replay = method_outlook.stops_laid_on(row, None, results[key], steps, (stop,), now)
        assert replay is not None

        assert trial(resolution, ())["intervals"] == results[key]["intervals"]
        for result in (
            issued["outage_scenarios"][key]["result"],
            replay["result"],
            trial(resolution, (stop,)),
        ):
            offset = hour * len(expected)
            actual = result["intervals"][offset : offset + len(expected)]
            assert [item["energy_mwh"] for item in actual] == pytest.approx(expected, abs=1e-12)


@pytest.mark.parametrize("hour", [7, 17], ids=["sunrise", "sunset"])
@pytest.mark.parametrize("minute", [44, 46])
@pytest.mark.parametrize("ceiling", [0, 69, 70])
def test_dark_grid_limit_preserves_equipment_forecast(
    monkeypatch: pytest.MonkeyPatch, hour: int, minute: int, ceiling: int
) -> None:
    from pyracast.incidents.evidence import IncidentEvidence
    from pyracast.incidents.models import OutageEffect
    from pyracast.method_forecasts import other_figure, payloads
    from pyracast.plants import method_outlook
    from pyracast.plants.models import MethodIssue, PlantConfiguration

    target = date(2026, 2, 21) if hour == 7 else date(2026, 1, 11)
    plant = invented_plant((target,), 69)
    site, zone = plant.plant.site, plant.plant.timezone
    start = local_day_bounds(target, zone)[0] + timedelta(hours=hour)
    end = start + timedelta(hours=1)
    now = start + timedelta(minutes=56)
    span = timedelta(minutes=minute)
    stations = out(
        target,
        *range(1, STATIONS),
        starts_at=end - span if hour == 7 else start,
        ends_at=end if hour == 7 else start + span,
    )
    limit = out(
        target,
        starts_at=start if hour == 7 else end - timedelta(minutes=5),
        ends_at=start + timedelta(minutes=5) if hour == 7 else end,
        grid_limit_mw=ceiling,
    )
    capacity = Row(1, target, AC_MW, DC_MW, STATIONS)
    config = PlantConfiguration(
        pk=1,
        plant_id=1,
        revision=1,
        timezone=zone,
        latitude=site.latitude,
        longitude=site.longitude,
    )
    pause = start + timedelta(minutes=40 if hour == 7 else 10)
    stop = IncidentEvidence(
        1,
        1,
        1,
        now,
        "grid",
        "",
        "",
        pause,
        pause + timedelta(minutes=10),
        OutageEffect.PLANT_STOPPED,
        (),
        None,
        1,
        None,
    )
    monkeypatch.setattr(payloads, "scenario_records", lambda *_: (stop,))
    monkeypatch.setattr(method_outlook, "capacity_for_source", lambda *_: capacity)
    monkeypatch.setattr(other_figure, "capacity_for_source", lambda *_: capacity)
    monkeypatch.setattr(other_figure, "dated_layouts", lambda *_: plant.plant.layouts_by_date)

    def forecasts(*losses: PartialOutage) -> list[list[float]]:
        day = forecast(plant, *losses)
        assert isinstance(day, PartOutDay)
        issue: Any = payloads.figures(day, plant.plant, capacity, config, "v", now, now, label=now)
        row = MethodIssue(
            configuration=config, target_date=target, steps=issue["steps"], stages=issue["stages"]
        )
        steps = method_outlook._issue_steps(row.steps)
        answers = []
        for resolution in (15, 60):
            key = str(resolution)
            normal = issue["payloads"][key]
            replay = method_outlook.stops_laid_on(row, None, normal, steps, (stop,), now)
            assert replay is not None
            scenario = issue["outage_scenarios"][key]["result"]
            assert replay["result"]["intervals"] == scenario["intervals"]
            for stops, expected in [((), normal), ((stop,), scenario)]:
                trial = other_figure.forecast_under_outages(
                    row,
                    None,
                    losses=losses,
                    stops=stops,
                    resolution_minutes=resolution,
                    now=now,
                    day=replace(day.without_losses, losses=()),
                    stored=(normal, steps),
                )
                assert trial["intervals"] == expected["intervals"]
            count = 60 // resolution
            for result in (normal, scenario, replay["result"]):
                intervals = result["intervals"][hour * count : (hour + 1) * count]
                answers.append([p["energy_mwh"] for p in intervals])
        return answers

    original = forecasts(stations)
    if hour == 17:
        third = 0.752941460 if minute == 44 else 0.533106422
        assert original[0] == pytest.approx([0.625, 0.625, third, 0])
        assert original[3] == pytest.approx([1.25 + third])
    assert forecasts(stations, limit) == original


@settings(max_examples=120)
@given(
    target=st.dates(date(2026, 1, 1), date(2026, 12, 31)),
    returning=st.integers(1, 60),
    stations=st.integers(1, STATIONS - 1),
    minute=st.integers(0, 59),
    length=st.integers(1, 60),
    ceiling=st.integers(0, 9000),
    power=st.integers(1, 70),
)
def test_grid_limits_only_reduce_quarters_they_touch_in_daylight(
    target: date, returning: int, stations: int, minute: int, length: int, ceiling: int, power: int
) -> None:
    from math import fsum

    from pyracast.method_forecasts.part_out import _equipment_quarters, forecast_parts
    from pyracast.shared_correction.part_out import GridHour, WholePlantDay
    from pyracast.solar import daylight_window

    plant = invented_plant((target,), 1).plant
    zone = plant.timezone
    (lit,) = daylight_window(target, zone, plant.site.latitude, plant.site.longitude).windows
    row = Row(1, target, AC_MW, DC_MW, STATIONS)
    whole = WholePlantDay(AC_MW, (WholeHour(float(power), (10, 50)),))
    for event in lit:
        start = event.replace(minute=0, second=0, microsecond=0)
        end = start + timedelta(hours=1)
        loss = out(
            target,
            *range(1, stations + 1),
            starts_at=start,
            ends_at=start + timedelta(minutes=returning),
        )
        begin = start + timedelta(minutes=minute)
        finish = min(end, begin + timedelta(minutes=length))
        equipment = forecast_parts(
            capacity_timeline((row,), (loss,), zone), (start,), whole, plant, target
        )
        (original,) = _equipment_quarters(plant, target, whole, equipment, (start,))
        (hour,) = whole.left_by(equipment)
        assert hour == fsum(original)
        previous: tuple[float, ...] = (0.0,) * 4
        for bound in sorted({0.0, ceiling / 100, AC_MW + 1}):
            grid = out(target, starts_at=begin, ends_at=finish, grid_limit_mw=bound)
            timeline = capacity_timeline((row,), (loss, grid), zone)
            (part,) = forecast_parts(timeline, (start,), whole, plant, target)
            (total,) = whole.left_by((part,))
            if max(begin, lit[0]) >= min(finish, lit[1]):
                assert (part,) == equipment
                assert total == hour
                continue
            assert isinstance(part, GridHour)
            values = part.quarters_mwh
            assert total == fsum(values)
            if bound == 0:
                # With export stopped, only the energy outside the instruction remains.
                rest = values
            for q, value in enumerate(values):
                left = start + q * timedelta(minutes=15)
                right = left + timedelta(minutes=15)
                overlap = min(right, finish, lit[1]) - max(left, begin, lit[0])
                assert previous[q] <= value <= original[q]
                if overlap <= timedelta():
                    assert value == original[q]
                else:
                    lit_time = min(right, lit[1]) - max(left, lit[0])
                    outside = AC_MW * (lit_time - overlap).total_seconds() / 3600
                    assert rest[q] <= outside + 1e-12
                    assert value <= rest[q] + bound * overlap.total_seconds() / 3600 + 1e-12
            previous = values
