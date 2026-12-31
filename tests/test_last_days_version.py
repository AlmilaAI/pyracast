from collections.abc import Callable
from dataclasses import replace
from datetime import date
from functools import cache

import numpy as np
import pytest

from pyracast.forecast_method.contract import DayForecast, FloatArray, Member, MethodInput
from pyracast.forecast_method.sun import daylight_hours
from pyracast.shared_correction.base_record import BaseRecord
from pyracast.shared_correction.centre_base import CentreBase
from pyracast.shared_correction.centre_light import CentreWeather
from pyracast.shared_correction.centre_version import (
    CENTRE_VERSIONS,
    OPEN_BLEND_V6,
    OPEN_BLEND_V7,
    WithheldError,
    centre_forecast,
    centre_net,
)
from pyracast.shared_correction.last_days import DAYS, LastDays
from pyracast.shared_correction.version import (
    BaseDiagnostics,
    base_forecast,
    day_inputs,
    own_misses,
)
from tests.support.centre_weather import centre_weather, cloud_of, weathernext_light
from tests.support.last_days import CENTRE_CASES, DECEMBER_CASES, TOMORROW, CentreCase
from tests.support.shared_correction import (
    AC_MW,
    DAY,
    LABORATORY,
    SITE,
    invented_plant,
    local_day,
    midnight,
    with_meter,
    without_meter_days,
    without_runs,
)

REFERENCE = LABORATORY.with_name("last_days.npz")
DECEMBER_REFERENCE = LABORATORY.with_name("december_fit.npz")
DECEMBER_FIT, SERVED_FIT, *_ = CENTRE_VERSIONS[OPEN_BLEND_V7].fits
# An invented plant taught no fit, whichever day the laboratory asked about.
ANY_DAY_FIT = replace(SERVED_FIT, learnt_until=date.min)
WITH_LAST_DAYS, WITHOUT_LAST_DAYS = "centres_and_last_days", "centres"
WITH_SECOND = "centres_last_days_and_second"
WEATHERNEXT = "google_weathernext3"


@cache
def case_of(name: str) -> tuple[CentreCase, BaseRecord]:
    case = {**CENTRE_CASES, **DECEMBER_CASES}[name]()
    return case, BaseRecord(case.plant.inputs, case.plant.inverter_ac)


def powers(day: DayForecast) -> FloatArray:
    assert day.status == "issued"
    return np.array([hour.power_mw for hour in day.hours], np.float64)


def model(day: DayForecast) -> str | None:
    assert isinstance(day.diagnostics, BaseDiagnostics)
    return day.diagnostics.model


def told_of_the_last_days(case: CentreCase, record: BaseRecord) -> dict[str, FloatArray]:
    index = record.world.days.index(case.day)
    base = CentreBase(record, case.centre, centre_net(SERVED_FIT).direct_share, index).base
    past_mw = base.past_mw(index)
    base_mw = powers(base_forecast(record, case.day, base))
    weather = record.weather_inputs
    misses = own_misses(record, index, weather["noon"], past_mw)
    own = day_inputs(record, weather, index, base_mw, misses, record.base.clear_mw(index))
    hours = record.utc_hours(index)
    return LastDays.before(record, index, past_mw).inputs(hours, own["base"], own["clear"])


@pytest.mark.parametrize("name", CENTRE_CASES)
def test_the_version_gives_what_the_laboratory_gives(name: str) -> None:
    case, record = case_of(name)
    with np.load(REFERENCE, allow_pickle=False) as laboratory:
        expected_mw = laboratory[f"{name}_mw"]
        names, last_days = laboratory["last_days_names"], laboratory[f"{name}_last_days"]

    day = centre_forecast(OPEN_BLEND_V7, record, case.centre, case.day, fit=ANY_DAY_FIT)

    np.testing.assert_allclose(powers(day), expected_mw, rtol=0, atol=1e-4 * AC_MW)
    assert model(day) == (WITHOUT_LAST_DAYS if name == "old_readings" else WITH_LAST_DAYS)
    light = record.world.daylight[record.world.day_index == record.world.days.index(case.day)]
    told = told_of_the_last_days(case, record)
    assert set(told) == set(names)
    for own, expected in zip(names, last_days, strict=True):
        np.testing.assert_allclose(
            told[own][light], expected, rtol=1e-4, atol=1e-4, err_msg=str(own)
        )


