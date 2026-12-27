from collections.abc import Iterator
from datetime import date, timedelta

import pytest
from django.apps import apps
from django.conf import LazySettings
from django.test import Client
from dramatiq import Message
from dramatiq.brokers.stub import StubBroker

from pyracast.hosted_weather.models import (
    HostedRun,
    HostedRunWithdrawal,
    WeatherFeed,
    WeatherPointSpend,
)
from pyracast.local_time import local_day_bounds
from pyracast.method_forecasts.calculation import Calculation
from pyracast.method_forecasts.inputs import Prepared
from pyracast.orchestration.dispatcher import dispatch_cycle
from pyracast.orchestration.kinds import register_actors
from tests.support.forecast_replay import FIRST, replay_plant, without_reconcile_time_budget
from tests.support.method_issues import LIVE_SLOT

HISTORY_DAYS = (date(2026, 11, 25), date(2026, 11, 26), date(2026, 11, 27))

pytestmark = pytest.mark.django_db(transaction=True)


@pytest.fixture(autouse=True)
def _hold_reconcile_time_budget() -> Iterator[None]:
    with without_reconcile_time_budget():
        yield


def test_weather_withdrawal_records_refusal_keeps_previous_figure_and_shows_failed_on_ahead_only(
    monkeypatch: pytest.MonkeyPatch,
    settings: LazySettings,
) -> None:
    try:
        refusal_model = apps.get_model("plants", "MethodIssueRefusal")
        state_model = apps.get_model("plants", "ForecastUpdateState")
    except LookupError as error:
        raise AssertionError("Refusal/state models do not exist yet") from error

    rp = replay_plant(monkeypatch, settings)
    rp.register()
    for day in HISTORY_DAYS:
        rp.meters(day, kind="realtime_generation", value="20")
    rp.morning(LIVE_SLOT)
    issue = rp.issue_on(FIRST)
    assert issue.payloads is not None
    orig_energy = issue.payloads["60"]["energy_mwh"]

    # Withdraw one of the issue's recorded weather runs.
    withdraw_at = LIVE_SLOT + timedelta(minutes=30)
    run = HostedRun.objects.get(pk=issue.inputs["weather_ids"][0])
    HostedRunWithdrawal.objects.create(
        run=run,
        withdrawn_at=withdraw_at,
        reason="Corrupted run",
        actor=rp.system.admin,
        replacement_state="repair_queued",
    )

    # Trigger an outage edit covering FIRST so the call is swept and attempted.
    rp.plant.region.refresh_from_db()
    save_at = LIVE_SLOT + timedelta(hours=1)
    today_start, _ = local_day_bounds(LIVE_SLOT.date(), rp.system.region.timezone)
    rp.outage(today_start, None, recorded_at=save_at, effect="reduced_capacity", panels_mw=60.0)
    WeatherFeed.objects.update(
        recent_entry_complete_at=LIVE_SLOT,
        entry_complete_at=LIVE_SLOT,
        entry_remaining_items=0,
        forward_cursor=save_at + timedelta(days=5),
        next_work_at=save_at + timedelta(days=5),
        next_work_tier=1,
    )
    WeatherPointSpend.objects.update(
        extension_revision=1, extension_complete_at=LIVE_SLOT, extension_next_work_at=None
    )

    run_at = save_at + timedelta(minutes=1)
    rp.at(run_at)
    broker = StubBroker()
    actors = register_actors(broker)
    for _ in range(5):
        dispatch_cycle(actors, run_at)
        for queue in broker.queues.values():
            while True:
                try:
                    raw = queue.get_nowait()
                except Exception:
                    break
                msg = Message.decode(raw)
                assert msg.actor_name not in {"collect_morning_weather", "deliver_weather_feed"}
                actors[msg.actor_name].fn(*msg.args, **msg.kwargs)

    refusal = refusal_model.objects.get(issue=issue)
    assert refusal.reason == "weather_withdrawn"
    state = state_model.objects.get(
        plant=rp.plant,
        reference_at=issue.reference_at,
        slot_at=issue.slot_at,
        call_scope="ahead",
    )
    assert state.status == "refused"
    assert state.last_error == "weather_withdrawn"

    # On ahead horizon (FIRST >= today), Forecast reports failed and keeps previous figure.
    client = Client()
    client.force_login(rp.system.member)
    url = (
        f"/api/tenants/{rp.system.tenant.pk}/regions/{rp.system.region.pk}"
        f"/plants/{rp.plant.pk}/forecast/"
    )
    ahead = client.get(url, {"date": FIRST.isoformat()}).json()
    assert ahead["forecast_update"]["state"] == "failed"
    assert ahead["result"]["energy_mwh"] == pytest.approx(orig_energy)

    # On past horizon (two days later), failure is silent (state == "none").
    rp.at(save_at + timedelta(days=2))
    past = client.get(url, {"date": FIRST.isoformat()}).json()
    assert past["forecast_update"]["state"] == "none"


