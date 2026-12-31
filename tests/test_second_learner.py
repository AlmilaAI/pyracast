from collections.abc import Callable
from dataclasses import replace
from datetime import date

import numpy as np
import pytest

from pyracast.forecast_method.contract import DayForecast, FloatArray, MethodInput
from pyracast.shared_correction import centre_version
from pyracast.shared_correction.base_record import BaseRecord
from pyracast.shared_correction.centre_version import (
    CENTRE_VERSIONS,
    OPEN_BLEND_V7,
    Fit,
    centre_forecast,
    centre_second,
)
from pyracast.shared_correction.correction_file import DamagedCorrectionFileError
from pyracast.shared_correction.last_days import DAYS, LastDays
from pyracast.shared_correction.second_learner import OwnWeeks
from pyracast.shared_correction.version import BaseDiagnostics
from tests.support.last_days import SECOND_CASES, TOMORROW, without_readings_since
from tests.support.shared_correction import DAY, LABORATORY, local_day, with_meter

REFERENCE = LABORATORY.with_name("second_learner.npz")
_, BEFORE, _, SERVED = CENTRE_VERSIONS[OPEN_BLEND_V7].fits
MODEL = "centres_last_days_and_second"


def powers(day: DayForecast) -> FloatArray:
    assert day.status == "issued"
    return np.array([hour.power_mw for hour in day.hours], np.float64)


def model(day: DayForecast) -> str | None:
    assert isinstance(day.diagnostics, BaseDiagnostics)
    return day.diagnostics.model


def tracker(
    fit: Fit,
    read: Callable[[MethodInput], MethodInput] = lambda whole: whole,
    *,
    needs_a_run: bool = True,
) -> DayForecast:
    case = SECOND_CASES["tracker"]()
    record = BaseRecord(read(case.plant.inputs))
    return centre_forecast(
        OPEN_BLEND_V7, record, case.centre, TOMORROW, fit=fit, needs_a_run=needs_a_run
    )


