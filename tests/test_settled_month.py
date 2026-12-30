from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta

import numpy as np
import pytest
from django.conf import LazySettings
from django.db import OperationalError
from django.utils import timezone

from pyracast.background.draining import DRAINING
from pyracast.forecast_method.contract import FloatArray
from pyracast.local_time import local_day_bounds
from pyracast.metering.models import EpiasConnection
from pyracast.method_forecasts import past_delivery, past_schedule, settled_month
from pyracast.method_forecasts.models import (
    KeptPast,
    MethodCheck,
    MethodSlotJob,
    SettledTermsMonth,
)
from pyracast.method_forecasts.pass_work import PassWork
from pyracast.method_forecasts.settled_month import (
    ComparedDay,
    compare_day,
    compare_settled_months,
)
from pyracast.method_forecasts.settled_terms_score import switched_off
from pyracast.plants import present_version
from pyracast.plants.capacity import capacity_rows
from pyracast.plants.models import MethodIssue, Plant, PlantConfiguration, ProductionObservation
from pyracast.weather_centres.models import CentreRun
from pyracast.weather_centres.runs import cloud_run, ensemble_run, evening_run, weathernext_runs
from tests.support.centre_weather import keep
from tests.support.clouded_morning import (
    SITE,
    clouded_environment,
    clouded_plant,
    share_of_light,
)
from tests.support.meter_periods import meter_source
from tests.support.method_issues import capacity_of
from tests.support.morning_history import (
    DAY,
    REFERENCE,
    TODAY,
    TOMORROW,
    run_morning_schedule,
)
from tests.support.plant_operations import replace_capacity_rows
from tests.support.prepared_rows import prepared
from tests.support.provisional_measurements import acquisition

pytestmark = pytest.mark.django_db(transaction=True)

RECORD_DAYS = 45
LAST_SETTLED = TODAY - 10 * DAY
LATE = 2
NOVEMBER, DECEMBER = date(2026, 11, 1), date(2026, 12, 1)
# A night in January, when nothing else is due.
LATER = datetime(2027, 1, 20, 20, tzinfo=UTC)


def _values(energies: FloatArray) -> list[str | None]:
    return [str(round(float(energy), 3)) for energy in energies]


def _energies(day: date) -> FloatArray:
    start = local_day_bounds(day, "Europe/Istanbul")[0]
    curve = np.sin(np.pi * np.clip((np.arange(24) + 0.5 - 7) / 10, 0, 1))
    light = [share_of_light(start + hour * timedelta(hours=1)) for hour in range(24)]
    energies: FloatArray = np.round(60 * curve * np.array(light), 3)
    return energies


def _source(plant: Plant) -> tuple[PlantConfiguration, EpiasConnection]:
    configuration = plant.current_configuration
    assert configuration is not None
    return configuration, EpiasConnection.objects.get(plant=plant)


def _settle(plant: Plant, first: date, last: date) -> None:
    for n in range((last - first).days + 1):
        day = first + n * DAY
        acquisition(_source(plant), "settlement_injection", day=day, values=_values(_energies(day)))