@pytest.mark.parametrize("name", DECEMBER_CASES)
def test_a_day_of_march_gives_what_the_laboratory_gives_with_the_fit_of_december(name: str) -> None:
    """Also the day after tomorrow, which no run of a weather centre reaches."""
    case, record = case_of(name)
    with np.load(DECEMBER_REFERENCE, allow_pickle=False) as laboratory:
        expected_mw = laboratory[f"{name}_mw"]

    day = centre_forecast(OPEN_BLEND_V7, record, case.centre, case.day, needs_a_run=False)

    np.testing.assert_allclose(powers(day), expected_mw, rtol=0, atol=1e-4 * AC_MW)
    assert model(day) == WITH_LAST_DAYS
    served = centre_forecast(
        OPEN_BLEND_V7, record, case.centre, case.day, fit=ANY_DAY_FIT, needs_a_run=False
    )
    assert np.abs(powers(served) - expected_mw).max() > 1e-3 * AC_MW


def test_a_day_that_no_run_reaches_rests_on_the_weather_models_alone() -> None:
    case, record = case_of("beyond_every_run")
    index = record.world.days.index(case.day)

    base = CentreBase(record, case.centre, centre_net(DECEMBER_FIT).direct_share, index).base

    assert base_forecast(record, case.day, base) == base_forecast(record, case.day)
    with pytest.raises(WithheldError, match="no_run_of_a_weather_centre"):
        centre_forecast(OPEN_BLEND_V7, record, case.centre, case.day)


def _read_until(inputs: MethodInput, last: date) -> MethodInput:
    return without_meter_days(inputs, lambda day: day > last)


@pytest.mark.parametrize(
    ("days_before", "expected"),
    [(15, WITH_SECOND), (16, WITH_SECOND), (17, WITHOUT_LAST_DAYS)],
)
def test_the_last_days_speak_while_the_newest_known_miss_is_young(
    days_before: int, expected: str
) -> None:
    case, _ = case_of("tracker")
    inputs = _read_until(case.plant.inputs, TOMORROW - days_before * DAY)

    day = centre_forecast(OPEN_BLEND_V7, BaseRecord(inputs), case.centre, TOMORROW)

    assert model(day) == expected


def test_a_reading_of_the_night_is_no_known_miss() -> None:
    case, _ = case_of("tracker")
    read = _read_until(case.plant.inputs, TOMORROW - 17 * DAY)
    after = [hour for hour in case.plant.inputs.meter if hour not in set(read.meter)]
    light = daylight_hours(
        SITE, np.array([hour.start.replace(tzinfo=None) for hour in after], "M8[s]")
    )
    nights = [hour for hour, lit in zip(after, light, strict=True) if not lit]
    with_nights = replace(read, meter=(*read.meter, *nights))
    assert len(with_nights.meter) > len(read.meter)

    day = centre_forecast(OPEN_BLEND_V7, BaseRecord(with_nights), case.centre, TOMORROW)

    assert model(day) == WITHOUT_LAST_DAYS


@pytest.mark.parametrize(
    ("counted", "expected"),
    [(7, WITHOUT_LAST_DAYS), (8, WITHOUT_LAST_DAYS), (9, WITH_LAST_DAYS)],
)
def test_a_new_plant_gets_the_last_days_with_its_first_past_forecast(
    counted: int, expected: str
) -> None:
    record = BaseRecord(invented_plant((TOMORROW,), counted))
    case, _ = case_of("tracker")

    day = centre_forecast(OPEN_BLEND_V7, record, case.centre, TOMORROW)

    assert isinstance(day.diagnostics, BaseDiagnostics)
    assert (day.diagnostics.record_days, model(day)) == (counted, expected)


# --- WeatherNext ----------------------------------------------------------------------------------


def _held(days: int, *, skipped: tuple[int, ...] = ()) -> CentreWeather:
    """WeatherNext from so many days ago until tomorrow."""
    case, _ = case_of("tracker")
    light = {
        day: weathernext_light(SITE, day, 0.6 * cloud_of(day))
        for back in range(days)
        if back not in skipped
        for day in [TOMORROW - back * DAY]
    }
    return replace(case.centre, weathernext=light)


@pytest.mark.parametrize(
    ("centre", "in_the_base"),
    [
        (_held(1), False),
        (_held(2), False),
        (_held(7), False),
        (_held(8), False),
        (_held(9), True),
        (_held(30, skipped=(12,)), True),
        (_held(30, skipped=(0,)), False),
    ],
    ids=["first day", "second day", "seventh day", "eighth day", "level", "one lost", "not today"],
)
def test_weathernext_joins_the_base_with_its_seventh_day_that_has_readings(
    centre: CentreWeather, in_the_base: bool
) -> None:
    _, record = case_of("tracker")
    never = centre_forecast(OPEN_BLEND_V7, record, _held(0), TOMORROW)

    day = centre_forecast(OPEN_BLEND_V7, record, centre, TOMORROW)

    assert (WEATHERNEXT in {member.value for member in day.members_used}) == in_the_base
    assert WEATHERNEXT not in {member.value for member in never.members_used}
    # Its light is told from the first day on, also before it has a level of its own.
    assert np.abs(powers(day) - powers(never)).max() > 1e-4
    assert ((powers(day) >= 0) & (powers(day) <= AC_MW)).all()


