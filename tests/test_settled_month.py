from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from functools import partial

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
from pyracast.method_forecasts.background_admission import Resource, free_places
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
    make_tracker_site,
    run_morning_schedule,
)
from tests.support.plant_operations import replace_capacity_rows
from tests.support.prepared_rows import prepared
from tests.support.provisional_measurements import acquisition

pytestmark = pytest.mark.django_db(transaction=True)

RECORD_DAYS = 45
LAST_SETTLED = TODAY - 10 * DAY
LATE = 2
DECEMBER = date(2026, 12, 1)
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


def _run_morning(plant: Plant, monkeypatch: pytest.MonkeyPatch, *, settled_terms: bool) -> None:
    with monkeypatch.context() as patched:
        patched.setattr(present_version, "SETTLED_TERMS", settled_terms)
        run_morning_schedule(plant, patched)


@pytest.fixture(autouse=True)
def silent_kept_past(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(past_schedule, "_last", None)


@pytest.fixture
def plant(monkeypatch: pytest.MonkeyPatch, settings: LazySettings) -> Plant:
    """Its live meter is two hours late; its forecast of one December day learnt from that meter
    as read."""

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
        _run_morning(plant, monkeypatch, settled_terms=False)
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
    as_read = _powers(_issue(plant))
    MethodIssue.objects.filter(plant=plant).delete()
    MethodCheck.objects.filter(job__plant=plant).delete()
    MethodSlotJob.objects.filter(plant=plant).delete()
    _run_morning(plant, monkeypatch, settled_terms=True)
    in_settled_terms = _powers(_issue(plant))
    assert np.abs(in_settled_terms - as_read).max() > 1

    assert compare_day(_issue(plant), LATER, PassWork(plant.pk)) is None
    _settle(plant, TOMORROW, TOMORROW)
    truth = _energies(TOMORROW)
    added = np.abs(in_settled_terms - truth).sum() - np.abs(as_read - truth).sum()
    found = compare_day(_issue(plant), LATER, PassWork(plant.pk))
    assert found is not None
    assert found.differs
    assert found.energy_mwh == pytest.approx(truth.sum())
    assert found.added_miss_mwh == pytest.approx(added, abs=1e-3)
    assert added < 0


def test_a_day_that_learnt_from_settled_days_alone_is_no_different(plant: Plant) -> None:
    _settle(plant, LAST_SETTLED + DAY, TODAY - DAY)
    _settle(plant, TOMORROW, TOMORROW)
    found = compare_day(_issue(plant), LATER, PassWork(plant.pk))
    assert found is not None
    assert (found.differs, found.added_miss_mwh) == (False, 0)
    assert found.energy_mwh == pytest.approx(_energies(TOMORROW).sum())


def _december_settled(plant: Plant, monkeypatch: pytest.MonkeyPatch) -> None:
    _settle(plant, DECEMBER, date(2026, 12, 31))
    monkeypatch.setattr(timezone, "now", lambda: LATER)


def _compare(may_start: Callable[[], bool] = lambda: True) -> None:
    """In the place of a kept past, whose lease stands meanwhile."""
    held, _ = KeptPast.objects.update_or_create(
        plant_id=MethodIssue.objects.values_list("plant_id", flat=True)[0],
        target_date=LATER.date() + DAY,
        defaults={"members": b"members", "lease_expires_at": LATER + timedelta(minutes=5)},
    )
    assert free_places(LATER, Resource.COMPUTATION) == 0
    compare_settled_months(held.pk, may_start)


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


def test_a_month_is_added_up_once_when_its_every_hour_is_settled(
    plant: Plant, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    days = _three_days(plant)
    middle = date(2026, 12, 15)
    _settle(plant, DECEMBER, middle - DAY)
    _settle(plant, middle + DAY, date(2026, 12, 31))
    monkeypatch.setattr(timezone, "now", lambda: LATER)
    seen = _record(monkeypatch, lambda _: None)
    _compare()
    whole = _values(_energies(middle))
    settled = partial(acquisition, _source(plant), "settlement_injection", day=middle)
    settled(values=[*whole[:23], None])
    _compare()
    # November is whole and holds no forecast.
    assert [row.month.month for row in SettledTermsMonth.objects.all()] == [11]
    settled(values=whole, minute=5)
    _compare()
    _compare()
    assert seen == days
    empty, month = SettledTermsMonth.objects.order_by("month")
    assert (empty.energy_mwh, empty.finished_at) == (0, LATER)
    assert (month.month, month.through, month.finished_at) == (DECEMBER, days[-1], LATER)
    assert (month.different_days, month.energy_mwh, month.added_miss_mwh) == (3, 300, 6)
    # One month alone is no verdict; the next one that is as bad is told once.
    assert not switched_off(plant.pk, LATER)
    assert "settled_terms_switched" not in caplog.text
    SettledTermsMonth.objects.filter(month=DECEMBER).update(finished_at=None)
    SettledTermsMonth.objects.exclude(month=DECEMBER).update(energy_mwh=100, added_miss_mwh=2)
    _compare()
    assert switched_off(plant.pk, LATER)
    assert f"settled_terms_switched plant={plant.pk} month=2026-12-01 off=True" in caplog.text


def test_a_release_or_waiting_work_stops_it_before_the_next_day(
    plant: Plant, monkeypatch: pytest.MonkeyPatch
) -> None:
    days = _three_days(plant)
    _december_settled(plant, monkeypatch)
    seen = _record(monkeypatch, lambda _: DRAINING.set())
    try:
        _compare()
    finally:
        DRAINING.clear()
    assert seen == days[:1]

    other = make_tracker_site(label="other")[-1]

    def another_waits(_: date) -> None:
        KeptPast.objects.create(
            plant=other, target_date=LATER.date() + DAY, members=b"members", due_at=LATER
        )

    seen = _record(monkeypatch, another_waits)
    _compare()
    assert seen == days[1:2]
    _compare()
    assert seen == days[1:2]
    KeptPast.objects.filter(plant=other).delete()
    seen = _record(monkeypatch, lambda _: None)
    _compare(lambda: not seen)
    assert seen == days[2:]
    row = SettledTermsMonth.objects.get(month=DECEMBER)
    assert (row.different_days, row.finished_at) == (3, None)
    _compare()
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
        _compare()
    row = SettledTermsMonth.objects.get(month=DECEMBER)
    assert (row.through, row.finished_at) == (None, None)

    def fail_once(day: date) -> None:
        if day == days[1]:
            raise ValueError("unreadable")

    _record(monkeypatch, fail_once)
    _compare()
    row.refresh_from_db()
    assert (row.through, row.different_days, row.energy_mwh) == (days[2], 2, 200)


def test_it_follows_a_kept_past_and_never_harms_it(
    plant: Plant, monkeypatch: pytest.MonkeyPatch
) -> None:
    days = _three_days(plant)
    _december_settled(plant, monkeypatch)
    monkeypatch.setattr(past_delivery, "prepare_plant", lambda *_, **__: True)
    none_free: list[bool] = []
    row = KeptPast.objects.create(
        plant=plant, target_date=LATER.date() + DAY, members=b"members", due_at=LATER
    )
    seen = _record(
        monkeypatch, lambda _: none_free.append(free_places(LATER, Resource.COMPUTATION) == 0)
    )
    past_delivery.deliver_past(row.pk)
    assert seen == days
    assert none_free == [True] * 3

    def fail(*_: object) -> None:
        raise RuntimeError

    monkeypatch.setattr(past_delivery, "compare_settled_months", fail)
    KeptPast.objects.filter(pk=row.pk).update(due_at=LATER, dispatched_at=LATER)
    past_delivery.deliver_past(row.pk)
    row.refresh_from_db()
    assert (row.finished_at, row.lease_expires_at, row.dispatched_at) == (LATER, None, None)
