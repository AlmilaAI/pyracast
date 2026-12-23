import logging
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime, time, timedelta
from importlib import import_module
from types import SimpleNamespace
from typing import Any, cast

import numpy as np
import pytest
from django.apps import apps
from django.conf import LazySettings
from django.contrib.auth.models import User
from django.db import connection
from django.test import Client
from django.utils import timezone
from dramatiq.brokers.stub import StubBroker

from pyracast import update_clock
from pyracast.db import read_snapshot
from pyracast.forecast_method.contract import (
    DayForecast,
    MeterHour,
    MethodInput,
    MethodOutput,
)
from pyracast.forecast_method.levels import fit_levels
from pyracast.irradiance import local_day_bounds
from pyracast.method_forecasts import issue, runtime, version_comparison
from pyracast.method_forecasts.inputs import Prepared, recorded_call
from pyracast.method_forecasts.intraday_reads import intraday_accuracy_report
from pyracast.method_forecasts.models import MethodSlotJob, SlotPhase, SlotStatus, UsualVersionStay
from pyracast.method_forecasts.runtime import deliver_method_issue
from pyracast.method_forecasts.version_comparison import leave_usual_version
from pyracast.orchestration.delivery_health import delivery_health
from pyracast.orchestration.dispatcher import phases
from pyracast.orchestration.kinds import register_actors
from pyracast.plants.models import MethodIssue, MethodIssueOrigin, Plant
from pyracast.shared_correction import correction_file
from pyracast.shared_correction.base_record import BaseRecord
from pyracast.shared_correction.level_fits import LevelFits
from pyracast.shared_correction.repaired_base import _span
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
MIDDAY = REFERENCE.replace(hour=10, minute=15)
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

    def forecast(record: BaseRecord) -> MethodOutput:
        output = open_blend_v5_shared(record)
        return replace(output, days=tuple(map(levelled, output.days)))

    return forecast


def _shared(inputs: MethodInput) -> MethodOutput:
    return open_blend_v5_shared(BaseRecord(inputs))


def _fail(*_: object) -> MethodOutput:
    raise ArithmeticError("no figures")


def _run_midday(plant: Plant, monkeypatch: pytest.MonkeyPatch) -> MethodSlotJob:
    monkeypatch.setattr(
        update_clock,
        "SHADOW_SCHEDULES",
        (update_clock.DatedShadowSchedule(TODAY, (time(10, 15, tzinfo=UTC),)),),
    )
    monkeypatch.setattr(timezone, "now", lambda: MIDDAY)
    dict(phases(register_actors(StubBroker()), MIDDAY))["method"]()
    job = MethodSlotJob.objects.get(plant=plant, slot_at=MIDDAY)
    assert job.phase == SlotPhase.SHADOW
    deliver_method_issue(job.pk)
    job.refresh_from_db()
    return job


def _beside(plant: Plant) -> MethodIssue | None:
    return MethodIssue.objects.filter(plant=plant, origin=MethodIssueOrigin.SHADOW).first()


def _powers(row: MethodIssue) -> list[float]:
    assert row.steps is not None
    return [step["power_mw"] for step in row.steps]


def _computed(row: MethodIssue, method: Callable[[MethodInput], MethodOutput]) -> list[float]:
    (day,) = [
        day for day in method(prepare_recorded_issue(row).inputs).days if day.day == row.target_date
    ]
    return [cast(float, hour.power_mw) for hour in day.hours]