def test_weathernext_alone_does_not_carry_the_version() -> None:
    case, record = case_of("tracker")
    alone = replace(
        case.centre,
        ensemble={day: run for day, run in case.centre.ensemble.items() if day != TOMORROW},
        met_office={day: run for day, run in case.centre.met_office.items() if day != TOMORROW},
    )

    with pytest.raises(WithheldError, match="no_run_of_a_weather_centre"):
        centre_forecast(OPEN_BLEND_V7, record, alone, TOMORROW)


def _nothing(centre: CentreWeather) -> CentreWeather:
    return centre


def _runs_and_light_after(centre: CentreWeather) -> CentreWeather:
    later = centre_weather(SITE, [TOMORROW + DAY], lambda _: 0.1)
    return replace(
        centre,
        ensemble={**centre.ensemble, **later.ensemble},
        weathernext={
            **centre.weathernext,
            TOMORROW + DAY: weathernext_light(SITE, TOMORROW + DAY, 0.1),
        },
    )


@pytest.mark.parametrize("change", [_nothing, _runs_and_light_after])
def test_readings_and_runs_that_come_later_change_nothing(
    change: Callable[[CentreWeather], CentreWeather],
) -> None:
    case, record = case_of("tracker")
    newest = max(hour.start for hour in case.plant.inputs.meter)
    # Yesterday's readings are in hand only tomorrow.
    more = with_meter(
        case.plant.inputs,
        lambda hour: 0.0 if hour.start.date() == newest.date() else hour.energy_mwh,
    )
    known = _read_until(more, TOMORROW - 2 * DAY)

    day = centre_forecast(OPEN_BLEND_V7, BaseRecord(more), change(case.centre), TOMORROW)

    np.testing.assert_array_equal(
        powers(day),
        powers(centre_forecast(OPEN_BLEND_V7, BaseRecord(known), case.centre, TOMORROW)),
    )
    assert record.target_days == (TOMORROW,)


@pytest.mark.parametrize("version", [OPEN_BLEND_V6, OPEN_BLEND_V7])
def test_a_level_that_only_the_next_day_has_changes_nothing(version: str) -> None:
    """The seventh counted day of ECMWF's single run is the day before tomorrow's forecast."""
    case, _ = case_of("tracker")
    inputs = invented_plant((TOMORROW, TOMORROW + DAY), 9)
    lost = [TOMORROW - back * DAY for back in (8, 9, 10)]
    inputs = without_runs(inputs, lambda run: run.member == Member.IFS025 and run.day in lost)
    yesterday = [
        replace(hour, start=hour.start + DAY)
        for hour in inputs.meter
        if local_day(inputs, hour.start) == TOMORROW - 2 * DAY
    ]
    both = replace(
        inputs,
        slot_at=midnight(inputs, TOMORROW),
        meter=(*inputs.meter, *yesterday),
    )
    alone = replace(
        without_runs(both, lambda run: run.day == TOMORROW + DAY), target_days=(TOMORROW,)
    )

    beside = BaseRecord(both)
    day = centre_forecast(version, beside, case.centre, TOMORROW)

    tomorrow = beside.world.days.index(TOMORROW)
    assert beside.base.level(Member.IFS025, tomorrow) is None
    assert beside.base.level(Member.IFS025, tomorrow + 1) is not None
    expected = centre_forecast(version, BaseRecord(alone), case.centre, TOMORROW)
    assert day.members_used == expected.members_used
    np.testing.assert_allclose(powers(day), powers(expected), rtol=0, atol=1e-12)


def test_a_night_of_the_record_is_known_also_before_the_first_level() -> None:
    _, record = case_of("short_record")
    index = record.world.days.index(TOMORROW)

    last_days = LastDays.before(record, index, np.full(len(record.world.starts), np.nan))

    recorded = [index - 2 - back for back in range(DAYS) if index - 2 - back >= 0]
    assert len(record.base.levelled(recorded[-1])) < 2
    for back, day in enumerate(recorded):
        night = ~record.world.daylight[record.world.day_index == day]
        hours = record.utc_hours(day)[night]
        for grid in (last_days.read, last_days.expected, last_days.clear):
            np.testing.assert_array_equal(grid[back, hours], 0)
    assert np.isnan(last_days.clear[len(recorded) - 1]).any()


def test_the_version_before_keeps_its_figures_beside_the_new_one() -> None:
    case, record = case_of("tracker")
    without = replace(case.centre, weathernext={})

    centre_forecast(OPEN_BLEND_V7, record, case.centre, TOMORROW)

    beside = centre_forecast(OPEN_BLEND_V6, record, without, TOMORROW)
    alone = centre_forecast(OPEN_BLEND_V6, BaseRecord(case.plant.inputs), without, TOMORROW)
    assert beside == alone