def test_transient_failure_retries_with_backoff_then_settles_failed(
    monkeypatch: pytest.MonkeyPatch,
    settings: LazySettings,
) -> None:
    from pyracast.method_forecasts import issue as issue_mod
    from pyracast.method_forecasts.forecast_update_reconcile import reconcile_forecast_updates
    from pyracast.method_forecasts.forecast_update_runtime import (
        MAX_ATTEMPTS,
        deliver_forecast_update,
    )
    from pyracast.plants.models import ForecastUpdateState, ForecastUpdateStatus

    rp = replay_plant(monkeypatch, settings)
    rp.register()
    for day in HISTORY_DAYS:
        rp.meters(day, kind="realtime_generation", value="20")
    rp.morning(LIVE_SLOT)

    save_at = LIVE_SLOT + timedelta(hours=1)
    today_start, _ = local_day_bounds(LIVE_SLOT.date(), rp.system.region.timezone)
    rp.outage(today_start, None, recorded_at=save_at, effect="reduced_capacity", panels_mw=60.0)
    rp.at(save_at + timedelta(minutes=1))
    reconcile_forecast_updates(save_at + timedelta(minutes=1))
    state = ForecastUpdateState.objects.get(plant=rp.plant, call_scope="ahead")

    def boom(*_args: object, **_kwargs: object) -> object:
        raise RuntimeError("transient compute crash")

    monkeypatch.setattr(issue_mod, "forecast", boom)
    attempt_at = save_at + timedelta(minutes=1)
    for attempt in range(1, MAX_ATTEMPTS + 1):
        rp.at(attempt_at)
        deliver_forecast_update(state.pk, bypass_admission=True)
        state.refresh_from_db()
        assert state.attempts == attempt
        assert state.last_error == "RuntimeError"
        if attempt < MAX_ATTEMPTS:
            assert state.status == ForecastUpdateStatus.RETRY
            assert state.available_at > attempt_at
            attempt_at = state.available_at + timedelta(seconds=1)
        else:
            assert state.status == ForecastUpdateStatus.FAILED
            assert state.settled_at is not None


def test_concurrent_outage_edit_during_replay_discards_stale_and_requeues(
    monkeypatch: pytest.MonkeyPatch,
    settings: LazySettings,
) -> None:
    from pyracast.forecast_method.contract import MethodOutput
    from pyracast.method_forecasts import issue as issue_mod
    from pyracast.method_forecasts.forecast_update_reconcile import reconcile_forecast_updates
    from pyracast.method_forecasts.forecast_update_runtime import deliver_forecast_update
    from pyracast.plants.models import (
        ForecastUpdateState,
        ForecastUpdateStatus,
        MethodIssueVersion,
    )

    rp = replay_plant(monkeypatch, settings)
    rp.register()
    for day in HISTORY_DAYS:
        rp.meters(day, kind="realtime_generation", value="20")
    rp.morning(LIVE_SLOT)

    save_at = LIVE_SLOT + timedelta(hours=1)
    today_start, _ = local_day_bounds(LIVE_SLOT.date(), rp.system.region.timezone)
    rp.outage(today_start, None, recorded_at=save_at, effect="reduced_capacity", panels_mw=60.0)
    run_at = save_at + timedelta(minutes=1)
    rp.at(run_at)
    reconcile_forecast_updates(run_at)
    state = ForecastUpdateState.objects.get(plant=rp.plant, call_scope="ahead")
    first_fp = state.target_call_fingerprint

    real_forecast = issue_mod.forecast
    mutated = False

    def racing_forecast(
        calculation: Calculation, prepared: Prepared, asked: tuple[date, ...]
    ) -> MethodOutput:
        nonlocal mutated
        result = real_forecast(calculation, prepared, asked)
        if not mutated:
            mutated = True
            # Concurrent edit arrives before conditional publish locks the plant.
            rp.outage(
                today_start,
                None,
                recorded_at=run_at + timedelta(seconds=5),
                effect="reduced_capacity",
                panels_mw=40.0,
            )
            rp.at(run_at + timedelta(seconds=10))
        return result

    monkeypatch.setattr(issue_mod, "forecast", racing_forecast)
    deliver_forecast_update(state.pk, bypass_admission=True)

    assert MethodIssueVersion.objects.filter(plant=rp.plant).count() == 0
    state.refresh_from_db()
    assert state.status == ForecastUpdateStatus.PENDING
    assert state.target_call_fingerprint != first_fp
    assert state.attempts == 0


