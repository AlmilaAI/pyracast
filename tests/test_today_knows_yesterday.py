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
from django.utils import timezone
from dramatiq.brokers.stub import StubBroker

from pyracast.accounts.authorization import Member as WorkspaceMember
from pyracast.forecast_method.contract import DayForecast
from pyracast.incidents.operations import save_incident
from pyracast.local_time import local_day_bounds
from pyracast.method_forecasts import kept_past, past_schedule
from pyracast.method_forecasts.forecast_update_reconcile import reconcile_forecast_updates
from pyracast.method_forecasts.forecast_update_runtime import deliver_forecast_update
from pyracast.method_forecasts.forecast_update_scope import recorded_meter_window_end
from pyracast.method_forecasts.inputs import recorded_call, recorded_inputs_match
from pyracast.method_forecasts.issue_basis import _basis_with_rows
from pyracast.method_forecasts.models import KeptPast, MethodSlotJob
from pyracast.method_forecasts.past_preparation import prepare_plant
from pyracast.method_forecasts.replay_versions import replay_forecast
from pyracast.method_forecasts.runtime import deliver_method_issue
from pyracast.orchestration.dispatcher import phases
from pyracast.orchestration.kinds import register_actors
from pyracast.plants import present_version
from pyracast.plants.capacity import capacity_rows
from pyracast.plants.models import (
    ForecastUpdateState,
    MethodIssue,
    Plant,
    ProductionObservation,
)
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


def _round(
    plant: Plant, monkeypatch: pytest.MonkeyPatch, run: Run, at: datetime, day: date = TODAY
) -> MethodIssue:
    """The forecast of the day that the arrival of a run brings."""
    held = CentreRun.objects.filter(source=run.source, starts_at=run.starts_at, day=run.day)
    _arrive(list(held) or keep(SITE, run, share=lambda _: 0.2), at - 10 * MINUTE)
    _dispatch(monkeypatch, at)
    job = MethodSlotJob.objects.filter(plant=plant, slot_at__gt=REFERENCE).latest("slot_at")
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


def test_the_comparison_gives_stored_rounds_again_beside_the_other_forecast(
    plant: Plant, monkeypatch: pytest.MonkeyPatch
) -> None:
    operator = User.objects.get(is_superuser=True)
    first = _first_round(plant, monkeypatch)
    monkeypatch.setattr(timezone, "now", lambda: FIRST_ROUND + MINUTE)
    _file(plant, share=0.6)
    second = _round(plant, monkeypatch, bid_run(TODAY), FIRST_ROUND + HOUR)
    _file(plant, TODAY)
    monkeypatch.setattr(timezone, "now", lambda: FIRST_ROUND + DAY)
    monkeypatch.setattr(present_version, "TODAY_KNOWS_YESTERDAY", False)

    def compared() -> tuple[list[dict[str, Any]], str]:
        out, summary = StringIO(), StringIO()
        call_command(
            "compare_yesterday",
            f"--username={operator.username}",
            f"--from={TODAY}",
            f"--to={TODAY}",
            stdout=out,
            stderr=summary,
        )
        return [json.loads(line) for line in out.getvalue().splitlines()], summary.getvalue()

    (refused, knowing), summary = compared()

    assert [line["issue_id"] for line in (refused, knowing)] == [first.pk, second.pk]
    assert refused["why_refused"] == "missing"
    assert {hour["knowing_mw"] for hour in refused["hours"]} == {None}
    assert knowing["knew_yesterday"] is True
    assert [hour["knowing_mw"] for hour in knowing["hours"]] == _powers(second)
    assert sum(hour["ordinary_mw"] for hour in knowing["hours"]) > sum(_powers(second))
    assert all(line["reproduced"] and line["inputs_match"] for line in (refused, knowing))
    assert "yesterday: {'missing': 1, 'used': 1}" in summary

    assert second.steps
    steps = [step | {"power_mw": step["power_mw"] / 2} for step in second.steps]
    stored_again(second, steps=steps)
    with pytest.raises(CommandError, match="Not every stored round"):
        compared()