@pytest.mark.parametrize("name", [name for name in SECOND_CASES if name != "short_record"])
def test_three_tenths_of_the_forecast_are_what_the_laboratory_gives(
    name: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    # An invented plant taught no fit, whichever day the laboratory asked about.
    earlier, served = (replace(fit, learnt_until=date.min) for fit in (BEFORE, SERVED))
    files = {earlier: None, served: centre_second(SERVED)}
    monkeypatch.setattr(centre_version, "centre_second", files.__getitem__)
    case = SECOND_CASES[name]()
    record = BaseRecord(case.plant.inputs, case.plant.inverter_ac)
    with np.load(REFERENCE, allow_pickle=False) as laboratory:
        second = laboratory[f"{name}_second"]
    target = record.world.day_index == record.world.days.index(case.day)
    light, cap_mw = record.world.daylight[target], record.world.cap_mw[target]
    np.testing.assert_array_equal(np.isfinite(second), light)

    before = centre_forecast(OPEN_BLEND_V7, record, case.centre, case.day, fit=earlier)
    day = centre_forecast(OPEN_BLEND_V7, record, case.centre, case.day, fit=served)

    expected = np.where(light, 0.7 * powers(before) + 0.3 * second * cap_mw, 0)
    np.testing.assert_allclose(powers(day), expected, rtol=0, atol=1e-9)
    assert np.abs(powers(day) - powers(before)).max() > 0.02 * cap_mw.max()
    assert (model(before), model(day)) == ("centres_and_last_days", MODEL)
    assert isinstance(day.diagnostics, BaseDiagnostics)
    assert day.diagnostics.uncorrected_hours == 0


def _stood_since(days_before: int) -> Callable[[MethodInput], MethodInput]:
    """The meter gave next to nothing, which the forecast may have missed or not."""
    first = TOMORROW - days_before * DAY

    def read(inputs: MethodInput) -> MethodInput:
        return with_meter(
            inputs,
            lambda hour: 0.5 if local_day(inputs, hour.start) >= first else hour.energy_mwh,
        )

    return read


@pytest.mark.parametrize(
    ("read", "needs_a_run"),
    [
        pytest.param(
            lambda whole: without_readings_since(whole, TOMORROW - 16 * DAY),
            True,
            id="old readings",
        ),
        pytest.param(_stood_since(16), True, id="stood since the last good reading"),
        pytest.param(lambda whole: whole, False, id="day after tomorrow"),
    ],
)
def test_the_forecast_stays_as_it_was_where_the_second_learner_is_not_asked(
    read: Callable[[MethodInput], MethodInput], needs_a_run: bool
) -> None:
    day = tracker(SERVED, read, needs_a_run=needs_a_run)

    assert day == tracker(BEFORE, read, needs_a_run=needs_a_run)
    assert isinstance(day.diagnostics, BaseDiagnostics)
    assert 0 < day.diagnostics.uncorrected_hours < 12  # those under 5 degrees of sun


def test_an_hour_beyond_what_was_learnt_keeps_the_forecast_without_the_second_learner(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    before, whole = powers(tracker(BEFORE)), powers(tracker(SERVED))
    trees = centre_second(SERVED)
    assert trees is not None
    morning = tuple(replace(i, high=0.0) if i.name == "noon" else i for i in trees.inputs)
    monkeypatch.setattr(centre_version, "centre_second", lambda _: replace(trees, inputs=morning))

    day = powers(tracker(SERVED))

    spoke = day != before
    assert spoke.any()
    np.testing.assert_array_equal(day[spoke], whole[spoke])
    noon = int(np.argmax(before))
    assert not spoke[noon + 1 :].any()
    assert (whole[noon + 1 :] != before[noon + 1 :]).any()


def _last_days(read: FloatArray, lag: int = 2) -> LastDays:
    """Eight lit hours a day under weather that gives a fifth of the cap; `read` is by day."""
    grid = np.zeros((DAYS, 24))
    lit = slice(6, 14)
    models = np.full((DAYS, 24), np.nan)
    readings, expected, clear = grid.copy(), grid.copy(), grid.copy()
    readings[:, lit], expected[:, lit], clear[:, lit] = read[:, None], 0.2, 0.8
    models[:, lit] = 0.2
    missed = np.isfinite(read)
    return LastDays(readings, expected, clear, models, missed, lag)


def _by_day(value: float, days: slice, others: float = np.nan) -> FloatArray:
    read = np.full(DAYS, others)
    read[days] = value
    return read


@pytest.mark.parametrize("others", [np.nan, 0.01], ids=["not read", "read at next to nothing"])
@pytest.mark.parametrize(("days", "asked"), [(5, True), (4, False), (0, False)])
def test_the_second_learner_needs_five_days_on_which_the_plant_was_read_producing(
    days: int, asked: bool, others: float
) -> None:
    last_days = _last_days(_by_day(0.25, slice(3, 3 + days), others))

    assert (OwnWeeks.of(last_days) is not None) == asked
    assert last_days.fresh == (days > 0 or others == 0.01)


@pytest.mark.parametrize(
    ("newest", "lag", "asked"), [(14, 2, True), (15, 2, False), (15, 1, True), (16, 1, False)]
)
def test_the_newest_of_them_is_at_most_sixteen_days_old(newest: int, lag: int, asked: bool) -> None:
    last_days = _last_days(_by_day(0.25, slice(newest, None), 0.01), lag)

    assert last_days.fresh
    assert (OwnWeeks.of(last_days) is not None) == asked


def test_its_days_are_counted_from_the_newest_on_which_the_plant_was_read_producing() -> None:
    """Asked with the days whose readings are late as gaps in front, it lost what it gains."""
    read = 0.2 + 0.01 * np.arange(DAYS)
    hours = np.arange(24)
    late = _last_days(np.where(np.arange(DAYS) < 3, np.nan, read))
    stood = _last_days(np.where(np.arange(DAYS) < 3, 0.0, read))
    weeks, after_a_stop = OwnWeeks.of(late), OwnWeeks.of(stood)
    assert weeks is not None
    assert after_a_stop is not None

    told = weeks.inputs(hours)

    lit, night = slice(6, 14), slice(14, 24)
    np.testing.assert_allclose(told["own_ratio_newest"][lit], 0.23 / 0.8)
    np.testing.assert_allclose(told["own_ratio_28"][lit], read[3:].mean() / 0.8)
    np.testing.assert_allclose(told["own_top_28"][lit], 0.47 / 0.8)
    np.testing.assert_allclose(told["models_miss_newest"][lit], 0.03 / 0.8)
    np.testing.assert_allclose(told["models_miss_5"][lit], 0.05 / 0.8)
    np.testing.assert_allclose(told["models_miss_28"][lit], 0.15 / 0.8)
    # A night is a gap, not a day's hours without a miss.
    np.testing.assert_allclose(told["models_day_miss_5"], 0.05 / 0.8)
    np.testing.assert_allclose(told["models_day_miss_28"], 0.15 / 0.8)
    for name in ("own_ratio_newest", "models_miss_newest", "models_miss_5", "models_miss_28"):
        assert np.isnan(told[name][night]).all()
    for name, values in after_a_stop.inputs(hours).items():
        np.testing.assert_array_equal(values, told[name])


def test_a_file_taught_until_another_day_than_its_fit_says_is_refused() -> None:
    with pytest.raises(DamagedCorrectionFileError, match="another end of teaching"):
        centre_second(replace(SERVED, learnt_until=SERVED.learnt_until + DAY))


def test_a_file_that_holds_no_second_learner_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    trees = centre_second(SERVED)
    assert trees is not None
    renamed = replace(trees, models={"third": trees.models["second"]})
    monkeypatch.setattr(centre_version, "packaged_correction", lambda *_: renamed)

    with pytest.raises(DamagedCorrectionFileError, match="no second learner"):
        centre_second.__wrapped__(SERVED)