def test_refusal_insufficient_history_and_edit_resets_state(
    monkeypatch: pytest.MonkeyPatch,
    settings: LazySettings,
) -> None:
    from pyracast.method_forecasts.forecast_update_reconcile import reconcile_forecast_updates
    from pyracast.method_forecasts.forecast_update_runtime import deliver_forecast_update
    from pyracast.plants.models import (
        ForecastUpdateRefusalReason,
        ForecastUpdateState,
        ForecastUpdateStatus,
        MethodIssueRefusal,
    )
    from tests.support.forecast_replay import hourly_method
    from tests.support.method_issues import VERSION

    rp = replay_plant(monkeypatch, settings)
    rp.register()
    for day in HISTORY_DAYS:
        rp.meters(day, kind="realtime_generation", value="20")
    rp.morning(LIVE_SLOT)
    issue = rp.issue_on(FIRST)

    save_at = LIVE_SLOT + timedelta(hours=1)
    today_start, _ = local_day_bounds(LIVE_SLOT.date(), rp.system.region.timezone)
    rp.outage(today_start, None, recorded_at=save_at, effect="reduced_capacity", panels_mw=60.0)
    run_at = save_at + timedelta(minutes=1)
    rp.at(run_at)
    reconcile_forecast_updates(run_at)
    state = ForecastUpdateState.objects.get(plant=rp.plant, call_scope="ahead")
    rp.issue_with(hourly_method(VERSION, None, status_on={FIRST: "short_meter_history"}))
    deliver_forecast_update(state.pk, bypass_admission=True)
    state.refresh_from_db()
    assert state.status == ForecastUpdateStatus.REFUSED
    assert state.last_error == ForecastUpdateRefusalReason.INSUFFICIENT_HISTORY
    assert MethodIssueRefusal.objects.filter(
        issue=issue, reason=ForecastUpdateRefusalReason.INSUFFICIENT_HISTORY
    ).exists()

    # A subsequent outage edit resets the REFUSED state back to PENDING.
    rp.register()
    second_at = run_at + timedelta(minutes=2)
    rp.outage(today_start, None, recorded_at=second_at, effect="reduced_capacity", panels_mw=50.0)
    rp.at(second_at + timedelta(seconds=10))
    reconcile_forecast_updates(second_at + timedelta(seconds=10))
    state.refresh_from_db()
    assert state.status == ForecastUpdateStatus.PENDING


def test_refusal_weather_missing(
    monkeypatch: pytest.MonkeyPatch,
    settings: LazySettings,
) -> None:
    from pyracast.method_forecasts.forecast_update_reconcile import reconcile_forecast_updates
    from pyracast.method_forecasts.forecast_update_runtime import deliver_forecast_update
    from pyracast.plants.models import (
        ForecastUpdateRefusalReason,
        ForecastUpdateState,
        ForecastUpdateStatus,
    )
    from tests.support.forecast_replay import rewrite

    rp = replay_plant(monkeypatch, settings)
    rp.register()
    for day in HISTORY_DAYS:
        rp.meters(day, kind="realtime_generation", value="20")
    rp.morning(LIVE_SLOT)
    missing_issue = rp.issue_on(FIRST)
    rewrite(missing_issue, inputs={**missing_issue.inputs, "weather_ids": [999_999_999]})
    save_at = LIVE_SLOT + timedelta(hours=1)
    run_at = save_at + timedelta(minutes=1)
    today_start, _ = local_day_bounds(LIVE_SLOT.date(), rp.system.region.timezone)
    rp.outage(today_start, None, recorded_at=save_at, effect="reduced_capacity", panels_mw=60.0)
    rp.at(run_at)
    reconcile_forecast_updates(run_at)
    state = ForecastUpdateState.objects.get(plant=rp.plant, call_scope="ahead")
    deliver_forecast_update(state.pk, bypass_admission=True)
    state.refresh_from_db()
    assert state.status == ForecastUpdateStatus.REFUSED
    assert state.last_error == ForecastUpdateRefusalReason.WEATHER_MISSING


