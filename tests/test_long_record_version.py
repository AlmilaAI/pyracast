import logging
from collections.abc import Callable, Iterator
from dataclasses import replace
from datetime import date
from typing import cast

import numpy as np
import pytest
from django.conf import LazySettings
from django.contrib.auth.models import User
from django.test import Client
from django.utils import timezone

from pyracast.forecast_method.contract import (
    DayForecast,
    MethodInput,
    MethodOutput,
)
from pyracast.forecast_method.levels import fit_levels
from pyracast.method_forecasts import issue
from pyracast.method_forecasts.inputs import recorded_call
from pyracast.plants.models import MethodIssue, MethodIssueOrigin, Plant
from pyracast.shared_correction import correction_file
from pyracast.shared_correction.base_record import BaseRecord
from pyracast.shared_correction.level_fits import LevelFits
from pyracast.shared_correction.repaired_base import _span
from pyracast.shared_correction.version import NewBaseDiagnostics, open_blend_v5_shared
from tests.support.forecast_replay import prepare_recorded_issue
from tests.support.morning_history import (
    DAY,
    HOUR,
    REFERENCE,
    TODAY,
    TOMORROW,
    make_tracker_site,
    run_morning_schedule,
    seed_meter_days,
    seed_weather_history,
    solar_transport,
)

pytestmark = pytest.mark.django_db(transaction=True)

SHORT, SHARED, USUAL = "open-blend-v5", "open-blend-v5-shared", "open-blend-v4"
type Seed = Callable[[int], tuple[User, Plant]]


@pytest.fixture
def seeded(monkeypatch: pytest.MonkeyPatch, settings: LazySettings) -> Seed:
    solar_transport(monkeypatch, settings)
    monkeypatch.setattr(timezone, "now", lambda: REFERENCE - HOUR)

    def seed(days: int) -> tuple[User, Plant]:
        first = TODAY - days * DAY
        member, _, _, _, plant = make_tracker_site(
            label=f"record-{days}", first_day=min(first, date(2026, 11, 1))
        )
        seed_weather_history(39.0, 35.0, first, TODAY - DAY)
        seed_meter_days(plant, member, first, TODAY - DAY)
        return member, plant

    return seed


