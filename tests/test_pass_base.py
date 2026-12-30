from collections.abc import Callable, Mapping
from dataclasses import replace
from datetime import date

import numpy as np
import pytest

from pyracast.forecast_method.contract import DayForecast, MeterHour, MethodInput
from pyracast.forecast_method.method import _validated_inputs
from pyracast.shared_correction import pass_base
from pyracast.shared_correction.alike_hours import AlikeHours, Read
from pyracast.shared_correction.base_record import BaseRecord, InverterAcInService
from pyracast.shared_correction.centre_light import CentreWeather
from pyracast.shared_correction.centre_version import OPEN_BLEND_V7, centre_forecast
from pyracast.shared_correction.pass_base import PassBase
from pyracast.shared_correction.version import BasedDay
from tests.support import centre_weather as invented
from tests.support.shared_correction import (
    AC_MW,
    DAY,
    SITE,
    TARGETS,
    BaseCase,
    invented_plant,
    local_day,
    midnight,
    with_facts,
    with_meter,
    with_stations_out,
)

NEWEST = TARGETS[0]
HISTORY = 44
PASS = tuple(NEWEST - offset * DAY for offset in range(5))


def _figures(day: DayForecast) -> tuple[object, ...]:
    assert isinstance(day, BasedDay)
    uncapped = None if day.uncapped_mw is None else day.uncapped_mw.tobytes()
    return day.day, day.status, day.hours, day.stages, repr(day.diagnostics), uncapped


def _as_of(whole: BaseCase, day: date) -> BaseCase:
    """What the plant's slot for `day` read of the newest day's inputs. Its own runs are others
    than those by which the later days remember it."""
    inputs = whole.inputs
    slot_day = day - DAY
    held = inputs.history + inputs.runs
    own = tuple(
        replace(run, hours=tuple(replace(hour, temperature_c=11.5) for hour in run.hours))
        if day != NEWEST
        else run
        for run in held
        if run.day == day
    )
    return BaseCase(
        replace(
            inputs,
            slot_at=inputs.slot_at - (NEWEST - day),
            target_days=(day,),
            runs=own,
            history=tuple(run for run in inputs.history if run.day < day),
            meter=tuple(hour for hour in inputs.meter if local_day(inputs, hour.start) < slot_day),
        ),
        tuple(row for row in whole.inverter_ac if row.starts_at < midnight(inputs, day + DAY)),
    )


def _centre(day: date) -> CentreWeather:
    days = [day - offset * DAY for offset in range(HISTORY - 8 - (NEWEST - day).days, -1, -1)]
    held = invented.centre_weather(SITE, days)
    own = invented.centre_weather(SITE, [day], lambda _: 0.55)
    return replace(
        held,
        ensemble={**held.ensemble, **own.ensemble},
        met_office={**held.met_office, **own.met_office},
        weathernext={past: invented.weathernext_light(SITE, past, 0.6) for past in days},
    )


def _plain() -> BaseCase:
    return BaseCase(invented_plant((NEWEST,), HISTORY))


def _stations_out() -> BaseCase:
    return with_stations_out(_plain().inputs, NEWEST - 6 * DAY, NEWEST - 2 * DAY, 0.4)


def _larger_since_the_third_day() -> BaseCase:
    inputs = _plain().inputs
    (first,) = inputs.plant.facts_by_date
    larger = replace(first, first_day=PASS[2], export_limit_mw=1.1 * AC_MW)
    return BaseCase(with_facts(inputs, first, larger))


def _readings_with_gaps() -> BaseCase:
    inputs = _plain().inputs

    def read(hour: MeterHour) -> float | None:
        return None if local_day(inputs, hour.start).day % 6 == 0 else hour.energy_mwh

    return BaseCase(with_meter(inputs, read))


CASES: Mapping[str, Callable[[], BaseCase]] = {
    "plain": _plain,
    "stations_out": _stations_out,
    "larger_plant": _larger_since_the_third_day,
    "gaps": _readings_with_gaps,
}


def _forecast(case: BaseCase, day: date, shared: PassBase | None) -> tuple[object, ...]:
    record = BaseRecord(case.inputs, case.inverter_ac, shared=shared)
    return _figures(centre_forecast(OPEN_BLEND_V7, record, _centre(day), day))


@pytest.mark.parametrize("name", CASES)
def test_a_pass_gives_every_day_the_figures_of_its_own_calculation(name: str) -> None:
    whole, shared = CASES[name](), PassBase()

    for day in PASS:
        case = _as_of(whole, day)
        alone = _forecast(case, day, None)

        assert alone[1] == "issued"
        assert _forecast(case, day, shared) == alone


def test_a_reading_that_changes_between_two_days_is_followed() -> None:
    whole, shared = _plain(), PassBase()
    first, second = _as_of(whole, PASS[0]), _as_of(whole, PASS[1])
    _forecast(first, PASS[0], shared)
    unchanged = _forecast(second, PASS[1], None)
    corrected_day = PASS[1] - 9 * DAY

    def halved(hour: MeterHour) -> float:
        is_corrected = local_day(second.inputs, hour.start) == corrected_day
        return hour.energy_mwh / 2 if is_corrected else hour.energy_mwh

    corrected = BaseCase(with_meter(second.inputs, halved))
    alone = _forecast(corrected, PASS[1], None)

    assert alone != unchanged
    assert _forecast(corrected, PASS[1], shared) == alone


