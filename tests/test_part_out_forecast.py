"""What a forecast says of a day on which stations or panels are out."""

import json
from dataclasses import replace
from datetime import UTC, date, timedelta
from itertools import pairwise
from typing import Any

import numpy as np
import pytest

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
    world = held.record_for(SUMMER).world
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
    assert WholeHour(None, ()).left_by_hour((PartSlice(3600.0, part),), 100.0) is None
    assert hour.left_by_hour((), 100.0) == 80.0
    assert hour.left_by_hour((PartSlice(3600.0, None),), 100.0) == 80.0
    assert hour.left_by_hour((PartSlice(3600.0, part),), 100.0) == 40.0
    assert (
        WholeHour(0.0, ()).left_by_hour((PartSlice(1800.0, part), PartSlice(1800.0, None)), 100.0)
        == 0.0
    )
    assert hour.slice_powers(part, 100.0) == ((3600.0, 40.0, 50.0),)
    assert hour.slice_powers((), 100.0) == ((3600.0, 80.0, 100.0),)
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
    split_parts = ((PartSlice(1200.0, part), PartSlice(2400.0, None)),)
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