@pytest.fixture
def damaged_file(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    correction_file.shared_correction.cache_clear()
    monkeypatch.setattr(correction_file, "FILE_SHA256", "0" * 64)
    yield
    correction_file.shared_correction.cache_clear()


def _versions(plant: Plant) -> set[tuple[str, str]]:
    rows = MethodIssue.objects.filter(plant=plant, origin=MethodIssueOrigin.LIVE)
    return set(rows.values_list("version", "status"))


def _again(
    row: MethodIssue, origin: MethodIssueOrigin = MethodIssueOrigin.LIVE
) -> list[MethodIssue]:
    assert row.configuration is not None
    return issue.compute_rows(
        recorded_call(row).site,
        row.configuration,
        prepare_recorded_issue(row),
        lambda: 0.0,
        label=row.slot_at,
        origin=origin,
    )


def _at_level(level: float) -> Callable[..., MethodOutput]:
    def levelled(day: DayForecast) -> DayForecast:
        known = cast(NewBaseDiagnostics, day.diagnostics)
        return replace(day, diagnostics=replace(known, levels=dict.fromkeys(known.levels, level)))

    def forecast(record: BaseRecord, days: tuple[date, ...] | None = None) -> MethodOutput:
        output = open_blend_v5_shared(record, days)
        return replace(output, days=tuple(map(levelled, output.days)))

    return forecast


def _shared(inputs: MethodInput) -> MethodOutput:
    return open_blend_v5_shared(BaseRecord(inputs))


def _fail(*_: object) -> MethodOutput:
    raise ArithmeticError("no figures")


def _powers(row: MethodIssue) -> list[float]:
    assert row.steps is not None
    return [step["power_mw"] for step in row.steps]


def _computed(row: MethodIssue, method: Callable[[MethodInput], MethodOutput]) -> list[float]:
    (day,) = [
        day for day in method(prepare_recorded_issue(row).inputs).days if day.day == row.target_date
    ]
    return [cast(float, hour.power_mw) for hour in day.hours]


def test_a_long_record_takes_the_shared_correction_alone(
    seeded: Seed, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    member, plant = seeded(181)
    usual_forecast = issue.forecast
    calls: list[str] = []

    def count(version: str, inputs: MethodInput) -> MethodOutput:
        calls.append(version)
        return usual_forecast(version, inputs)

    monkeypatch.setattr(issue, "forecast", count)
    run_morning_schedule(plant, monkeypatch)

    assert _versions(plant) == {(SHARED, "issued")}
    assert calls == []
    row = MethodIssue.objects.get(plant=plant, target_date=TOMORROW)
    assert _powers(row) == _computed(row, _shared)
    assert row.diagnostics["method"]["model"] == "long"
    assert row.diagnostics["method"]["uncorrected_hours"] < 12

    client = Client()
    client.force_login(member)
    answer = client.get(
        f"/api/tenants/{plant.region.tenant_id}/regions/{plant.region_id}"
        f"/plants/{plant.pk}/forecast/",
        {"date": TOMORROW.isoformat()},
    )
    assert answer.json()["provisional_record_days"] is None
    assert "open-blend" not in answer.content.decode()

    calls.clear()
    for origin in (MethodIssueOrigin.SHADOW, MethodIssueOrigin.RETROSPECTIVE):
        assert {again.version for again in _again(row, origin)} == {SHARED}
    assert calls == []

    with monkeypatch.context() as above_power, caplog.at_level(logging.WARNING):
        above_power.setattr(issue, "open_blend_v5_shared", _at_level(1.06))
        assert {(again.version, again.status) for again in _again(row)} == {(USUAL, "issued")}
    withheld = f"method_version_withheld plant_id={plant.pk} version={SHARED}"
    assert caplog.messages.count(f"{withheld} statuses=facts_incomplete") == 1

    with monkeypatch.context() as failing, caplog.at_level(logging.ERROR):
        failing.setattr(issue, "forecast", _fail)
        failing.setattr(issue, "open_blend_v5_shared", _fail)
        assert {(again.version, again.status) for again in _again(row)} == {(USUAL, "method_error")}
    for version in (SHARED, USUAL):
        assert f"version={version} error_type=ArithmeticError" in caplog.text


@pytest.mark.usefixtures("damaged_file")
def test_a_damaged_file_leaves_long_records_to_the_usual_version_and_short_ones_alone(
    seeded: Seed, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    (_, long), (_, short) = seeded(182), seeded(20)
    with caplog.at_level(logging.ERROR):
        run_morning_schedule(long, monkeypatch)
        run_morning_schedule(short, monkeypatch)

    assert _versions(long) == {(USUAL, "issued")}
    assert _versions(short) == {(SHORT, "issued")}
    failures = [text for text in caplog.messages if text.startswith("method_version_failed")]
    assert failures
    assert all(
        f"plant_id={long.pk} version={SHARED} error_type=DamagedCorrectionFileError" in text
        for text in failures
    )
    for row in MethodIssue.objects.filter(plant=long):
        assert row.payloads is not None
        assert {payload["model_version"] for payload in row.payloads.values()} == {USUAL}


def test_an_estimate_of_a_past_day_counts_only_a_record_that_may_be_long(
    seeded: Seed, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    _, plant = seeded(20)
    run_morning_schedule(plant, monkeypatch)
    row = MethodIssue.objects.get(plant=plant, target_date=TOMORROW)
    monkeypatch.setattr(issue, "record_days", _fail)

    with caplog.at_level(logging.ERROR):
        past = _again(row, MethodIssueOrigin.RETROSPECTIVE)

    assert {again.version for again in past} == {USUAL}
    assert "method_version_failed" not in caplog.text


def test_one_fit_gives_every_span_of_the_record_its_own_levels(
    seeded: Seed, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, plant = seeded(60)
    run_morning_schedule(plant, monkeypatch)
    row = MethodIssue.objects.get(plant=plant, target_date=TOMORROW)
    record = BaseRecord(prepare_recorded_issue(row).inputs)
    last = len(record.world.days) - 1
    for member, matrices in record.chains.items():
        fits = LevelFits.of(record.world, matrices.power_mw)
        for first, end in ((0, last), (0, 40), (17, 50), (last - 32, last)):
            world, chains = _span(record.world, record.chains, first, end)
            expected = fit_levels(world, chains[member].power_mw, world.meter_mwh)
            assert np.isfinite(expected).any()
            np.testing.assert_array_equal(fits.levels(first, end), expected)
# Run once beside this change.