def test_a_service_change_that_only_a_later_day_knows_does_not_reach_an_older_one() -> None:
    whole, shared = _plain(), PassBase()
    newest = _as_of(whole, PASS[0])
    stopped = (InverterAcInService(midnight(whole.inputs, PASS[4]), 0.8 * AC_MW),)
    _forecast(BaseCase(newest.inputs, stopped), PASS[0], shared)
    older = _as_of(whole, PASS[2])

    assert _forecast(older, PASS[2], shared) == _forecast(older, PASS[2], None)


def test_what_a_pass_holds_does_not_grow_with_its_days() -> None:
    inputs: MethodInput = _plain().inputs
    shared = PassBase()

    for day in PASS:
        case = _as_of(BaseCase(inputs), day)
        _forecast(case, day, shared)
        assert len(shared._checked) == len(case.inputs.history)

    assert len(shared._alike_hours._kept) <= 32
    assert len(shared._base_days) <= 256


def _hours(days: int) -> tuple[np.ndarray, np.ndarray]:
    starts = np.arange(days * 24).astype("datetime64[h]").astype("datetime64[s]")
    return starts, np.arange(days * 24) // 24


def _running(values: np.ndarray, asked: list[int]) -> Callable[[int], tuple[np.ndarray, ...]]:
    def since(day: int) -> tuple[np.ndarray, ...]:
        asked.append(day)
        return (values[day * 24 :] * 2,)

    return since


def test_only_the_days_from_the_first_other_bit_on_are_computed_again() -> None:
    alike, asked = AlikeHours(), list[int]()
    starts, days = _hours(6)
    values = np.linspace(0.0, 1.0, len(starts))

    def made(read: np.ndarray) -> np.ndarray:
        count = len(read)
        rows = Read(starts[:count], (read,))
        (result,) = alike.made("twice", "plant", days[:count], rows, _running(read, asked))
        return result

    np.testing.assert_array_equal(made(values.copy()), values * 2)
    np.testing.assert_array_equal(made(values[:96].copy()), values[:96] * 2)
    other = values.copy()
    other[75] = 9.0
    np.testing.assert_array_equal(made(other), other * 2)
    signed = other.copy()
    signed[0] = -0.0
    assert np.signbit(made(signed)[0])

    assert asked == [0, 3, 0]


@pytest.mark.parametrize("other", ["start", "light", "members"])
def test_days_that_share_no_first_row_are_computed_anew(other: str) -> None:
    alike, asked = AlikeHours(), list[int]()
    days = np.arange("2026-12-01", "2026-12-05", dtype="datetime64[D]").astype("datetime64[s]")
    blocks = np.ones((len(days), 5, 10))

    def made(starts: np.ndarray, first: np.ndarray, second: np.ndarray) -> np.ndarray:
        def since(day: int) -> tuple[np.ndarray, ...]:
            asked.append(day)
            return (first[day:].sum(axis=(1, 2)) + second[day:].sum(axis=(1, 2)),)

        read = Read(starts, (first, second))
        index = np.arange(len(starts))
        (result,) = alike.made("light", "plant", index, read, since, days=len(starts))
        return result

    made(days, blocks.copy(), blocks.copy())
    changed = np.ones((3, 5, 12 if other == "members" else 10))
    changed[0, 0, 0] = 3.0
    result = made(days[1:] if other == "start" else days[:3], changed, blocks[1:].copy())

    total = changed[1].sum() + 50
    np.testing.assert_array_equal(result, [total + 2, total, total])
    assert asked == [0, 0]


def test_of_many_calculations_the_last_ones_asked_for_are_kept() -> None:
    alike, asked = AlikeHours(most_names=2), list[int]()
    starts, days = _hours(2)
    values = np.ones(len(starts))
    for name in ("first", "second", "first", "third", "first", "second"):
        read = Read(starts, (values.copy(),))
        alike.made(name, None, days, read, _running(values, asked))

    # The second one made room for the third.
    assert asked == [0] * 4


def test_of_many_days_the_last_ones_asked_for_are_kept(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(pass_base, "_MOST_BASE_DAYS", 2)
    shared, computed = PassBase(), list[bytes]()

    def ask(key: bytes) -> None:
        shared.day_result(key, lambda: computed.append(key))

    for key in (b"first", b"second", b"first", b"third", b"first", b"second"):
        ask(key)

    assert computed == [b"first", b"second", b"third", b"second"]


def test_a_day_without_any_weather_history_is_judged_as_alone() -> None:
    case = _as_of(_plain(), PASS[1])
    without = BaseCase(replace(case.inputs, history=()))
    shared = PassBase()
    _forecast(_as_of(_plain(), PASS[0]), PASS[0], shared)

    assert shared.validated(without.inputs) == PassBase().validated(without.inputs)
    assert shared.validated(without.inputs) == _validated_inputs(without.inputs)


def test_a_result_that_rests_on_something_else_is_computed_anew() -> None:
    alike, asked = AlikeHours(), list[int]()
    starts, days = _hours(2)
    values = np.ones(len(starts))
    for rests_on in ("one layout", "another", "another"):
        read = Read(starts, (values.copy(),))
        alike.made("twice", rests_on, days, read, _running(values, asked))

    assert asked == [0, 0]
    with pytest.raises(ValueError, match="read-only"):
        read.arrays[0][0] = 1
