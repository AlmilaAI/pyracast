import logging
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace
from typing import Any, cast

import pytest
from django.conf import LazySettings
from django.contrib.auth.models import User
from django.test import Client
from django.utils import timezone

from pyracast.db import read_snapshot
from pyracast.forecast_method.contract import (
    DayForecast,
    MeterHour,
    MethodInput,
    MethodOutput,
)
from pyracast.irradiance import local_day_bounds
from pyracast.method_forecasts import issue, version_comparison
from pyracast.method_forecasts.inputs import Prepared, recorded_call
from pyracast.method_forecasts.intraday_reads import intraday_accuracy_report
from pyracast.method_forecasts.version_comparison import record_error_comparison
from pyracast.orchestration.delivery_health import delivery_health
from pyracast.plants.models import MethodIssue, MethodIssueOrigin, Plant
from pyracast.shared_correction import correction_file
from pyracast.shared_correction.version import NewBaseDiagnostics, open_blend_v5_shared
from tests.support.api import verified_admin
from tests.support.forecast_replay import prepare_recorded_issue
from tests.support.method_issues import SLOT, capacity_of, enroll, neutral_plant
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
ALARM = "forecast_version_worse"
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
    row: MethodIssue,
    origin: MethodIssueOrigin = MethodIssueOrigin.LIVE,
    elapsed: Callable[[], float] = lambda: 0.0,
) -> list[MethodIssue]:
    assert row.configuration is not None
    return issue.compute_rows(
        recorded_call(row).site,
        row.configuration,
        prepare_recorded_issue(row),
        elapsed,
        label=row.slot_at,
        origin=origin,
    )


def _clock(seconds: float) -> Callable[[], float]:
    first = iter((5.0,))
    return lambda: next(first, 5.0 + seconds)


def _at_level(level: float) -> Callable[..., MethodOutput]:
    def levelled(day: DayForecast) -> DayForecast:
        known = cast(NewBaseDiagnostics, day.diagnostics)
        return replace(day, diagnostics=replace(known, levels=dict.fromkeys(known.levels, level)))

    def forecast(inputs: MethodInput, inverter_ac: Sequence[Any]) -> MethodOutput:
        output = open_blend_v5_shared(inputs, inverter_ac)
        return replace(output, days=tuple(map(levelled, output.days)))

    return forecast


def _fail(*_: object) -> MethodOutput:
    raise ArithmeticError("no figures")


