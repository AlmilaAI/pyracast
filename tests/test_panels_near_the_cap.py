"""Plants with hardly more panels than their cap, which the fits saw only from 1.13 on."""

from collections.abc import Callable, Mapping
from dataclasses import replace
from datetime import date

import numpy as np
import pytest
from django.conf import LazySettings

from pyracast.forecast_method.contract import DayForecast, FloatArray
from pyracast.method_forecasts.calculation import Calculation, recorded_calculation
from pyracast.method_forecasts.inputs import recorded_call, recorded_inputs_match
from pyracast.method_forecasts.replay_reads import run_arm
from pyracast.method_forecasts.scheduler import (
    regions_with_broken_version,
    regions_with_failed_version,
)
from pyracast.plants.capacity import capacity_rows
from pyracast.plants.models import MethodIssue
from pyracast.shared_correction import centre_version
from pyracast.shared_correction.base_record import BaseRecord
from pyracast.shared_correction.centre_version import (
    OPEN_BLEND_V6,
    OPEN_BLEND_V7,
    NotLearntError,
    centre_forecast,
)
from pyracast.shared_correction.correction_file import SharedCorrection
from pyracast.shared_correction.day_net import DayNet
from pyracast.shared_correction.version import BaseDiagnostics, base_forecast, day_inputs
from pyracast.weather_centres.runs import cloud_run, ensemble_run, evening_run
from tests.support.centre_weather import keep
from tests.support.clouded_morning import SITE, by_the_release_before, clouded_plant, updated
from tests.support.forecast_replay import prepare_recorded_issue
from tests.support.last_days import SECOND_CASES, TOMORROW
from tests.support.method_issues import capacity_of, enrol_capacity
from tests.support.morning_history import HOUR, REFERENCE, TODAY, run_morning_schedule
from tests.support.morning_history import TOMORROW as NEXT_DAY
from tests.support.shared_correction import AC_MW, DC_MW, with_facts, with_meter

CASE = SECOND_CASES["tracker"]()
LEAST_LEARNT = 1.13
DCAC = "outside_what_was_learnt:dcac"
CAP_MW = 80.0


def record_of(ratio: float) -> BaseRecord:
    """The laboratory's plant with so many panels for each MW of its cap, read accordingly."""
    inputs = CASE.plant.inputs
    (facts,) = inputs.plant.facts_by_date
    read = with_meter(inputs, lambda hour: hour.energy_mwh * ratio * AC_MW / DC_MW)
    return BaseRecord(with_facts(read, replace(facts, dc_mw=ratio * AC_MW)))


def forecast(record: BaseRecord, version: str = OPEN_BLEND_V7) -> DayForecast:
    return centre_forecast(version, record, CASE.centre, TOMORROW)


def powers(day: DayForecast) -> FloatArray:
    assert day.status == "issued"
    return np.array([hour.power_mw for hour in day.hours], np.float64)


@pytest.fixture
def told(monkeypatch: pytest.MonkeyPatch) -> dict[str, set[float]]:
    """The ratios that the net and every kind of trees were asked with."""
    seen: dict[str, set[float]] = {}
    by_net, by_trees = DayNet.share, SharedCorrection.share

    def net(self: DayNet, inputs: Mapping[str, FloatArray], *rest: object) -> FloatArray:
        seen.setdefault("net", set()).update(inputs["dcac"].tolist())
        return by_net(self, inputs, *rest)  # type: ignore[arg-type]

    def trees(self: SharedCorrection, model: str, inputs: Mapping[str, FloatArray]) -> FloatArray:
        seen.setdefault(model.rstrip("0123456789"), set()).update(inputs["dcac"].tolist())
        return by_trees(self, model, inputs)

    monkeypatch.setattr(DayNet, "share", net)
    monkeypatch.setattr(SharedCorrection, "share", trees)
    return seen


@pytest.mark.parametrize(
    ("ratio", "asked"),
    [
        (1.0, LEAST_LEARNT),
        (1.0617, LEAST_LEARNT),
        (1.1299, LEAST_LEARNT),
        (1.13, 1.13),
        (1.2, 1.2),
        (1.8, 1.8),
    ],
)
def test_from_as_many_panels_as_the_cap_the_version_is_asked_for_the_fewest_it_learnt(
    told: dict[str, set[float]], ratio: float, asked: float
) -> None:
    day = forecast(record_of(ratio))

    assert set(told) == {"net", "T", "F", "second"}
    for ratios in told.values():
        np.testing.assert_allclose(sorted(ratios), asked, rtol=0, atol=1e-12)
    assert isinstance(day.diagnostics, BaseDiagnostics)
    assert day.diagnostics.model == "centres_last_days_and_second"


