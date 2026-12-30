from datetime import date
from functools import cache

import numpy as np
import pytest

from pyracast.forecast_method.contract import DayForecast, Member, MethodInput
from pyracast.shared_correction.base_record import BaseRecord
from pyracast.shared_correction.centre_version import (
    OPEN_BLEND_V7,
    DayAtIssue,
    DayPast,
    WithheldError,
    apply_day,
    centre_forecast,
    prepare_day_past,
)
from tests.support.last_days import CENTRE_CASES, TOMORROW, CentreCase
from tests.support.shared_correction import DAY, local_day, midnight, with_meter

# Its own readings and those of the day before are both in the invented record.
TODAY = TOMORROW - 2 * DAY
YESTERDAY = TODAY - DAY


@cache
def case() -> CentreCase:
    return CENTRE_CASES["tracker"]()


@cache
def record() -> BaseRecord:
    return BaseRecord(case().plant.inputs, case().plant.inverter_ac)


def forecast(inputs: MethodInput, lag: int) -> DayForecast:
    read = BaseRecord(inputs, case().plant.inverter_ac)
    return centre_forecast(OPEN_BLEND_V7, read, case().centre, TODAY, lag=lag)


def with_less_read_on(day: date) -> MethodInput:
    inputs = case().plant.inputs
    return with_meter(
        inputs,
        lambda hour: hour.energy_mwh * (0.5 if local_day(inputs, hour.start) == day else 1),
    )


@pytest.mark.parametrize(
    ("changed", "lag", "moves"),
    [(YESTERDAY, 1, True), (YESTERDAY, 2, False), (TODAY, 1, False), (TODAY - 2 * DAY, 2, True)],
)
def test_a_day_learns_from_the_readings_until_its_lag(changed: date, lag: int, moves: bool) -> None:
    before = forecast(case().plant.inputs, lag)

    after = forecast(with_less_read_on(changed), lag)

    assert before.status == after.status == "issued"
    assert (before.hours != after.hours) is moves


def test_the_levels_of_a_newer_day_are_those_of_the_next_day() -> None:
    today = record().world.days.index(TODAY)

    newer = record().base.at_lag(1)

    assert newer.levels_for(today, tuple(Member)) == record().base.levels_for(
        today + 1, tuple(Member)
    )
    assert newer.counted_days(today) == record().base.counted_days(today + 1)


def test_the_newest_of_the_last_days_is_yesterday_and_the_light_keeps_the_older_level() -> None:
    def past(lag: int) -> DayPast:
        held: dict[date, DayPast] = {}
        centre_forecast(OPEN_BLEND_V7, record(), case().centre, TODAY, lag=lag, keep=held)
        return held[TODAY]

    ordinary, knowing = past(2), past(1)

    assert ordinary.last_days
    assert knowing.last_days
    np.testing.assert_array_equal(knowing.last_days.read[1:], ordinary.last_days.read[:-1])
    np.testing.assert_array_equal(knowing.last_days.expected[1:], ordinary.last_days.expected[:-1])
    assert knowing.latest.of_the_light == ordinary.latest.ordinary
    assert knowing.latest.ordinary != ordinary.latest.ordinary


def test_a_prepared_past_that_knows_yesterday_gives_the_whole_calculation() -> None:
    known, held = case(), dict[date, DayPast]()
    whole = centre_forecast(OPEN_BLEND_V7, record(), known.centre, TODAY, lag=1, keep=held)

    past = prepare_day_past(
        OPEN_BLEND_V7, record(), known.centre, TODAY, held[TODAY].members, lag=1
    )

    inputs = known.plant.inputs
    runs = tuple(run for run in inputs.history if run.day == TODAY)
    at_issue = DayAtIssue(midnight(inputs, TODAY), runs, known.centre, None)
    assert apply_day(past, at_issue, inputs.plant) == whole


def test_what_the_past_says_can_withhold_the_day() -> None:
    def refuse(past: DayPast) -> None:
        assert past.last_days is not None
        raise WithheldError("refused")

    with pytest.raises(WithheldError, match="refused"):
        centre_forecast(OPEN_BLEND_V7, record(), case().centre, TODAY, lag=1, accept=refuse)