def test_a_new_long_record_takes_the_shared_correction_and_the_usual_version_follows_unseen(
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

    assert _run_midday(plant, monkeypatch).status == SlotStatus.NO_NEW_RUN
    beside = _beside(plant)
    assert beside is not None
    assert (beside.version, beside.slot_at, beside.target_date) == (USUAL, row.slot_at, TOMORROW)
    assert _powers(beside) == _computed(row, lambda inputs: usual_forecast(USUAL, inputs))
    assert beside.diagnostics["error_comparison"] is None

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
        assert issue.issue_beside(row, SHARED, prepare_recorded_issue(row), lambda: 0.0) is None
    withheld = f"method_version_withheld plant_id={plant.pk} version={SHARED}"
    assert caplog.messages.count(f"{withheld} statuses=facts_incomplete") == 2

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
    UsualVersionStay.objects.create(
        plant=long, left_on=TODAY, usual_error_mwh=2, long_record_error_mwh=1
    )
    UsualVersionStay.objects.create(plant=short)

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
    # What stands in for a failed version is no rival of it, and a short record has none.
    for plant in (long, short):
        _run_midday(plant, monkeypatch)
        assert _beside(plant) is None
    assert UsualVersionStay.objects.get(plant=short).left_on is None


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


def _pairs_before_today(row: MethodIssue, days: int, usual: float, shared: float) -> None:
    """Day-ahead forecasts of the last metered days, each a share of the stored one."""
    assert row.steps is not None
    for back in range(1, days + 1):
        day = TODAY - back * DAY
        shift = row.target_date - day
        for version, share, origin in (
            (USUAL, usual, MethodIssueOrigin.LIVE),
            (SHARED, shared, MethodIssueOrigin.SHADOW),
        ):
            pair = MethodIssue.objects.get(pk=row.pk)
            pair.pk = None
            pair._state.adding = True
            pair.version, pair.origin, pair.target_date = version, origin, day
            pair.slot_at -= shift
            pair.reference_at -= shift
            pair.issued_at -= shift
            pair.cutoff_at -= shift
            pair.steps = [
                step
                | {
                    "start": (datetime.fromisoformat(step["start"]) - shift).isoformat(),
                    "power_mw": step["power_mw"] * share,
                }
                for step in row.steps
            ]
            pair.save()


def test_a_plant_on_the_usual_version_goes_over_once_after_21_better_days(
    seeded: Seed, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    _, plant = seeded(181)
    stay = UsualVersionStay.objects.create(plant=plant)
    run_morning_schedule(plant, monkeypatch)

    assert _versions(plant) == {(USUAL, "issued")}
    row = MethodIssue.objects.get(plant=plant, target_date=TOMORROW)
    assert _powers(row) == _computed(row, lambda inputs: issue.forecast(USUAL, inputs))

    _pairs_before_today(row, 21, usual=0.2, shared=1.0)
    with monkeypatch.context() as failing, caplog.at_level(logging.ERROR):
        failing.setattr(runtime, "forecast_beside", _fail)
        job = _run_midday(plant, monkeypatch)
    assert job.status == SlotStatus.NO_NEW_RUN
    assert "forecast_beside_failed" in caplog.text
    lost = SimpleNamespace(job=SimpleNamespace(attempts=1, plant=plant, plant_id=plant.pk))
    lost.job.slot_at, lost.current = MIDDAY, lambda: None
    caplog.clear()
    runtime._keep_forecast_beside(cast(Any, lost), lambda: 0.0)
    assert "forecast_beside_failed" in caplog.text
    assert "LeaseLostError" in caplog.text
    MethodSlotJob.objects.filter(pk=job.pk).update(attempts=1, status=SlotStatus.RETRY)
    _run_midday(plant, monkeypatch)
    today = MethodIssue.objects.filter(
        plant=plant, reference_at=REFERENCE, origin=MethodIssueOrigin.SHADOW
    )
    assert not today.exists()

    job.delete()
    with monkeypatch.context() as above_power, caplog.at_level(logging.WARNING):
        above_power.setattr(issue, "open_blend_v5_shared", _at_level(1.06))
        job = _run_midday(plant, monkeypatch)
    assert f"method_version_withheld plant_id={plant.pk} version={SHARED}" in caplog.text
    assert not today.exists()
    assert UsualVersionStay.objects.get(plant=plant).left_on is None

    job.delete()
    _run_midday(plant, monkeypatch)
    beside = today.get()
    assert beside.version == SHARED
    assert _powers(beside) == _computed(row, _shared)
    errors = beside.diagnostics["error_comparison"]
    assert (errors["days"], errors["long_record_mwh"] < errors["usual_mwh"]) == (21, True)
    stay.refresh_from_db()
    assert (stay.left_on, stay.usual_error_mwh, stay.long_record_error_mwh) == (
        TOMORROW,
        errors["usual_mwh"],
        errors["long_record_mwh"],
    )

    # The rest of the day stays on the version its mail was made by; an estimate of a past day
    # made now does too.
    for origin in MethodIssueOrigin:
        assert {again.version for again in _again(row, origin)} == {USUAL}
    tomorrow = REFERENCE + DAY
    run_morning_schedule(plant, monkeypatch, reference=tomorrow)
    made = MethodIssue.objects.filter(plant=plant, reference_at=tomorrow)
    assert set(made.values_list("version", "status")) == {(SHARED, "issued")}
    assert made.count() == 3
    assert {again.version for again in _again(row)} == {USUAL}
    assert {again.version for again in _again(row, MethodIssueOrigin.RETROSPECTIVE)} == {SHARED}


@dataclass
class Compared:
    """A plant with day-ahead pairs, each version with one figure at noon."""

    plant: Plant
    template: dict[str, Any]
    last: date
    meter: dict[datetime, float] = field(default_factory=dict)

    def noon(self, day: date) -> datetime:
        return local_day_bounds(day, "Europe/Istanbul")[0] + 12 * HOUR

    def store(self, day: date, version: str, power_mw: float = 10.0, **values: Any) -> MethodIssue:
        noon = self.noon(day)
        slot = noon - DAY - 200 * timedelta(minutes=1)
        steps = [
            {"start": start.isoformat(), "power_mw": power}
            for start, power in ((noon - 12 * HOUR, 0.0), (noon, power_mw))
        ]
        return MethodIssue.objects.create(
            **self.template
            | {
                "version": version,
                "target_date": day,
                "slot_at": slot,
                "reference_at": slot,
                "cutoff_at": noon,
                "issued_at": slot,
                "steps": steps,
            }
            | values
        )

    def pair(
        self,
        day: date,
        *,
        usual: float = 10.0,
        shared: float = 10.0,
        metered: float | None = 9.0,
        **values: Any,
    ) -> None:
        if metered is not None:
            self.meter[self.noon(day)] = metered
        self.store(day, USUAL, usual, **values)
        self.store(day, SHARED, shared, origin=MethodIssueOrigin.SHADOW, **values)

    def comparison(self) -> dict[str, Any] | None:
        inputs = SimpleNamespace(
            meter=tuple(MeterHour(start, energy) for start, energy in self.meter.items()),
            plant=SimpleNamespace(timezone="Europe/Istanbul"),
        )
        prepared = cast(Prepared, SimpleNamespace(inputs=inputs))
        return version_comparison._error_comparison(self.plant.pk, prepared)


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
    return Compared(plant, template, SLOT.date() - DAY)


def test_only_21_metered_days_with_both_forecasts_are_compared(compared: Compared) -> None:
    last = compared.last
    assert compared.comparison() is None
    for back in range(20):
        compared.pair(last - back * DAY, shared=11.0)
    compared.pair(last - 20 * DAY, metered=None)
    compared.meter[compared.noon(last - 21 * DAY)] = 9.0
    compared.store(last - 21 * DAY, USUAL)
    assert compared.comparison() is None

    compared.pair(last - 22 * DAY, shared=11.0)
    assert compared.comparison() == {"days": 21, "usual_mwh": 21.0, "long_record_mwh": 42.0}

    # An older day and an earlier check of the same morning change nothing.
    compared.pair(last - 23 * DAY, shared=90.0)
    earlier = compared.noon(last) - DAY - 5 * HOUR
    compared.pair(last, shared=90.0, slot_at=earlier, reference_at=earlier)
    errors = compared.comparison()
    assert errors is not None
    assert errors["long_record_mwh"] == 42.0


def test_the_going_over_stands_and_needs_a_lower_error(compared: Compared) -> None:
    stay = UsualVersionStay.objects.create(plant=compared.plant)
    day = SLOT.date() + DAY

    def judge(usual: float, shared: float, target: date = day) -> tuple[date | None, float | None]:
        comparison = {"days": 21, "usual_mwh": usual, "long_record_mwh": shared}
        leave_usual_version(
            MethodIssue(
                plant=compared.plant,
                target_date=target,
                diagnostics={"error_comparison": comparison},
            )
        )
        stay.refresh_from_db()
        return stay.left_on, stay.long_record_error_mwh

    assert judge(100.0, 100.0) == (None, None)
    assert judge(100.0, 99.0) == (day, 99.0)
    # A later meter correction turned the comparison round.
    assert judge(99.0, 100.0, day + DAY) == (day, 99.0)
    assert judge(100.0, 50.0, day + DAY) == (day, 99.0)


def test_the_plants_served_when_the_version_begins_stay_on_the_usual_one(
    compared: Compared, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, later = neutral_plant(monkeypatch, label="later")
    system, moved = neutral_plant(monkeypatch, label="moved")
    template: dict[str, Any] = {
        "plant": moved,
        "configuration": moved.current_configuration,
        "facts": enroll(system, moved, monkeypatch),
        "capacity": capacity_of(moved),
    }
    compared.store(compared.last - DAY, SHORT)
    compared.store(compared.last, USUAL)
    compared.store(compared.last - DAY, USUAL, **template)
    compared.store(compared.last, SHORT, **template)
    migration = import_module("pyracast.method_forecasts.migrations.0014_usual_version_stay")

    migration.keep_the_version_that_serves(apps, SimpleNamespace(connection=connection))

    assert list(UsualVersionStay.objects.values_list("plant", "left_on")) == [
        (compared.plant.pk, None)
    ]
    assert later.pk != compared.plant.pk


def test_the_alarm_judges_ten_plants_together(
    compared: Compared, monkeypatch: pytest.MonkeyPatch
) -> None:
    today, now = SLOT.date(), SLOT + HOUR

    def judged(plant: Plant, shared: float, day: date = today, **template: Any) -> None:
        errors = {"days": 21, "usual_mwh": 100.0, "long_record_mwh": shared}
        compared.store(
            day,
            USUAL,
            plant=plant,
            origin=MethodIssueOrigin.SHADOW,
            diagnostics={"error_comparison": errors},
            **template,
        )

    def raised(at: datetime = now) -> int:
        return delivery_health(at).counts[ALARM]

    # A plant still on the usual version is no part of it, nor one without 21 days.
    compared.store(
        today,
        SHARED,
        origin=MethodIssueOrigin.SHADOW,
        diagnostics={"error_comparison": {"days": 21, "usual_mwh": 1.0, "long_record_mwh": 900.0}},
    )
    compared.store(
        today,
        USUAL,
        slot_at=now,
        issued_at=now,
        origin=MethodIssueOrigin.SHADOW,
        diagnostics={"error_comparison": None},
    )
    others: list[tuple[Plant, dict[str, Any]]] = []
    for number in range(10):
        system, plant = neutral_plant(monkeypatch, label=f"pool-{number}")
        template: dict[str, Any] = {
            "configuration": plant.current_configuration,
            "facts": enroll(system, plant, monkeypatch),
            "capacity": capacity_of(plant),
        }
        others.append((plant, template))
    for plant, template in others[:9]:
        judged(plant, 99.0 if plant == others[0][0] else 106.0, **template)
    assert raised() == 0

    judged(others[9][0], 106.0, **others[9][1])
    assert raised() == 9
    assert ALARM in delivery_health(now).alarms
    monkeypatch.setattr(timezone, "now", lambda: now)
    console, _ = verified_admin()
    listing = console.get("/admin/plants/", {"issue": ALARM}).content.decode()
    assert others[9][0].region.name in listing
    assert others[0][0].region.name not in listing

    with monkeypatch.context() as back:
        back.setattr(issue, "LONG_RECORD_VERSION", USUAL)
        assert raised() == 0
    assert raised(now + 21 * DAY) == 0

    # The newest comparison of a plant counts: 1,048 against 1,000.
    judged(others[9][0], 101.0, today + DAY, **others[9][1])
    assert raised() == 0


def test_a_midday_run_on_another_version_than_the_morning_gets_no_pair(
    compared: Compared,
) -> None:
    day = SLOT.date()
    morning = datetime(day.year, day.month, day.day, 5, 40, tzinfo=UTC)
    midday = morning.replace(hour=10, minute=15)
    for version, slot, origin, diagnostics in (
        (USUAL, morning, MethodIssueOrigin.LIVE, {}),
        (SHARED, morning, MethodIssueOrigin.SHADOW, {"error_comparison": None}),
        (SHARED, midday, MethodIssueOrigin.SHADOW, {}),
    ):
        compared.store(
            day + DAY,
            version,
            slot_at=slot,
            reference_at=slot,
            issued_at=slot,
            origin=origin,
            diagnostics=diagnostics,
        )

    with read_snapshot():
        report = intraday_accuracy_report(compared.plant, day, day + 2 * DAY, midday + 3 * DAY)

    assert report.shadow_issues_in_span == 1
    assert report.excluded_without_morning_baseline == 1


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