def test_only_the_question_to_the_version_leaves_the_true_ratio(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    record = record_of(1.06)
    base, day = base_forecast(record, TOMORROW), forecast(record)

    def told_the_fewest(*args: object) -> dict[str, FloatArray]:
        known = day_inputs(*args)  # type: ignore[arg-type]
        np.testing.assert_allclose(known["dcac"], 1.06)
        return known | {"dcac": np.full_like(known["dcac"], LEAST_LEARNT)}

    monkeypatch.setattr(centre_version, "day_inputs", told_the_fewest)
    assert forecast(record_of(1.06)) == day
    assert base_forecast(record, TOMORROW) == base
    assert np.abs(powers(day) - powers(base)).max() > 0.01 * AC_MW
    assert ((powers(day) >= 0) & (powers(day) <= AC_MW)).all()
    assert isinstance(day.diagnostics, BaseDiagnostics)
    assert day.diagnostics.lowest_cap_mw == AC_MW


@pytest.mark.parametrize(
    ("version", "ratio"),
    [(OPEN_BLEND_V7, 0.9999), (OPEN_BLEND_V7, 1.8001), (OPEN_BLEND_V6, 1.06)],
)
def test_every_other_ratio_beyond_what_was_learnt_withholds_the_correction(
    version: str, ratio: float
) -> None:
    with pytest.raises(NotLearntError, match=f"^{DCAC}$"):
        forecast(record_of(ratio), version)


@pytest.fixture
def morning(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> Callable[[], dict[date, MethodIssue]]:
    """The forecasts of a morning for a plant with 1.06 times as many panels as its cap."""
    owner, plant = clouded_plant(monkeypatch, settings, 181)
    (row,) = capacity_rows(capacity_of(plant))
    assert row.export_limit_mw == CAP_MW
    enrol_capacity(plant, owner, REFERENCE - HOUR, (replace(row, dc_capacity_mw=84.8),))
    keep(SITE, *(run(NEXT_DAY) for run in (ensemble_run, evening_run, cloud_run)))

    def run() -> dict[date, MethodIssue]:
        run_morning_schedule(plant, monkeypatch)
        rows = {row.target_date: row for row in MethodIssue.objects.filter(plant=plant)}
        assert {(row.status, row.version) for row in rows.values()} == {("issued", OPEN_BLEND_V7)}
        assert len(rows) == 3
        return rows

    return run


def assert_replays(row: MethodIssue) -> None:
    prepared = prepare_recorded_issue(row)
    assert recorded_inputs_match(row, prepared)
    made = run_arm(row.version, prepared, recorded_call(row).site, row.target_date)
    assert made.day is not None, made.error
    assert made.day.steps == row.steps


@pytest.mark.django_db(transaction=True)
def test_every_day_ahead_is_corrected_and_replays(
    morning: Callable[[], dict[date, MethodIssue]],
) -> None:
    for row in morning().values():
        assert recorded_calculation(row.version, row.inputs).corrected
        assert not {"correction", "correction_withheld", "reserve_for"} & row.diagnostics.keys()
        assert row.capacity.rows.get().dc_capacity_mw == 84.8
        assert_replays(row)


@pytest.mark.django_db(transaction=True)
def test_an_issue_of_the_release_before_keeps_its_base_and_its_reason(
    morning: Callable[[], dict[date, MethodIssue]],
) -> None:
    with by_the_release_before():
        stored = morning()
    for row in stored.values():
        assert row.inputs["calculation"] == {"corrected": False}
        assert row.diagnostics["correction_withheld"] == DCAC
        assert_replays(row)
        row.refresh_from_db()
        assert row.diagnostics["correction_withheld"] == DCAC
    # Nobody is told of a fault: the plant was not one that the version failed for.
    assert not regions_with_failed_version(REFERENCE).exists()
    assert not regions_with_broken_version(REFERENCE)

    ahead = [row for day, row in stored.items() if day > TODAY]
    again = updated(ahead, ahead[0].capacity)

    base = Calculation(OPEN_BLEND_V7, corrected=False)
    for row in ahead:
        made = again[row.pk]
        assert made.values["steps"] == row.steps
        assert recorded_calculation(row.version, made.inputs) == base
        # The plant is no longer one that gets no correction; this issue alone has none.
        assert made.diagnostics["correction_withheld"] == "no_correction_served"