def test_refusal_history_start_changed(
    monkeypatch: pytest.MonkeyPatch,
    settings: LazySettings,
) -> None:
    from dataclasses import replace

    from pyracast.method_forecasts.forecast_update_reconcile import reconcile_forecast_updates
    from pyracast.method_forecasts.forecast_update_runtime import deliver_forecast_update
    from pyracast.plants.capacity import capacity_rows, latest_capacity
    from pyracast.plants.models import (
        ForecastUpdateRefusalReason,
        ForecastUpdateState,
        ForecastUpdateStatus,
        Plant,
    )

    rp = replay_plant(monkeypatch, settings)
    rp.register()
    for day in HISTORY_DAYS:
        rp.meters(day, kind="realtime_generation", value="20")
    rp.morning(LIVE_SLOT)
    cap_at = LIVE_SLOT + timedelta(hours=1)
    cap = latest_capacity(rp.plant.pk, as_of=LIVE_SLOT)
    assert cap is not None
    rows = capacity_rows(cap)
    shifted = (replace(rows[-1], entry=1, first_day=date(2026, 11, 20)),)
    rp.capacity(shifted, cap_at)
    Plant.objects.filter(pk=rp.plant.pk).update(forecast_updates_dirty_since=cap_at)
    rp.at(cap_at + timedelta(minutes=1))
    reconcile_forecast_updates(cap_at + timedelta(minutes=1))
    state = ForecastUpdateState.objects.get(plant=rp.plant, call_scope="ahead")
    deliver_forecast_update(state.pk, bypass_admission=True)
    state.refresh_from_db()
    assert state.status == ForecastUpdateStatus.REFUSED
    assert state.last_error == ForecastUpdateRefusalReason.HISTORY_START_CHANGED


def test_incomplete_meter_pin_falls_back_to_exclusion_union_and_applies_partial_correction(
    monkeypatch: pytest.MonkeyPatch,
    settings: LazySettings,
) -> None:
    from pyracast.method_forecasts.forecast_update_reconcile import reconcile_forecast_updates
    from pyracast.method_forecasts.forecast_update_runtime import deliver_forecast_update
    from pyracast.plants.models import (
        ForecastUpdateState,
        MethodIssue,
        MethodIssueRefusal,
        MethodIssueVersion,
    )
    from tests.support.forecast_replay import history_hours, rewrite

    rp = replay_plant(monkeypatch, settings)
    rp.register()
    snaps = {day: rp.meters(day, kind="realtime_generation", value="20") for day in HISTORY_DAYS}
    stop_day = HISTORY_DAYS[0]
    stop_start, stop_end = local_day_bounds(stop_day, rp.system.region.timezone)
    stop_inc = rp.outage(stop_start, stop_end, recorded_at=LIVE_SLOT - timedelta(days=2))
    rp.morning(LIVE_SLOT)
    stopped_snap_id = snaps[stop_day].pk
    for row in list(MethodIssue.objects.filter(plant=rp.plant)):
        updated = dict(row.inputs)
        updated.pop("pre_exclusion_snapshot_ids", None)
        updated["meter_snapshot_ids"] = [
            sid for sid in updated["meter_snapshot_ids"] if sid != stopped_snap_id
        ]
        rewrite(row, inputs=updated)

    cancel_at = LIVE_SLOT + timedelta(hours=1)
    rp.cancel(stop_inc, cancel_at)
    today_start, _ = local_day_bounds(LIVE_SLOT.date(), rp.system.region.timezone)
    rp.outage(
        today_start,
        None,
        recorded_at=cancel_at + timedelta(seconds=30),
        effect="reduced_capacity",
        panels_mw=60.0,
    )
    rp.at(cancel_at + timedelta(minutes=1))
    reconcile_forecast_updates(cancel_at + timedelta(minutes=1))
    state = ForecastUpdateState.objects.get(plant=rp.plant, call_scope="ahead")
    calls_before = len(rp.issued_calls)
    deliver_forecast_update(state.pk, bypass_admission=True)

    assert not ForecastUpdateState.objects.filter(pk=state.pk).exists()
    assert not MethodIssueRefusal.objects.filter(plant=rp.plant).exists()
    assert MethodIssueVersion.objects.filter(issue=rp.issue_on(FIRST)).count() == 1
    replayed = rp.issued_calls[calls_before]
    assert history_hours(replayed, stop_day) == set()
    target_fact = next(f for f in reversed(replayed.plant.facts_by_date) if f.first_day <= FIRST)
    assert target_fact.dc_mw == pytest.approx(60.0)
