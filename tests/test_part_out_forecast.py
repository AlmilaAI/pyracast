"""What a forecast says of a day on which stations or panels are out."""

import json
from dataclasses import replace
from datetime import date, timedelta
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
        assert part is not None
        return part.limit_mw

    assert limit(out(SUMMER, 1, 2)) == pytest.approx(AC_MW * 26 / 28)
    assert limit(out(SUMMER, 1), out(SUMMER, 1, 2)) == pytest.approx(AC_MW * 26 / 28)
    assert limit(out(SUMMER, panels_mw=0.5 * DC_MW)) == AC_MW
    assert limit(out(SUMMER, 1), ac_mw=1.1 * AC_MW) == AC_MW