@pytest.fixture(autouse=True)
def silent_kept_past(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(past_schedule, "_last", None)


@pytest.fixture
def plant(monkeypatch: pytest.MonkeyPatch, settings: LazySettings) -> Plant:
    """Its live meter is two hours late; it has a forecast of one December day."""

    def build() -> int:
        owner, plant = clouded_plant(monkeypatch, settings, RECORD_DAYS)
        ProductionObservation.objects.filter(plant=plant).delete()
        (row,) = capacity_rows(capacity_of(plant))
        solar = replace(
            row,
            storage=replace(row.storage, present=False),
            other_generation=replace(row.other_generation, present=False),
        )
        replace_capacity_rows(plant, (solar,))
        meter_source(plant, owner)
        first = TODAY - RECORD_DAYS * DAY
        days = [first + n * DAY for n in range(RECORD_DAYS)]
        live = np.roll(np.concatenate([_energies(day) for day in days]), LATE).reshape(-1, 24)
        for day, energies in zip(days, live, strict=True):
            acquisition(_source(plant), day=day, values=_values(energies))
        _settle(plant, first, LAST_SETTLED)
        runs = keep(
            SITE,
            evening_run(TODAY),
            weathernext_runs(TODAY)[1],
            ensemble_run(TOMORROW),
            evening_run(TOMORROW),
            cloud_run(TOMORROW),
            *weathernext_runs(TOMORROW),
        )
        early = REFERENCE - timedelta(minutes=5)
        CentreRun.objects.filter(pk__in=[run.pk for run in runs]).update(
            published_at=early, read_at=early
        )
        run_morning_schedule(plant, monkeypatch)
        return plant.pk

    pk = prepared("settled_month", build)
    clouded_environment(monkeypatch, settings)
    return Plant.objects.select_related("region__tenant", "current_configuration").get(pk=pk)


def _issue(plant: Plant) -> MethodIssue:
    return MethodIssue.objects.select_related(
        "configuration", "facts", "capacity", "plant__region__tenant"
    ).get(plant=plant, target_date=TOMORROW)


def _powers(issue: MethodIssue) -> FloatArray:
    assert issue.steps
    return np.array([step["power_mw"] for step in issue.steps])


def test_a_day_is_judged_by_the_two_forecasts_its_morning_could_have_made(
    plant: Plant, monkeypatch: pytest.MonkeyPatch
) -> None:
    as_issued = _powers(_issue(plant))
    with monkeypatch.context() as patched:
        patched.setattr(present_version, "SETTLED_TERMS", True)
        MethodIssue.objects.filter(plant=plant).delete()
        MethodCheck.objects.filter(job__plant=plant).delete()
        MethodSlotJob.objects.filter(plant=plant).delete()
        run_morning_schedule(plant, patched)
    in_settled_terms = _powers(_issue(plant))
    assert np.abs(in_settled_terms - as_issued).max() > 1

    assert compare_day(_issue(plant), LATER, PassWork(plant.pk)) is None
    _settle(plant, TOMORROW, TOMORROW)
    truth = _energies(TOMORROW)
    added = np.abs(in_settled_terms - truth).sum() - np.abs(as_issued - truth).sum()
    found = compare_day(_issue(plant), LATER, PassWork(plant.pk))
    assert found is not None
    assert found.differs
    assert found.energy_mwh == pytest.approx(truth.sum())
    assert found.added_miss_mwh == pytest.approx(added, abs=1e-3)
    assert added < 0


def _always() -> bool:
    return True


def _december_settled(plant: Plant, monkeypatch: pytest.MonkeyPatch) -> None:
    _settle(plant, date(2026, 12, 31), date(2026, 12, 31))
    monkeypatch.setattr(timezone, "now", lambda: LATER)


def _three_days(plant: Plant) -> list[date]:
    """The one stored forecast stands for three days of December."""
    held = _issue(plant)
    days = [TOMORROW + n * DAY for n in range(3)]
    for n, day in enumerate(days[1:], 1):
        held.pk = None
        held.target_date = day
        held.slot_at = held.reference_at = REFERENCE + n * DAY
        held.issued_at = held.slot_at
        held.cutoff_at = held.slot_at + DAY
        held.save(force_insert=True)
    return days


def _record(monkeypatch: pytest.MonkeyPatch, then: Callable[[date], None]) -> list[date]:
    seen: list[date] = []

    def compared(issue: MethodIssue, *_: object) -> ComparedDay:
        seen.append(issue.target_date)
        then(issue.target_date)
        return ComparedDay(True, 100, 2)

    monkeypatch.setattr(settled_month, "compare_day", compared)
    return seen


def test_the_last_two_settled_months_are_added_up_once(
    plant: Plant, monkeypatch: pytest.MonkeyPatch
) -> None:
    days = _three_days(plant)
    monkeypatch.setattr(timezone, "now", lambda: LATER)
    seen = _record(monkeypatch, lambda _: None)
    compare_settled_months(_always)
    assert seen == []
    _december_settled(plant, monkeypatch)
    compare_settled_months(_always)
    compare_settled_months(_always)
    assert seen == days
    assert set(
        SettledTermsMonth.objects.values_list(
            "month", "through", "different_days", "energy_mwh", "added_miss_mwh", "finished_at"
        )
    ) >= {(DECEMBER, days[-1], 3, 300, 6, LATER), (NOVEMBER, None, 0, 0, 0, LATER)}
    assert switched_off(plant.pk, LATER)


def test_a_release_or_waiting_work_stops_it_before_the_next_day(
    plant: Plant, monkeypatch: pytest.MonkeyPatch
) -> None:
    days = _three_days(plant)
    _december_settled(plant, monkeypatch)
    seen = _record(monkeypatch, lambda _: DRAINING.set())
    try:
        compare_settled_months(_always)
    finally:
        DRAINING.clear()
    assert seen == days[:1]

    def another_waits(_: date) -> None:
        KeptPast.objects.create(
            plant=plant, target_date=LATER.date() + DAY, members=b"members", due_at=LATER
        )

    seen = _record(monkeypatch, another_waits)
    compare_settled_months(_always)
    assert seen == days[1:2]
    compare_settled_months(_always)
    assert seen == days[1:2]
    KeptPast.objects.all().delete()
    seen = _record(monkeypatch, lambda _: None)
    compare_settled_months(lambda: not seen)
    assert seen == days[2:]
    row = SettledTermsMonth.objects.get(month=DECEMBER)
    assert (row.different_days, row.finished_at) == (3, None)
    compare_settled_months(_always)
    row.refresh_from_db()
    assert row.finished_at == LATER


def test_a_day_that_fails_says_nothing_and_a_lost_database_stops_the_pass(
    plant: Plant, monkeypatch: pytest.MonkeyPatch
) -> None:
    days = _three_days(plant)
    _december_settled(plant, monkeypatch)

    def lose_the_database(_: date) -> None:
        raise OperationalError("gone")

    _record(monkeypatch, lose_the_database)
    with pytest.raises(OperationalError):
        compare_settled_months(_always)
    row = SettledTermsMonth.objects.get(month=DECEMBER)
    assert (row.through, row.finished_at) == (None, None)

    def fail_once(day: date) -> None:
        if day == days[1]:
            raise ValueError("unreadable")

    _record(monkeypatch, fail_once)
    compare_settled_months(_always)
    row.refresh_from_db()
    assert (row.through, row.different_days, row.energy_mwh) == (days[2], 2, 200)


def test_it_follows_a_kept_past_and_never_harms_it(
    plant: Plant, monkeypatch: pytest.MonkeyPatch
) -> None:
    days = _three_days(plant)
    _december_settled(plant, monkeypatch)
    monkeypatch.setattr(past_delivery, "prepare_plant", lambda *_, **__: True)
    row = KeptPast.objects.create(
        plant=plant, target_date=LATER.date() + DAY, members=b"members", due_at=LATER
    )
    seen = _record(monkeypatch, lambda _: None)
    past_delivery.deliver_past(row.pk)
    assert seen == days

    def fail(_: Callable[[], bool]) -> None:
        raise RuntimeError

    monkeypatch.setattr(past_delivery, "compare_settled_months", fail)
    KeptPast.objects.filter(pk=row.pk).update(due_at=LATER, dispatched_at=LATER)
    past_delivery.deliver_past(row.pk)
    row.refresh_from_db()
    assert (row.finished_at, row.lease_expires_at, row.dispatched_at) == (LATER, None, None)
