"""Rounds of today that learn from the readings of yesterday, on whole days of readings only."""

import json
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, date, datetime, time, timedelta
from io import StringIO
from typing import Any

import pytest
from django.conf import LazySettings
from django.contrib.auth.models import User
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import OperationalError
from django.utils import timezone
from dramatiq.brokers.stub import StubBroker

from pyracast.accounts.authorization import Member as WorkspaceMember
from pyracast.forecast_method.contract import DayForecast
from pyracast.incidents.operations import save_incident
from pyracast.local_time import local_day_bounds
from pyracast.method_forecasts import calculation, issue, kept_past, past_schedule
from pyracast.method_forecasts.forecast_update_reconcile import reconcile_forecast_updates
from pyracast.method_forecasts.forecast_update_runtime import deliver_forecast_update
from pyracast.method_forecasts.forecast_update_scope import recorded_meter_window_end
from pyracast.method_forecasts.inputs import Prepared, recorded_call, recorded_inputs_match
from pyracast.method_forecasts.issue_basis import _basis_with_rows
from pyracast.method_forecasts.models import KeptPast, MethodSlotJob
from pyracast.method_forecasts.past_preparation import prepare_plant
from pyracast.method_forecasts.replay_versions import replay_forecast
from pyracast.method_forecasts.runtime import deliver_method_issue
from pyracast.orchestration.dispatcher import phases
from pyracast.orchestration.kinds import register_actors
from pyracast.plants import present_version
from pyracast.plants.capacity import assumed_array_for_mounting, capacity_rows
from pyracast.plants.models import (
    ForecastUpdateState,
    MethodIssue,
    MethodIssueRefusal,
    Plant,
    ProductionObservation,
    wake_forecast_updates,
)
from pyracast.shared_correction.centre_light import CentreWeather
from pyracast.shared_correction.centre_version import CENTRE_VERSIONS, OPEN_BLEND_V7
from pyracast.weather_centres.models import CentreRun
from pyracast.weather_centres.runs import (
    Run,
    bid_run,
    cloud_run,
    ensemble_run,
    evening_run,
    morning_run,
    weathernext_runs,
)
from tests.support.centre_weather import keep
from tests.support.clouded_morning import (
    SITE,
    clouded_environment,
    clouded_plant,
    share_of_light,
)
from tests.support.invariants import stored_again
from tests.support.meter_periods import meter_source
from tests.support.method_issues import capacity_of
from tests.support.morning_history import (
    DAY,
    HOUR,
    REFERENCE,
    TODAY,
    TOMORROW,
    run_morning_schedule,
    seed_meter_days,
    seed_weather_history,
)
from tests.support.plant_operations import replace_capacity_rows
from tests.support.prepared_rows import prepared
from tests.support.provisional_measurements import acquisition

pytestmark = pytest.mark.django_db(transaction=True)

YESTERDAY = TODAY - DAY
MINUTE = timedelta(minutes=1)
NOON = datetime.combine(YESTERDAY, time(9), UTC)
FIRST_ROUND = REFERENCE + HOUR
type Change = Callable[[Plant, User], None]