def test_a_long_record_takes_the_shared_correction_and_keeps_the_usual_forecast_beside(
    seeded: Seed, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    member, plant = seeded(181)
    usual_forecast = issue.forecast

    run_morning_schedule(plant, monkeypatch)

    assert _versions(plant) == {(SHARED, "issued")}
    row = MethodIssue.objects.get(plant=plant, target_date=TOMORROW)
    inputs = prepare_recorded_issue(row).inputs
    (corrected,) = [day for day in open_blend_v5_shared(inputs).days if day.day == TOMORROW]
    (usual,) = [day for day in usual_forecast(USUAL, inputs).days if day.day == TOMORROW]
    assert row.steps is not None
    assert [step["power_mw"] for step in row.steps] == [hour.power_mw for hour in corrected.hours]
    assert row.diagnostics["method"]["model"] == "long"
    assert row.diagnostics["method"]["uncorrected_hours"] < 12
    assert row.diagnostics["usual_forecast"] == {
        "version": USUAL,
        "power_mw": [hour.power_mw for hour in usual.hours],
    }
    client = Client()
    client.force_login(member)
    answer = client.get(
        f"/api/tenants/{plant.region.tenant_id}/regions/{plant.region_id}"
        f"/plants/{plant.pk}/forecast/",
        {"date": TOMORROW.isoformat()},
    )
    assert answer.json()["provisional_record_days"] is None
    assert "usual_forecast" not in answer.content.decode()
    assert "open-blend" not in answer.content.decode()

    for origin in (MethodIssueOrigin.SHADOW, MethodIssueOrigin.RETROSPECTIVE):
        for again in _again(row, origin):
            assert again.version == SHARED
            assert "usual_forecast" not in again.diagnostics

    for seconds, version in ((30.0, SHARED), (30.1, USUAL)):
        late = _again(row, elapsed=_clock(seconds))
        assert {(again.version, again.status) for again in late} == {(version, "issued")}

    with monkeypatch.context() as above_power:
        above_power.setattr(issue, "open_blend_v5_shared", _at_level(1.06))
        assert {(again.version, again.status) for again in _again(row)} == {(USUAL, "issued")}

    def refuse(version: str, inputs: MethodInput) -> MethodOutput:
        output = usual_forecast(version, inputs)
        return replace(
            output,
            days=tuple(
                replace(day, status="short_analog_history", hours=()) for day in output.days
            ),
        )

    with monkeypatch.context() as refusing:
        refusing.setattr(issue, "forecast", refuse)
        assert {(again.version, again.status) for again in _again(row)} == {
            (USUAL, "short_analog_history")
        }

    with monkeypatch.context() as failing, caplog.at_level(logging.ERROR):
        failing.setattr(issue, "forecast", _fail)
        for again in _again(row):
            assert (again.version, again.status) == (SHARED, "issued")
            assert "usual_forecast" not in again.diagnostics
    assert f"version={USUAL} error_type=ArithmeticError" in caplog.text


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
        assert "usual_forecast" not in row.diagnostics
        assert row.payloads is not None
        assert {payload["model_version"] for payload in row.payloads.values()} == {USUAL}


@dataclass
class Compared:
    """A plant with stored day-ahead pairs: served and usual forecast of 10 MW each at noon."""

    plant: Plant
    template: dict[str, Any]
    last: date
    meter: dict[datetime, float]

    def noon(self, day: date) -> datetime:
        return local_day_bounds(day, "Europe/Istanbul")[0] + 12 * HOUR

    def store(
        self,
        day: date,
        *,
        served: float = 10.0,
        usual: float | None = 10.0,
        metered: float | None = 9.0,
        made: int = 1,
        **values: Any,
    ) -> MethodIssue:
        noon = self.noon(day)
        slot = noon - made * DAY - 5 * HOUR
        if metered is not None:
            self.meter[noon] = metered
        beside = {} if usual is None else {"usual_forecast": {"power_mw": [0.0, usual]}}
        steps = [
            {"start": start.isoformat(), "power_mw": power}
            for start, power in ((noon - 12 * HOUR, 0.0), (noon, served))
        ]
        return MethodIssue.objects.create(
            **self.template
            | {
                "version": SHARED,
                "target_date": day,
                "slot_at": slot,
                "reference_at": slot,
                "cutoff_at": noon,
                "issued_at": slot,
                "steps": steps,
                "diagnostics": beside,
            }
            | values
        )

    def comparison(self) -> object:
        rows = [
            MethodIssue(plant=self.plant, diagnostics={"usual_forecast": {}}),
            MethodIssue(plant=self.plant, diagnostics={}),
        ]
        inputs = SimpleNamespace(
            meter=tuple(MeterHour(start, energy) for start, energy in self.meter.items()),
            plant=SimpleNamespace(timezone="Europe/Istanbul"),
        )
        record_error_comparison(rows, cast(Prepared, SimpleNamespace(inputs=inputs)))
        assert rows[1].diagnostics == {}
        return rows[0].diagnostics.get("error_comparison")


@pytest.fixture
def compared(monkeypatch: pytest.MonkeyPatch) -> Compared:
    system, plant = neutral_plant(monkeypatch)
    facts = enroll(system, plant, monkeypatch)
    template: dict[str, Any] = {
        "plant": plant,
        "configuration": plant.current_configuration,
        "facts": facts,
        "capacity": capacity_of(plant),
        "mode": "paid",
        "status": "issued",
        "payloads": {"60": {}},
        "outage_scenarios": {"60": None},
    }
    return Compared(plant, template, SLOT.date() - DAY, {})


def test_the_last_21_metered_days_decide_which_version_was_worse(compared: Compared) -> None:
    last = compared.last
    assert compared.comparison() is None
    for back in range(20):
        compared.store(last - back * DAY, served=11.0)
    compared.store(last - 20 * DAY, metered=None)
    compared.store(last - 21 * DAY, usual=None)
    compared.store(last - 22 * DAY, version=USUAL)
    # Made on the day itself: what a plan could no longer use.
    compared.store(last - 23 * DAY, made=0)
    assert compared.comparison() is None

    compared.store(last - 24 * DAY, served=11.0)
    assert compared.comparison() == {
        "days": 21,
        "error_mwh": 42.0,
        "usual_error_mwh": 21.0,
        "worse": True,
    }

    # A forecast made earlier for the same day and an older day change nothing.
    compared.store(last, served=90.0, made=2)
    compared.store(last - 25 * DAY, served=90.0)
    assert cast(dict[str, Any], compared.comparison())["error_mwh"] == 42.0


@pytest.mark.parametrize(("served", "worse"), [(10.04, False), (10.06, True), (9.0, False)])
def test_five_percent_more_error_is_still_accepted(
    compared: Compared, served: float, worse: bool
) -> None:
    for back in range(21):
        compared.store(compared.last - back * DAY, served=served, usual=10.0)

    assert cast(dict[str, Any], compared.comparison())["worse"] is worse


def test_a_comparison_that_fails_or_takes_too_long_costs_no_forecast(
    compared: Compared, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    for back in range(21):
        compared.store(compared.last - back * DAY)
    damaged = compared.store(compared.last - 21 * DAY, diagnostics={"usual_forecast": {}})

    assert compared.comparison() is None
    assert "error_comparison_failed" in caplog.text
    damaged.delete()
    assert compared.comparison() is not None

    monkeypatch.setattr(version_comparison, "READ_LIMIT", timedelta(milliseconds=1))
    monkeypatch.setattr(
        version_comparison,
        "_compare",
        lambda *_: list(MethodIssue.objects.raw("SELECT id, pg_sleep(1) FROM plants_methodissue")),
    )
    assert compared.comparison() is None
    assert "error_type=OperationalError" in caplog.text


def test_one_alarm_stands_while_the_newest_forecast_carries_a_lost_comparison(
    compared: Compared, monkeypatch: pytest.MonkeyPatch
) -> None:
    today, now = SLOT.date(), SLOT + HOUR

    def raised(at: datetime = now) -> int:
        return delivery_health(at).counts[ALARM]

    def judged(worse: bool) -> dict[str, Any]:
        return {"usual_forecast": {}, "error_comparison": {"worse": worse}}

    assert raised() == 0
    compared.store(today + DAY, made=2, diagnostics=judged(worse=True))
    assert raised() == 1
    assert ALARM in delivery_health(now).alarms

    # One morning answered by the usual version, and one without 21 compared days before it.
    compared.store(today, version=USUAL, diagnostics={}, made=0)
    assert raised() == 1
    monkeypatch.setattr(timezone, "now", lambda: now)
    console, _ = verified_admin()
    listing = console.get("/admin/plants/", {"issue": ALARM}).content.decode()
    assert compared.plant.region.name in listing

    with monkeypatch.context() as back:
        back.setattr(version_comparison, "LONG_RECORD_VERSION", USUAL)
        assert raised() == 0

    assert raised(now + 2 * DAY) == 0
    compared.store(today + DAY, diagnostics=judged(worse=False))
    assert raised() == 0


def test_a_midday_run_on_another_version_than_the_morning_gets_no_pair(
    compared: Compared,
) -> None:
    day = SLOT.date()
    morning = datetime(day.year, day.month, day.day, 5, 40, tzinfo=UTC)
    midday = morning.replace(hour=10, minute=15)
    for version, slot, origin in (
        (USUAL, morning, MethodIssueOrigin.LIVE),
        (SHARED, midday, MethodIssueOrigin.SHADOW),
    ):
        compared.store(
            day + DAY,
            version=version,
            slot_at=slot,
            reference_at=slot,
            issued_at=slot,
            origin=origin,
        )

    with read_snapshot():
        report = intraday_accuracy_report(compared.plant, day, day + 2 * DAY, midday + 3 * DAY)

    assert report.shadow_issues_in_span == 1
    assert report.excluded_without_morning_baseline == 1