@pytest.fixture(autouse=True)
def silent_kept_past(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(past_schedule, "_last", None)


@pytest.fixture
def plant(monkeypatch: pytest.MonkeyPatch, settings: LazySettings) -> Plant:
    """Its readings end two days before today."""

    def build() -> int:
        _, plant = clouded_plant(monkeypatch, settings, 31, last_read=YESTERDAY - DAY)
        late = morning_run(TODAY)
        CentreRun.objects.filter(source=late.source, starts_at=late.starts_at).delete()
        early = keep(
            SITE,
            evening_run(TODAY),
            weathernext_runs(TODAY)[1],
            ensemble_run(TOMORROW),
            evening_run(TOMORROW),
            cloud_run(TOMORROW),
            *weathernext_runs(TOMORROW),
        )
        _arrive(early, REFERENCE - 5 * MINUTE)
        return plant.pk

    pk = prepared("today_knows_yesterday", build)
    clouded_environment(monkeypatch, settings)
    monkeypatch.setattr(present_version, "TODAY_KNOWS_YESTERDAY", True)
    return Plant.objects.select_related("region__tenant", "current_configuration").get(pk=pk)


def _arrive(runs: list[CentreRun], at: datetime) -> None:
    CentreRun.objects.filter(pk__in=[run.pk for run in runs]).update(published_at=at, read_at=at)


def _owner(plant: Plant) -> User:
    return User.objects.get(membership__tenant=plant.region.tenant)


def _file(
    plant: Plant,
    day: date = YESTERDAY,
    *,
    share: float = 1.0,
    zero_at: datetime | None = None,
    halves: bool = False,
) -> None:
    seed_meter_days(
        plant,
        _owner(plant),
        day,
        day,
        share=lambda hour: 0 if hour == zero_at else share * share_of_light(hour),
        use_half_hour_pairs=halves,
    )


def _unfile(start: datetime, end: datetime) -> None:
    ProductionObservation.objects.filter(starts_at__gte=start, starts_at__lt=end).delete()


def _dispatch(monkeypatch: pytest.MonkeyPatch, at: datetime) -> None:
    monkeypatch.setattr(timezone, "now", lambda: at)
    assert not dict(phases(register_actors(StubBroker()), at))["method"]().error


def _due(plant: Plant, monkeypatch: pytest.MonkeyPatch, run: Run, at: datetime) -> MethodSlotJob:
    """The round that the arrival of a run brings."""
    held = CentreRun.objects.filter(source=run.source, starts_at=run.starts_at, day=run.day)
    _arrive(list(held) or keep(SITE, run, share=lambda _: 0.2), at - 10 * MINUTE)
    _dispatch(monkeypatch, at)
    return MethodSlotJob.objects.filter(plant=plant, slot_at__gt=REFERENCE).latest("slot_at")


def _round(
    plant: Plant, monkeypatch: pytest.MonkeyPatch, run: Run, at: datetime, day: date = TODAY
) -> MethodIssue:
    job = _due(plant, monkeypatch, run, at)
    assert deliver_method_issue(job.pk)
    row = MethodIssue.objects.filter(plant=plant, target_date=day).latest("slot_at")
    assert row.reference_at == job.slot_at
    assert (row.status, row.version) == ("issued", present_version.PRESENT_VERSION)
    return row


def _first_round(plant: Plant, monkeypatch: pytest.MonkeyPatch) -> MethodIssue:
    run_morning_schedule(plant, monkeypatch)
    return _round(plant, monkeypatch, morning_run(TODAY), FIRST_ROUND)


def _again(plant: Plant, monkeypatch: pytest.MonkeyPatch) -> MethodIssue:
    """The same round, after its records changed."""
    MethodIssue.objects.filter(plant=plant, slot_at__gt=REFERENCE).delete()
    MethodSlotJob.objects.filter(plant=plant, slot_at__gt=REFERENCE).delete()
    return _round(plant, monkeypatch, morning_run(TODAY), FIRST_ROUND)


def _without_the_switch(plant: Plant, monkeypatch: pytest.MonkeyPatch) -> MethodIssue:
    with monkeypatch.context() as patched:
        patched.setattr(present_version, "TODAY_KNOWS_YESTERDAY", False)
        return _again(plant, monkeypatch)


def _figures(row: MethodIssue) -> tuple[object, ...]:
    diagnostics = {
        key: value
        for key, value in row.diagnostics.items()
        if key not in ("compute_seconds", "past", "yesterday")
    }
    return row.steps, row.stages, row.payloads, row.inputs, diagnostics


def _powers(row: MethodIssue) -> list[float]:
    assert row.steps
    return [step["power_mw"] for step in row.steps]


def _judged(row: MethodIssue) -> object:
    known = row.diagnostics["yesterday"]
    assert known["day"] == YESTERDAY.isoformat()
    used = row.inputs["calculation"].get("read_through") == YESTERDAY.isoformat()
    assert known["used"] is used is (known["why"] is None)
    return known["why"]


def _nothing(plant: Plant, owner: User) -> None:
    pass


def _a_gap_at_noon(plant: Plant, owner: User) -> None:
    _file(plant)
    _unfile(NOON, NOON + HOUR)


def _half_an_hour_missing(plant: Plant, owner: User) -> None:
    _file(plant, halves=True)
    _unfile(NOON + HOUR / 2, NOON + HOUR)


def _a_zero_at_noon(plant: Plant, owner: User) -> None:
    _file(plant, zero_at=NOON)


def _two_thousandths_at_noon(plant: Plant, owner: User) -> None:
    """0.1282 / 64.1 is a little more than 0.002 in binary."""
    (row,) = capacity_rows(capacity_of(plant))
    replace_capacity_rows(plant, (replace(row, export_limit_mw=64.1),))
    _file(plant)
    noon = ProductionObservation.objects.get(plant=plant, starts_at=NOON)
    _unfile(NOON, NOON + HOUR)
    noon.pk, noon.energy_mwh = None, 0.1282
    noon.save(force_insert=True)


def _a_recorded_stop_at_noon(plant: Plant, owner: User) -> None:
    """Our own record leaves the hour out; the zero was filed all the same."""
    _a_zero_at_noon(plant, owner)
    _stop(plant, NOON, NOON + HOUR)


def _a_shifted_clock(plant: Plant, owner: User) -> None:
    (row,) = capacity_rows(capacity_of(plant))
    solar = replace(
        row,
        storage=replace(row.storage, present=False),
        other_generation=replace(row.other_generation, present=False),
    )
    replace_capacity_rows(plant, (solar,))
    source = meter_source(plant, owner)
    configuration = plant.current_configuration
    assert configuration is not None
    feed = configuration, source
    settled: list[str | None] = [*["0"] * 9, "2", "5", "8", "9", "8", "5", "2", *["0"] * 8]
    early = [*settled[1:], "0"]
    for age in range(11, 18):
        acquisition(feed, day=TODAY - age * DAY, values=early)
        acquisition(feed, "settlement_injection", day=TODAY - age * DAY, values=settled)
    acquisition(feed, day=YESTERDAY, values=early)


def _stop(plant: Plant, start: datetime, end: datetime | None) -> None:
    save_incident(
        WorkspaceMember(_owner(plant)),
        plant.region.tenant_id,
        plant.region_id,
        plant.pk,
        kind="inverter",
        title="Stopped",
        notes="",
        starts_at=start,
        ends_at=end,
        effect="plant_stopped",
        stations_out=[],
        available_dc_mw=None,
    )


@pytest.mark.parametrize(
    ("change", "why"),
    [
        (_nothing, "missing"),
        (_a_gap_at_noon, "incomplete"),
        (_half_an_hour_missing, "incomplete"),
        (_a_zero_at_noon, "zero"),
        (_two_thousandths_at_noon, "zero"),
        (_a_recorded_stop_at_noon, "zero"),
        (_a_shifted_clock, "clock"),
    ],
)
def test_a_refused_yesterday_leaves_the_forecast_as_it_was(
    plant: Plant, monkeypatch: pytest.MonkeyPatch, change: Change, why: str
) -> None:
    monkeypatch.setattr(timezone, "now", lambda: REFERENCE - HOUR)
    change(plant, _owner(plant))

    row = _first_round(plant, monkeypatch)

    assert _judged(row) == why
    ordinary = _without_the_switch(plant, monkeypatch)
    assert "yesterday" not in ordinary.diagnostics
    assert _figures(row) == _figures(ordinary)
    assert recorded_inputs_match(row, recorded_call(row).prepare())


def _unreadable_runs(patched: pytest.MonkeyPatch) -> None:
    read = Prepared.centre

    def centre(prepared: Prepared, day: date, version: str) -> CentreWeather:
        if prepared.read_through:
            raise ValueError("A run that cannot be read.")
        return read(prepared, day, version)

    patched.setattr(Prepared, "centre", centre)


def _judging_fails(patched: pytest.MonkeyPatch, error: Exception) -> None:
    def judged(prepared: Prepared, day: date) -> None:
        if prepared.read_through:
            raise error

    patched.setattr(issue, "judgement", judged)


@pytest.mark.parametrize(
    "break_it", [_unreadable_runs, lambda patched: _judging_fails(patched, RuntimeError("fault"))]
)
def test_a_fault_with_yesterday_costs_today_no_forecast(
    plant: Plant, monkeypatch: pytest.MonkeyPatch, break_it: Callable[[pytest.MonkeyPatch], None]
) -> None:
    monkeypatch.setattr(timezone, "now", lambda: REFERENCE - HOUR)
    _file(plant)
    with monkeypatch.context() as patched:
        break_it(patched)
        row = _first_round(plant, patched)

    assert _judged(row) == "failed"
    assert _figures(row) == _figures(_without_the_switch(plant, monkeypatch))


def test_a_round_that_lost_the_database_asks_yesterday_again(
    plant: Plant, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_morning_schedule(plant, monkeypatch)
    _file(plant)
    job = _due(plant, monkeypatch, morning_run(TODAY), FIRST_ROUND)
    rounds = MethodIssue.objects.filter(plant=plant, slot_at__gt=REFERENCE, target_date=TODAY)
    with monkeypatch.context() as patched:
        _judging_fails(patched, OperationalError("gone"))
        deliver_method_issue(job.pk)
    assert not rounds.exists()

    job.refresh_from_db()
    monkeypatch.setattr(timezone, "now", lambda: job.available_at)
    deliver_method_issue(job.pk)

    assert _judged(rounds.get()) is None


def test_a_plant_whose_readings_began_yesterday_has_too_few_and_no_fault(
    plant: Plant, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    run_morning_schedule(plant, monkeypatch)
    _unfile(NOON - 400 * DAY, local_day_bounds(YESTERDAY, plant.region.timezone)[0])
    _file(plant)
    job = _due(plant, monkeypatch, morning_run(TODAY), FIRST_ROUND)

    deliver_method_issue(job.pk)

    job.refresh_from_db()
    assert (job.status, job.last_error) == ("no_new_run", "short_meter_history")
    assert "method_version_failed" not in caplog.text


@pytest.mark.parametrize("halves", [False, True])
def test_a_whole_yesterday_teaches_today_and_its_record_says_so(
    plant: Plant, monkeypatch: pytest.MonkeyPatch, halves: bool
) -> None:
    monkeypatch.setattr(timezone, "now", lambda: REFERENCE - HOUR)
    _file(plant, share=0.6, halves=halves)

    row = _first_round(plant, monkeypatch)

    assert _judged(row) is None
    assert _basis_with_rows(row)[0].history_through == YESTERDAY
    ordinary = _without_the_switch(plant, monkeypatch)
    assert sum(_powers(row)) < sum(_powers(ordinary))
    for issued in (row, ordinary):
        # Whatever the switch says now, a stored issue keeps to its record.
        replay = recorded_call(issued).prepare()
        day = replay_forecast(issued.version, replay, TODAY)
        assert isinstance(day, DayForecast)
        assert recorded_inputs_match(issued, replay)
        assert [hour.power_mw for hour in day.hours] == _powers(issued)


def test_the_day_refuses_yesterday_until_its_readings_are_whole(
    plant: Plant, monkeypatch: pytest.MonkeyPatch
) -> None:
    first = _first_round(plant, monkeypatch)
    _a_gap_at_noon(plant, _owner(plant))
    second = _round(plant, monkeypatch, weathernext_runs(TODAY)[0], FIRST_ROUND + HOUR)
    _unfile(*local_day_bounds(YESTERDAY, plant.region.timezone))
    _file(plant)
    third = _round(plant, monkeypatch, bid_run(TODAY), FIRST_ROUND + 2 * HOUR)

    assert [_judged(row) for row in (first, second, third)] == ["missing", "incomplete", None]


def test_only_a_yesterday_that_teaches_moves_today(
    plant: Plant, monkeypatch: pytest.MonkeyPatch
) -> None:
    whole = local_day_bounds(YESTERDAY, plant.region.timezone)
    monkeypatch.setattr(timezone, "now", lambda: REFERENCE - HOUR)
    _file(plant)
    before = _first_round(plant, monkeypatch)

    _file(plant, TODAY)
    assert _figures(_again(plant, monkeypatch)) == _figures(before)
    _unfile(*whole)
    _file(plant, share=0.8)
    assert _powers(_again(plant, monkeypatch)) != _powers(before)

    _unfile(NOON, NOON + HOUR)
    refused = _again(plant, monkeypatch)
    assert _judged(refused) == "incomplete"
    _unfile(*whole)
    unread = _again(plant, monkeypatch)
    assert _judged(unread) == "missing"
    assert _powers(unread) == _powers(refused)


def test_the_morning_round_and_the_days_ahead_ask_for_no_yesterday(
    plant: Plant, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(timezone, "now", lambda: REFERENCE - HOUR)
    _file(plant)
    run_morning_schedule(plant, monkeypatch)
    tomorrow = _round(plant, monkeypatch, morning_run(TOMORROW), FIRST_ROUND, TOMORROW)

    rows = MethodIssue.objects.filter(plant=plant)
    assert rows.count() == 4
    assert tomorrow in rows
    for row in rows:
        assert "yesterday" not in row.diagnostics
        assert "read_through" not in row.inputs["calculation"]


@pytest.mark.parametrize("has_weather", [True, False])
def test_a_night_round_reads_until_the_midnight_before_it(
    plant: Plant, monkeypatch: pytest.MonkeyPatch, has_weather: bool
) -> None:
    """Before the morning a round reads no day after the one before yesterday by itself."""
    run_morning_schedule(plant, monkeypatch)
    midnight, _ = local_day_bounds(TOMORROW, plant.region.timezone)
    monkeypatch.setattr(timezone, "now", lambda: midnight + 2 * HOUR)
    _file(plant, YESTERDAY)
    _file(plant, TODAY)
    if has_weather:
        seed_weather_history(SITE.latitude, SITE.longitude, TODAY, TODAY)

    row = _round(plant, monkeypatch, morning_run(TOMORROW), midnight + 3 * HOUR, TOMORROW)

    why = None if has_weather else "no_forecast"
    assert row.diagnostics["yesterday"] == {
        "day": TODAY.isoformat(),
        "used": has_weather,
        "why": why,
    }
    call = recorded_call(row)
    assert call.window.end == (midnight if has_weather else midnight - DAY)
    assert call.window.end == recorded_meter_window_end(
        row.reference_at, row.inputs, (TOMORROW,), plant.region.timezone
    )
    assert recorded_inputs_match(row, call.prepare())


def _updated(plant: Plant, monkeypatch: pytest.MonkeyPatch, at: datetime) -> None:
    monkeypatch.setattr(timezone, "now", lambda: at)
    reconcile_forecast_updates(at)
    for state in ForecastUpdateState.objects.filter(plant=plant).order_by("pk"):
        deliver_forecast_update(state.pk, bypass_admission=True)
    assert not ForecastUpdateState.objects.filter(plant=plant).exists()


@pytest.mark.parametrize("whole", [True, False])
def test_an_outage_of_yesterday_entered_at_noon_keeps_what_the_round_knew(
    plant: Plant, monkeypatch: pytest.MonkeyPatch, whole: bool
) -> None:
    monkeypatch.setattr(timezone, "now", lambda: REFERENCE - HOUR)
    if whole:
        _file(plant, share=0.6)
    row = _first_round(plant, monkeypatch)
    assert (_judged(row) is None) is whole

    noon = REFERENCE + 3 * HOUR
    monkeypatch.setattr(timezone, "now", lambda: noon)
    _stop(plant, NOON - 2 * HOUR, NOON + 2 * HOUR)
    monkeypatch.setattr(present_version, "TODAY_KNOWS_YESTERDAY", False)
    _updated(plant, monkeypatch, noon + MINUTE)

    version = row.versions.first()
    assert (version is not None) is whole
    if version is not None:
        assert version.inputs["calculation"] == row.inputs["calculation"]
        assert [step["power_mw"] for step in version.steps] != _powers(row)


@pytest.mark.parametrize("recorded", ["soon", (TODAY - 5 * DAY).isoformat()])
def test_an_outage_cannot_update_a_round_whose_newest_day_is_damaged(
    plant: Plant, monkeypatch: pytest.MonkeyPatch, recorded: str
) -> None:
    monkeypatch.setattr(timezone, "now", lambda: REFERENCE - HOUR)
    _file(plant)
    row = _first_round(plant, monkeypatch)
    calculation = row.inputs["calculation"] | {"read_through": recorded}
    stored_again(row, inputs=row.inputs | {"calculation": calculation})
    noon = REFERENCE + 3 * HOUR
    monkeypatch.setattr(timezone, "now", lambda: noon)
    _stop(plant, NOON - 20 * DAY, NOON - 20 * DAY + 4 * HOUR)
    reconcile_forecast_updates(noon)
    for state in ForecastUpdateState.objects.filter(plant=plant).order_by("pk"):
        deliver_forecast_update(state.pk, bypass_admission=True)

    assert MethodIssueRefusal.objects.get().issue == row
    assert MethodIssueRefusal.objects.get().reason == "inputs_mismatched"
    assert not row.versions.exists()


def _on_two_axes(plant: Plant) -> None:
    (row,) = capacity_rows(capacity_of(plant))
    replace_capacity_rows(plant, (replace(row, arrays=(assumed_array_for_mounting("dual_axis"),)),))


def test_the_shown_history_ends_where_that_of_the_shown_version_does(
    plant: Plant, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(timezone, "now", lambda: REFERENCE - HOUR)
    _file(plant, share=0.6)
    row = _first_round(plant, monkeypatch)
    assert _judged(row) is None

    _on_two_axes(plant)
    wake_forecast_updates(plant.region_id, REFERENCE + 3 * HOUR)
    _updated(plant, monkeypatch, REFERENCE + 3 * HOUR)

    version = row.versions.get()
    assert version.inputs["calculation"] == {"corrected": False}
    through = [_basis_with_rows(row, version=shown)[0].history_through for shown in (None, version)]
    assert through == [YESTERDAY, YESTERDAY - DAY]


def _kept(plant: Plant, at: datetime, monkeypatch: pytest.MonkeyPatch) -> set[bytes]:
    monkeypatch.setattr(timezone, "now", lambda: at)
    assert prepare_plant(plant.pk, at)
    rows = KeptPast.objects.filter(plant=plant, target_date=TODAY, prepared_at__isnull=False)
    return {bytes(key) for key in rows.values_list("members", flat=True)}


def test_the_kept_past_that_knows_yesterday_gives_the_full_calculation(
    plant: Plant, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(timezone, "now", lambda: REFERENCE - HOUR)
    _file(plant, share=0.6)
    full = _first_round(plant, monkeypatch)
    assert _judged(full) is None
    KeptPast.objects.all().delete()

    with monkeypatch.context() as patched:
        patched.setattr(present_version, "TODAY_KNOWS_YESTERDAY", False)
        ordinary = _kept(plant, FIRST_ROUND - MINUTE, patched)
    assert ordinary < _kept(plant, FIRST_ROUND - MINUTE, monkeypatch)
    kept_past.approve(kept_past.begin_judge(plant.pk))

    from_kept = _again(plant, monkeypatch)

    assert from_kept.diagnostics["past"] == "kept"
    assert _judged(from_kept) is None
    assert _figures(from_kept) == _figures(full)


def test_a_refused_yesterday_is_not_kept_and_stops_no_other_past(
    plant: Plant, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(timezone, "now", lambda: REFERENCE - HOUR)
    _a_gap_at_noon(plant, _owner(plant))
    run_morning_schedule(plant, monkeypatch)

    with monkeypatch.context() as patched:
        patched.setattr(present_version, "TODAY_KNOWS_YESTERDAY", False)
        ordinary = _kept(plant, FIRST_ROUND - MINUTE, patched)
    days = KeptPast.objects.filter(prepared_at__isnull=False).values_list("target_date", flat=True)
    assert set(days) == {TODAY, TOMORROW, TOMORROW + DAY}
    assert _kept(plant, FIRST_ROUND - MINUTE, monkeypatch) == ordinary


def _compared(*options: str) -> tuple[list[dict[str, Any]], str, bool]:
    """Its lines, its summary and whether it ended well."""
    operator = User.objects.get(is_superuser=True)
    out, summary, well = StringIO(), StringIO(), True
    try:
        call_command(
            "compare_yesterday",
            f"--username={operator.username}",
            f"--from={TODAY}",
            f"--to={TODAY}",
            *options,
            stdout=out,
            stderr=summary,
        )
    except CommandError:
        well = False
    return [json.loads(line) for line in out.getvalue().splitlines()], summary.getvalue(), well


@pytest.fixture
def knowing_round(plant: Plant, monkeypatch: pytest.MonkeyPatch) -> MethodIssue:
    """Looked at a day later, when today's readings are filed too."""
    monkeypatch.setattr(timezone, "now", lambda: REFERENCE - HOUR)
    _file(plant, share=0.6)
    row = _first_round(plant, monkeypatch)
    _file(plant, TODAY)
    monkeypatch.setattr(timezone, "now", lambda: FIRST_ROUND + DAY)
    return row


def test_the_comparison_gives_stored_rounds_again_beside_the_other_forecast(
    plant: Plant, monkeypatch: pytest.MonkeyPatch
) -> None:
    first = _first_round(plant, monkeypatch)
    monkeypatch.setattr(timezone, "now", lambda: FIRST_ROUND + MINUTE)
    _file(plant, share=0.6)
    second = _round(plant, monkeypatch, bid_run(TODAY), FIRST_ROUND + HOUR)
    monkeypatch.setattr(timezone, "now", lambda: FIRST_ROUND + DAY)
    monkeypatch.setattr(present_version, "TODAY_KNOWS_YESTERDAY", False)

    (refused, knowing), summary, well = _compared()

    assert well
    assert [line["issue_id"] for line in (refused, knowing)] == [first.pk, second.pk]
    assert refused["why_refused"] == "missing"
    assert {hour["knowing_mw"] for hour in refused["hours"]} == {None}
    assert knowing["knew_yesterday"] is True
    assert [hour["knowing_mw"] for hour in knowing["hours"]] == _powers(second)
    assert sum(hour["ordinary_mw"] for hour in knowing["hours"]) > sum(_powers(second))
    assert all(line["reproduced"] and line["inputs_match"] for line in (refused, knowing))
    assert "yesterday: {'missing': 1, 'used': 1}" in summary
    assert _compared("--plant-id=0")[0] == []

    assert second.steps
    steps = [step | {"power_mw": step["power_mw"] / 2} for step in second.steps]
    stored_again(second, steps=steps)
    assert not _compared()[2]


def test_the_comparison_says_what_an_ordinary_round_would_have_said_with_yesterday(
    plant: Plant, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(timezone, "now", lambda: REFERENCE - HOUR)
    _file(plant, share=0.6)
    knowing = _first_round(plant, monkeypatch)
    ordinary = _without_the_switch(plant, monkeypatch)
    monkeypatch.setattr(timezone, "now", lambda: FIRST_ROUND + DAY)
    source = meter_source(plant, _owner(plant))
    configuration = plant.current_configuration
    assert configuration is not None
    half: list[str | None] = [*["1"] * 12, *[None] * 12]
    files = [
        acquisition((configuration, source), day=YESTERDAY, minute=minute, values=values)
        for minute, values in enumerate((half, half, None))
    ]

    (line,), _, well = _compared()

    assert (line["knew_yesterday"], line["why_refused"], well) == (False, None, True)
    assert [hour["ordinary_mw"] for hour in line["hours"]] == _powers(ordinary)
    assert [hour["knowing_mw"] for hour in line["hours"]] == _powers(knowing)
    assert [(datetime.fromisoformat(at), hours) for at, hours in line["files_of_yesterday"]] == [
        (files[0].available_at, 12),
        (files[2].available_at, 24),
    ]


@pytest.mark.parametrize("knew", [False, True])
def test_the_comparison_keeps_to_the_fit_of_the_round(
    plant: Plant, monkeypatch: pytest.MonkeyPatch, *, knew: bool
) -> None:
    """Else what a later fit changes would count as learnt from yesterday."""
    monkeypatch.setattr(timezone, "now", lambda: REFERENCE - HOUR)
    _file(plant, share=0.6)
    version = CENTRE_VERSIONS[OPEN_BLEND_V7]
    earlier = tuple(fit for fit in version.fits if fit.second is None)
    with monkeypatch.context() as before:
        held = {**CENTRE_VERSIONS, OPEN_BLEND_V7: replace(version, fits=earlier)}
        before.setattr(calculation, "CENTRE_VERSIONS", held)
        knowing = _first_round(plant, monkeypatch)
        ordinary = _without_the_switch(plant, monkeypatch)
        if knew:
            _again(plant, monkeypatch)
    assert ordinary.inputs["calculation"]["fit"] != version.fit_on(TODAY).digests
    monkeypatch.setattr(timezone, "now", lambda: FIRST_ROUND + DAY)

    (line,), _, well = _compared()

    assert (line["knew_yesterday"], well) == (knew, True)
    assert [hour["ordinary_mw"] for hour in line["hours"]] == _powers(ordinary)
    assert [hour["knowing_mw"] for hour in line["hours"]] == _powers(knowing)


def test_the_comparison_fails_without_the_ordinary_forecast(
    knowing_round: MethodIssue, monkeypatch: pytest.MonkeyPatch
) -> None:
    failed = MethodIssue(status="method_error")
    monkeypatch.setattr(issue, "compute_rows", lambda *_, **__: [failed])

    lines, summary, well = _compared()

    assert (lines, well) == ([], False)
    assert f"not calculated: [{knowing_round.pk}]" in summary
    assert "all hours ahead: no readings yet" in summary


def test_the_comparison_does_not_ask_what_a_round_would_not(
    plant: Plant, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(timezone, "now", lambda: REFERENCE - HOUR)
    _file(plant)
    monkeypatch.setattr(present_version, "TODAY_KNOWS_YESTERDAY", False)
    row = _first_round(plant, monkeypatch)
    _on_two_axes(plant)
    stored_again(row, capacity=capacity_of(plant))

    (line,), summary, _ = _compared()

    assert "yesterday: {'not_asked': 1}" in summary
    assert {hour["knowing_mw"] for hour in line["hours"]} == {None}


def test_the_comparison_counts_the_hours_ahead_when_the_round_was_published(
    knowing_round: MethodIssue,
) -> None:
    published = datetime.combine(TODAY, time(8, 0, 25), UTC)
    stored_again(knowing_round, issued_at=published)

    (line,), summary, _ = _compared()

    assert datetime.fromisoformat(line["issued_at"]) == published
    assert "(12 hours of 1 rounds)" in summary  # from 12:00 to midnight
    assert "(6 hours of 1 rounds)" in summary  # the last is delivered from 17:00 to 18:00
