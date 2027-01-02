import threading
from collections.abc import Iterator
from datetime import date, timedelta

import pytest
from django.conf import LazySettings
from django.db import connection, connections
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from pyracast.accounts.authorization import Member as WorkspaceMember
from pyracast.forecast_method.contract import (
    DayDiagnostics,
    DayForecast,
    HourForecast,
    Member,
    MethodInput,
    MethodOutput,
)
from pyracast.incidents.models import IncidentRevision
from pyracast.incidents.operations import save_incident
from pyracast.local_time import local_day_bounds
from pyracast.method_forecasts import issue as issue_mod
from pyracast.method_forecasts.assemble import canonical_json
from pyracast.method_forecasts.calculation import Calculation
from pyracast.method_forecasts.forecast_update_reconcile import reconcile_forecast_updates
from pyracast.method_forecasts.forecast_update_runtime import (
    MAX_ATTEMPTS,
    _claim_state,
    _clear_state,
    deliver_forecast_update,
)
from pyracast.method_forecasts.forecast_update_scope import assess_plant_calls
from pyracast.method_forecasts.inputs import Prepared
from pyracast.method_forecasts.runtime import deliver_method_issue
from pyracast.plants.models import (
    ForecastUpdateLane,
    ForecastUpdateState,
    ForecastUpdateStatus,
    MethodIssueRefusal,
    MethodIssueVersion,
    Plant,
)
from tests.support.delivery_health import health_count
from tests.support.forecast_replay import (
    FIRST,
    HOUR,
    ReplayPlant,
    replay_plant,
    without_reconcile_time_budget,
)
from tests.support.immutable_rows import replace_rows
from tests.support.method_issues import (
    LIVE_SLOT,
    VERSION,
    count_stations,
    for_days,
    pending_slot,
    sample_stages,
)

HISTORY_DAYS = (date(2026, 11, 25), date(2026, 11, 26), date(2026, 11, 27))
ZONE = "Europe/Istanbul"

pytestmark = pytest.mark.django_db(transaction=True)


@pytest.fixture(autouse=True)
def _hold_reconcile_time_budget() -> Iterator[None]:
    with without_reconcile_time_budget():
        yield


def _dc_scaled_method(inputs: MethodInput) -> MethodOutput:
    days: list[DayForecast] = []
    for day in inputs.target_days:
        start, end = local_day_bounds(day, inputs.plant.timezone)
        fact = next(f for f in reversed(inputs.plant.facts_by_date) if f.first_day <= day)
        power = min(fact.dc_mw * 0.5, fact.export_limit_mw)
        count = (end - start) // HOUR
        used = (Member.ICON_GLOBAL, Member.GFS)
        hours = tuple(
            HourForecast(start + idx * HOUR, power if 9 <= idx < 15 else 0.0, "blend")
            for idx in range(count)
        )
        diagnostics = DayDiagnostics(dict.fromkeys(used, 1.0), dict.fromkeys(used), 420, 400, 30)
        days.append(
            DayForecast(day, "issued", used, hours, diagnostics, stages=sample_stages(len(hours)))
        )
    return MethodOutput(VERSION, tuple(days))


def _seed_plant(
    monkeypatch: pytest.MonkeyPatch,
    settings: LazySettings,
    *,
    label: str = "",
    seed_weather: bool = True,
) -> ReplayPlant:
    rp = replay_plant(monkeypatch, settings, label=label)
    rp.issue_with(_dc_scaled_method)
    count_stations(rp.plant, rp.system.admin, LIVE_SLOT - timedelta(days=5), count=10)
    for day in HISTORY_DAYS:
        rp.meters(day, kind="realtime_generation", value="20")
    if seed_weather:
        rp.named_runs(FIRST, (Member.ICON_GLOBAL, Member.GFS), LIVE_SLOT - timedelta(hours=1))
        rp.named_runs(
            FIRST + timedelta(days=1),
            (Member.ICON_GLOBAL, Member.GFS),
            LIVE_SLOT - timedelta(hours=1),
        )
    return rp


def test_save_between_cycle_start_and_sweep_is_assessed_not_cleared(
    monkeypatch: pytest.MonkeyPatch,
    settings: LazySettings,
) -> None:
    rp = _seed_plant(monkeypatch, settings, label="cycle_race")
    rp.morning(LIVE_SLOT)

    cycle_start = LIVE_SLOT + timedelta(hours=1)
    save_at = cycle_start + timedelta(seconds=5)
    start, _ = local_day_bounds(LIVE_SLOT.date(), ZONE)
    rp.outage(start, None, recorded_at=save_at, effect="reduced_capacity", panels_mw=60.0)
    rp.plant.refresh_from_db()
    assert rp.plant.forecast_updates_dirty_since == save_at

    # Dispatcher passes its earlier cycle_start timestamp into reconciliation.
    rp.at(cycle_start)
    reconcile_forecast_updates(cycle_start)

    states = list(ForecastUpdateState.objects.filter(plant=rp.plant, call_scope="ahead"))
    assert len(states) == 1
    assert states[0].status == ForecastUpdateStatus.PENDING


def test_morning_issue_publishing_behind_late_outage_wakes_reconciliation(
    monkeypatch: pytest.MonkeyPatch,
    settings: LazySettings,
) -> None:
    # Control plant without concurrent outage proves morning payload stays byte-identical.
    control = _seed_plant(monkeypatch, settings, label="morning_control", seed_weather=True)
    control.morning(LIVE_SLOT)
    control_issue = control.issue_on(FIRST)
    assert control_issue.payloads is not None

    # Order A: late partial outage saves AND sweep clears dirty_since BEFORE morning commits.
    rp = _seed_plant(monkeypatch, settings, label="morning_race_a", seed_weather=False)
    rp.at(LIVE_SLOT)
    job = pending_slot(rp.plant, LIVE_SLOT)

    fit_entered = threading.Event()
    sweep_finished = threading.Event()
    errors: list[Exception] = []
    fit_seen: list[bool] = []
    mark_cleared: list[bool] = []
    real_forecast = issue_mod.forecast
    triggered = False

    def racing_forecast(
        calculation: Calculation, prepared: Prepared, asked: tuple[date, ...]
    ) -> MethodOutput:
        inputs = for_days(prepared, asked)
        nonlocal triggered
        result = real_forecast(calculation, prepared, asked)
        if not triggered and FIRST in inputs.target_days:
            triggered = True
            fit_entered.set()
            assert sweep_finished.wait(timeout=10), (
                "Timed out waiting for concurrent outage & sweep"
            )
        return result

    save_at = LIVE_SLOT + timedelta(seconds=10)
    sweep_at = LIVE_SLOT + timedelta(seconds=15)

    def concurrent_save_and_sweep() -> None:
        try:
            fit_seen.append(fit_entered.wait(timeout=10))
            start, _ = local_day_bounds(LIVE_SLOT.date(), ZONE)
            inc = rp.outage(
                start, None, recorded_at=save_at, effect="reduced_capacity", panels_mw=60.0
            )
            replace_rows(IncidentRevision.objects.filter(incident=inc), created_at=save_at)
            Plant.objects.filter(pk=rp.plant.pk).update(forecast_updates_dirty_since=save_at)
            reconcile_forecast_updates(sweep_at)
            rp.plant.refresh_from_db()
            mark_cleared.append(rp.plant.forecast_updates_dirty_since is None)
            rp.at(LIVE_SLOT)
        except Exception as exc:
            errors.append(exc)
        finally:
            connections.close_all()
            sweep_finished.set()

    worker = threading.Thread(target=concurrent_save_and_sweep)
    worker.start()
    try:
        with monkeypatch.context() as mp:
            mp.setattr(issue_mod, "forecast", racing_forecast)
            deliver_method_issue(job.pk)
    finally:
        worker.join(timeout=15)
    assert not worker.is_alive()
    assert not errors, errors
    assert fit_seen == [True]
    assert mark_cleared == [True]

    issued = rp.issue_on(FIRST)
    assert issued.payloads is not None
    # Morning computation and issued payload must stay byte-for-byte unchanged.
    norm_control = {
        k: {**v, "configuration": {**v["configuration"], "id": 0}}
        for k, v in control_issue.payloads.items()
    }
    norm_issued = {
        k: {**v, "configuration": {**v["configuration"], "id": 0}}
        for k, v in issued.payloads.items()
    }
    assert canonical_json(norm_issued) == canonical_json(norm_control)

    # Publishing behind the newer outage revision MUST have re-stamped dirty_since.
    rp.plant.refresh_from_db()
    assert rp.plant.forecast_updates_dirty_since is not None

    after_publish = LIVE_SLOT + timedelta(seconds=30)
    rp.at(after_publish)
    reconcile_forecast_updates(after_publish)
    state = ForecastUpdateState.objects.get(plant=rp.plant, call_scope="ahead")
    deliver_forecast_update(state.pk, bypass_admission=True)
    ver = MethodIssueVersion.objects.get(issue=issued, version_number=1)
    assert ver.payloads["60"]["energy_mwh"] == pytest.approx(180.0)

    # Order B: late partial outage saves while morning fit runs, morning commits BEFORE sweep runs.
    rp_b = _seed_plant(monkeypatch, settings, label="morning_race_b", seed_weather=False)
    rp_b.at(LIVE_SLOT)
    job_b = pending_slot(rp_b.plant, LIVE_SLOT)
    fit_b = threading.Event()
    saved_b = threading.Event()
    errors_b: list[Exception] = []
    fit_seen_b: list[bool] = []
    triggered_b = False

    def racing_forecast_b(
        calculation: Calculation, prepared: Prepared, asked: tuple[date, ...]
    ) -> MethodOutput:
        inputs = for_days(prepared, asked)
        nonlocal triggered_b
        result = real_forecast(calculation, prepared, asked)
        if not triggered_b and FIRST in inputs.target_days:
            triggered_b = True
            fit_b.set()
            assert saved_b.wait(timeout=10), "Timed out waiting for concurrent outage save"
        return result

    def concurrent_save_only() -> None:
        try:
            fit_seen_b.append(fit_b.wait(timeout=10))
            start, _ = local_day_bounds(LIVE_SLOT.date(), ZONE)
            inc_b = rp_b.outage(
                start, None, recorded_at=save_at, effect="reduced_capacity", panels_mw=60.0
            )
            replace_rows(IncidentRevision.objects.filter(incident=inc_b), created_at=save_at)
            Plant.objects.filter(pk=rp_b.plant.pk).update(forecast_updates_dirty_since=save_at)
            rp_b.at(LIVE_SLOT)
        except Exception as exc:
            errors_b.append(exc)
        finally:
            connections.close_all()
            saved_b.set()

    worker_b = threading.Thread(target=concurrent_save_only)
    worker_b.start()
    try:
        with monkeypatch.context() as mp:
            mp.setattr(issue_mod, "forecast", racing_forecast_b)
            deliver_method_issue(job_b.pk)
    finally:
        worker_b.join(timeout=15)
    assert not worker_b.is_alive()
    assert not errors_b, errors_b
    assert fit_seen_b == [True]
    rp_b.at(after_publish)
    reconcile_forecast_updates(after_publish)
    state_b = ForecastUpdateState.objects.get(plant=rp_b.plant, call_scope="ahead")
    deliver_forecast_update(state_b.pk, bypass_admission=True)
    ver_b = MethodIssueVersion.objects.get(issue=rp_b.issue_on(FIRST), version_number=1)
    assert ver_b.payloads["60"]["energy_mwh"] == pytest.approx(180.0)


def test_concurrent_stop_changing_sibling_day_fingerprint_discards_publish_and_refusal(
    monkeypatch: pytest.MonkeyPatch,
    settings: LazySettings,
) -> None:
    # Part A: publication discards when a stop after meter window changes D+2's day_fingerprint.
    rp = _seed_plant(monkeypatch, settings, label="sibling_pub", seed_weather=True)
    rp.morning(LIVE_SLOT)
    day0_start, _ = local_day_bounds(LIVE_SLOT.date(), ZONE)
    day1_start, _ = local_day_bounds(FIRST, ZONE)
    t1 = day1_start + timedelta(hours=16)
    rp.outage(day0_start, None, recorded_at=t1, effect="reduced_capacity", panels_mw=60.0)
    run_at = t1 + timedelta(minutes=1)
    rp.at(run_at)
    reconcile_forecast_updates(run_at)
    state = ForecastUpdateState.objects.get(plant=rp.plant, call_scope="ahead")
    call_fp_before = state.target_call_fingerprint

    real_forecast = issue_mod.forecast
    added_stop = False

    def add_stop_on_day1_during_fit(
        calculation: Calculation, prepared: Prepared, asked: tuple[date, ...]
    ) -> MethodOutput:
        nonlocal added_stop
        result = real_forecast(calculation, prepared, asked)
        if not added_stop:
            added_stop = True
            stop_at = run_at + timedelta(seconds=5)
            # Full stop on FIRST (after ahead call's meter window end, before FIRST+1 midnight).
            rp.outage(
                day1_start + timedelta(hours=10),
                day1_start + timedelta(hours=14),
                recorded_at=stop_at,
                effect="plant_stopped",
            )
            rp.at(stop_at + timedelta(seconds=2))
        return result

    with monkeypatch.context() as mp:
        mp.setattr(issue_mod, "forecast", add_stop_on_day1_during_fit)
        deliver_forecast_update(state.pk, bypass_admission=True)

    assert MethodIssueVersion.objects.filter(plant=rp.plant).count() == 0
    state.refresh_from_db()
    assert state.status == ForecastUpdateStatus.PENDING
    assert state.attempts == 0
    assert state.target_call_fingerprint == call_fp_before
    assert state.due_since == run_at + timedelta(seconds=5)
    rp.plant.refresh_from_db()
    assert rp.plant.forecast_updates_dirty_since is not None

    # Next delivery commits with the updated day_fingerprint for FIRST + 1.
    deliver_forecast_update(state.pk, bypass_admission=True)
    day2 = FIRST + timedelta(days=1)
    # Only the own round of the day before is still to come, and its delivery ends the queue.
    after = run_at + timedelta(minutes=1)
    [still_due] = assess_plant_calls(rp.plant, after).due
    assert still_due.call_key.call_scope == "today"
    daylight_state = ForecastUpdateState.objects.get(plant=rp.plant, call_scope="today")
    deliver_forecast_update(daylight_state.pk, bypass_admission=True)
    assert not assess_plant_calls(rp.plant, after).due
    ver_day2 = MethodIssueVersion.objects.get(issue=rp.issue_on(day2), version_number=1)
    assert ver_day2.call_fingerprint == call_fp_before

    # Part B: refusal publication also discards when sibling day_fingerprint changes during fit.
    rp_ref = _seed_plant(monkeypatch, settings, label="sibling_refusal", seed_weather=False)
    rp_ref.morning(LIVE_SLOT)
    rp_ref.outage(day0_start, None, recorded_at=t1, effect="reduced_capacity", panels_mw=60.0)
    rp_ref.at(run_at)
    reconcile_forecast_updates(run_at)
    ref_state = ForecastUpdateState.objects.get(plant=rp_ref.plant, call_scope="ahead")
    added_ref_stop = False

    def short_history_with_concurrent_stop(
        calculation: Calculation, prepared: Prepared, asked: tuple[date, ...]
    ) -> MethodOutput:
        inputs = for_days(prepared, asked)
        nonlocal added_ref_stop
        if not added_ref_stop:
            added_ref_stop = True
            stop_at = run_at + timedelta(seconds=5)
            rp_ref.outage(
                day1_start + timedelta(hours=10),
                day1_start + timedelta(hours=14),
                recorded_at=stop_at,
                effect="plant_stopped",
            )
            rp_ref.at(stop_at + timedelta(seconds=2))
        days = tuple(
            DayForecast(
                day,
                "short_meter_history",
                (),
                (),
                DayDiagnostics({}, {}, 0, 0, 0),
                stages=None,
            )
            for day in inputs.target_days
        )
        return MethodOutput(VERSION, days)

    with monkeypatch.context() as mp:
        mp.setattr(issue_mod, "forecast", short_history_with_concurrent_stop)
        deliver_forecast_update(ref_state.pk, bypass_admission=True)

    assert MethodIssueRefusal.objects.filter(plant=rp_ref.plant).count() == 0
    ref_state.refresh_from_db()
    assert ref_state.status == ForecastUpdateStatus.PENDING
    assert ref_state.attempts == 0


def test_superseded_worker_failure_and_clear_cannot_exhaust_or_delete_retargeted_update(
    monkeypatch: pytest.MonkeyPatch,
    settings: LazySettings,
) -> None:
    rp = _seed_plant(monkeypatch, settings, label="retarget_fail", seed_weather=True)
    rp.morning(LIVE_SLOT)
    day0_start, _ = local_day_bounds(LIVE_SLOT.date(), ZONE)
    t1 = LIVE_SLOT + timedelta(hours=1)
    inc = rp.outage(day0_start, None, recorded_at=t1, effect="reduced_capacity", panels_mw=60.0)
    run_at = t1 + timedelta(minutes=1)
    rp.at(run_at)
    reconcile_forecast_updates(run_at)
    state = ForecastUpdateState.objects.get(plant=rp.plant, call_scope="ahead")
    fp1 = state.target_call_fingerprint

    # Drive to MAX_ATTEMPTS - 1 so the next failure would exhaust fp1.
    def boom(*_args: object, **_kwargs: object) -> MethodOutput:
        raise RuntimeError("transient compute crash")

    attempt_at = run_at
    with monkeypatch.context() as mp:
        mp.setattr(issue_mod, "forecast", boom)
        for _ in range(MAX_ATTEMPTS - 1):
            rp.at(attempt_at)
            deliver_forecast_update(state.pk, bypass_admission=True)
            state.refresh_from_db()
            attempt_at = state.available_at + timedelta(seconds=1)
    assert state.attempts == MAX_ATTEMPTS - 1

    # On the final attempt for fp1, a newer edit (fp2) is saved AND reconciled while fit runs,
    # then the old fit fails. fp2 MUST NOT be exhausted and MUST become schedulable with attempts=0.
    edit_at = attempt_at + timedelta(seconds=5)
    sweep_at = edit_at + timedelta(seconds=5)

    def retarget_then_fail(*_args: object, **_kwargs: object) -> MethodOutput:
        rp.at(edit_at)
        inc.refresh_from_db()
        save_incident(
            WorkspaceMember(rp.system.member),
            rp.system.tenant.pk,
            rp.system.region.pk,
            rp.plant.pk,
            incident_id=inc.pk,
            expected_revision=inc.revision,
            kind="other",
            title="Newer 40 MW edit",
            notes="",
            starts_at=day0_start,
            ends_at=None,
            effect="reduced_capacity",
            stations_out=[],
            available_dc_mw=40.0,
        )
        rp.at(sweep_at)
        reconcile_forecast_updates(sweep_at)
        raise RuntimeError("stale attempt crash")

    rp.at(attempt_at)
    with monkeypatch.context() as mp:
        mp.setattr(issue_mod, "forecast", retarget_then_fail)
        deliver_forecast_update(state.pk, bypass_admission=True)

    state.refresh_from_db()
    assert state.target_call_fingerprint != fp1
    fp2 = state.target_call_fingerprint
    assert state.status == ForecastUpdateStatus.PENDING
    assert state.attempts == 0
    assert state.lease_token is None
    assert state.settled_at is None
    rp.plant.refresh_from_db()
    assert rp.plant.forecast_updates_dirty_since is None

    # Part B: a worker holding fp2's claim that calls _clear_state after fp3 is reconciled
    # MUST NOT delete fp3's state row!
    claim_at = sweep_at + timedelta(seconds=5)
    rp.at(claim_at)
    claimed = _claim_state(state.pk, bypass_admission=True)
    assert claimed is not None
    _, token_fp2, _ = claimed

    edit3_at = claim_at + timedelta(seconds=5)
    sweep3_at = edit3_at + timedelta(seconds=5)
    rp.at(edit3_at)
    inc.refresh_from_db()
    save_incident(
        WorkspaceMember(rp.system.member),
        rp.system.tenant.pk,
        rp.system.region.pk,
        rp.plant.pk,
        incident_id=inc.pk,
        expected_revision=inc.revision,
        kind="other",
        title="Third 50 MW edit",
        notes="",
        starts_at=day0_start,
        ends_at=None,
        effect="reduced_capacity",
        stations_out=[],
        available_dc_mw=50.0,
    )
    rp.at(sweep3_at)
    reconcile_forecast_updates(sweep3_at)

    _clear_state(rp.plant, state.pk, token_fp2, fp2)
    state.refresh_from_db()
    assert state.target_call_fingerprint != fp2
    assert state.status == ForecastUpdateStatus.PENDING
    assert state.attempts == 0
    assert state.lease_token is None

    # Now deliver fp3 cleanly.
    deliver_forecast_update(state.pk, bypass_admission=True)
    ver = MethodIssueVersion.objects.get(issue=rp.issue_on(FIRST), version_number=1)
    assert ver.payloads["60"]["energy_mwh"] == pytest.approx(150.0)


def test_reconcile_selects_only_dirty_plants_and_expired_running_leases(
    monkeypatch: pytest.MonkeyPatch,
    settings: LazySettings,
) -> None:
    day0_start, _ = local_day_bounds(LIVE_SLOT.date(), ZONE)
    t1 = LIVE_SLOT + timedelta(hours=1)
    sweep_at = t1 + timedelta(minutes=1)
    check_at = sweep_at + timedelta(minutes=2)

    def make_state_plant(
        label: str, *, seed_weather: bool = False
    ) -> tuple[ReplayPlant, ForecastUpdateState]:
        rp = _seed_plant(monkeypatch, settings, label=label, seed_weather=seed_weather)
        rp.morning(LIVE_SLOT)
        rp.outage(day0_start, None, recorded_at=t1, effect="reduced_capacity", panels_mw=60.0)
        rp.at(sweep_at)
        reconcile_forecast_updates(sweep_at)
        st = ForecastUpdateState.objects.get(plant=rp.plant, call_scope="ahead")
        return rp, st

    rp_pending, _st_pending = make_state_plant("sel_pending", seed_weather=True)
    rp_retry, st_retry = make_state_plant("sel_retry")
    rp_running, st_running = make_state_plant("sel_running")
    rp_settled, st_settled = make_state_plant("sel_settled")
    rp_expired, st_expired = make_state_plant("sel_expired")
    ForecastUpdateState.objects.filter(call_scope="today").delete()

    # Backed-off RETRY row (via one transient failure).
    rp_retry.at(sweep_at)
    with monkeypatch.context() as mp:
        mp.setattr(
            issue_mod, "forecast", lambda *_a, **_k: (_ for _ in ()).throw(RuntimeError("boom"))
        )
        deliver_forecast_update(st_retry.pk, bypass_admission=True)
    st_retry.refresh_from_db()
    assert st_retry.status == ForecastUpdateStatus.RETRY
    # Ensure check_at is strictly before retry backoff expires.
    check_at = min(check_at, st_retry.available_at - timedelta(seconds=10))

    # Active unexpired RUNNING lease.
    rp_running.at(sweep_at)
    assert _claim_state(st_running.pk, bypass_admission=True) is not None
    st_running.refresh_from_db()
    assert st_running.lease_expires_at is not None
    assert st_running.lease_expires_at > check_at

    # Settled FAILED row (exhaust attempts).
    rp_settled.at(sweep_at)
    attempt_at = sweep_at
    with monkeypatch.context() as mp:
        mp.setattr(
            issue_mod, "forecast", lambda *_a, **_k: (_ for _ in ()).throw(RuntimeError("boom"))
        )
        for _ in range(MAX_ATTEMPTS):
            rp_settled.at(attempt_at)
            deliver_forecast_update(st_settled.pk, bypass_admission=True)
            st_settled.refresh_from_db()
            attempt_at = (st_settled.available_at or attempt_at) + timedelta(seconds=1)
    assert st_settled.status == ForecastUpdateStatus.FAILED

    # Expired RUNNING lease: claim at an earlier time so its lease expires before check_at.
    rp_expired.at(sweep_at)
    assert _claim_state(st_expired.pk, bypass_admission=True) is not None
    st_expired.refresh_from_db()
    assert st_expired.lease_expires_at is not None
    expired_check = st_expired.lease_expires_at + timedelta(seconds=5)
    # Keep rp_running unexpired and rp_retry backed off relative to expired_check.
    ForecastUpdateState.objects.filter(pk=st_running.pk).update(
        lease_expires_at=expired_check + timedelta(minutes=5)
    )
    ForecastUpdateState.objects.filter(pk=st_retry.pk).update(
        available_at=expired_check + timedelta(minutes=5)
    )
    Plant.objects.filter(
        pk__in=(
            rp_pending.plant.pk,
            rp_retry.plant.pk,
            rp_running.plant.pk,
            rp_settled.plant.pk,
            rp_expired.plant.pk,
        )
    ).update(forecast_updates_dirty_since=None)

    rp_expired.at(expired_check)
    with CaptureQueriesContext(connection) as queries:
        reconcile_forecast_updates(expired_check)

    plant_lock_queries = [
        q["sql"] for q in queries if 'FROM "plants_plant"' in q["sql"] and "FOR UPDATE" in q["sql"]
    ]
    # ONLY the one plant with the expired RUNNING lease may be locked!
    assert len(plant_lock_queries) == 1
    assert str(rp_expired.plant.pk) in plant_lock_queries[0]
    st_expired.refresh_from_db()
    assert st_expired.status == ForecastUpdateStatus.PENDING


def test_due_since_tracks_revision_introducing_target_not_unrelated_dirty_or_prior_target(
    monkeypatch: pytest.MonkeyPatch,
    settings: LazySettings,
) -> None:
    rp = _seed_plant(monkeypatch, settings, label="due_since_rev", seed_weather=True)
    rp.morning(LIVE_SLOT)
    day0_start, _ = local_day_bounds(LIVE_SLOT.date(), ZONE)

    # 1. Hour-old unrelated unknown-effect outage stamps dirty_since at t0 without changing target.
    t0 = LIVE_SLOT + timedelta(hours=1)
    rp.outage(day0_start, day0_start + timedelta(hours=1), recorded_at=t0, effect="unknown")
    rp.plant.refresh_from_db()
    assert rp.plant.forecast_updates_dirty_since == t0

    # 2. Fresh partial-capacity correction arrives one hour later at t1.
    t1 = t0 + timedelta(hours=1)
    inc = rp.outage(day0_start, None, recorded_at=t1, effect="reduced_capacity", panels_mw=60.0)
    rp.at(t1 + timedelta(minutes=1))
    reconcile_forecast_updates(t1 + timedelta(minutes=1))

    state = ForecastUpdateState.objects.get(plant=rp.plant, call_scope="ahead")
    assert state.due_since == t1

    # 3. Retargeting to 40 MW at t2 gives the new target due_since == t2 (not min(t1, t2)).
    t2 = t1 + timedelta(minutes=45)
    rp.at(t2)
    inc.refresh_from_db()
    save_incident(
        WorkspaceMember(rp.system.member),
        rp.system.tenant.pk,
        rp.system.region.pk,
        rp.plant.pk,
        incident_id=inc.pk,
        expected_revision=inc.revision,
        kind="other",
        title="Retarget 40 MW",
        notes="",
        starts_at=day0_start,
        ends_at=None,
        effect="reduced_capacity",
        stations_out=[],
        available_dc_mw=40.0,
    )
    replace_rows(
        IncidentRevision.objects.filter(incident=inc, revision=inc.revision + 1), created_at=t2
    )
    rp.at(t2 + timedelta(minutes=1))
    reconcile_forecast_updates(t2 + timedelta(minutes=1))
    state.refresh_from_db()
    assert state.due_since == t2

    # 4. Subsequent unrelated unknown-effect edit at t3 preserves due_since == t2.
    t3 = t2 + timedelta(minutes=15)
    rp.outage(
        day0_start + timedelta(hours=2),
        day0_start + timedelta(hours=3),
        recorded_at=t3,
        effect="unknown",
    )
    rp.at(t3 + timedelta(minutes=1))
    reconcile_forecast_updates(t3 + timedelta(minutes=1))
    state.refresh_from_db()
    assert state.due_since == t2


def test_forward_lane_serializes_concurrent_worker_claims_across_connections(
    monkeypatch: pytest.MonkeyPatch,
    settings: LazySettings,
) -> None:
    day0_start, _ = local_day_bounds(LIVE_SLOT.date(), ZONE)
    t1 = LIVE_SLOT + timedelta(hours=1)
    sweep_at = t1 + timedelta(minutes=1)

    rp1 = _seed_plant(monkeypatch, settings, label="fwd_serial_1", seed_weather=True)
    rp1.morning(LIVE_SLOT)
    loss1 = rp1.outage(day0_start, None, recorded_at=t1, effect="reduced_capacity", panels_mw=60.0)

    rp2 = _seed_plant(monkeypatch, settings, label="fwd_serial_2", seed_weather=False)
    rp2.morning(LIVE_SLOT)
    loss2 = rp2.outage(day0_start, None, recorded_at=t1, effect="reduced_capacity", panels_mw=40.0)

    rp1.at(sweep_at)
    reconcile_forecast_updates(sweep_at)
    st1 = ForecastUpdateState.objects.get(plant=rp1.plant, call_scope="ahead")
    st2 = ForecastUpdateState.objects.get(plant=rp2.plant, call_scope="ahead")
    assert st1.lane == ForecastUpdateLane.FORWARD
    assert st2.lane == ForecastUpdateLane.FORWARD

    # Ensure no live work blocks the forward lane at delivery time.

    real_forecast = issue_mod.forecast
    in_fit = threading.Event()
    release_fit = threading.Event()
    active_fits = 0
    max_concurrent_fits = 0
    fit_lock = threading.Lock()
    worker2_errors: list[Exception] = []
    lease_seen: list[bool] = []

    def synchronized_forecast(
        calculation: Calculation, prepared: Prepared, asked: tuple[date, ...]
    ) -> MethodOutput:
        nonlocal active_fits, max_concurrent_fits
        with fit_lock:
            active_fits += 1
            max_concurrent_fits = max(max_concurrent_fits, active_fits)
        if not in_fit.is_set():
            in_fit.set()
            assert release_fit.wait(timeout=10), "Timed out waiting for second worker attempt"
        try:
            return real_forecast(calculation, prepared, asked)
        finally:
            with fit_lock:
                active_fits -= 1

    def run_second_worker() -> None:
        try:
            lease_seen.append(in_fit.wait(timeout=10))
            # Delayed delivery arrives on an independent DB connection while worker 1 is fitting.
            deliver_forecast_update(st2.pk, bypass_admission=False)
        except Exception as exc:
            worker2_errors.append(exc)
        finally:
            connections.close_all()
            release_fit.set()

    with monkeypatch.context() as mp:
        mp.setattr(issue_mod, "forecast", synchronized_forecast)
        mp.setattr(timezone, "now", lambda: sweep_at + timedelta(seconds=10))
        t = threading.Thread(target=run_second_worker)
        t.start()
        try:
            deliver_forecast_update(st1.pk, bypass_admission=False)
        finally:
            t.join(timeout=15)

    assert not t.is_alive()
    assert not worker2_errors, worker2_errors
    assert lease_seen == [True]
    assert max_concurrent_fits == 1
    assert not ForecastUpdateState.objects.filter(pk=st1.pk).exists()
    st2.refresh_from_db()
    assert st2.status == ForecastUpdateStatus.PENDING

    # Once worker 1 finishes, worker 2 claims and completes st2 cleanly.
    rp2.at(sweep_at + timedelta(seconds=20))
    deliver_forecast_update(st2.pk, bypass_admission=False)
    assert not ForecastUpdateState.objects.filter(pk=st2.pk).exists()
    for owner, loss in ((rp1, loss1), (rp2, loss2)):
        revision = IncidentRevision.objects.get(incident=loss)
        pins = MethodIssueVersion.objects.filter(plant=owner.plant).values_list(
            "incident_revision_ids", flat=True
        )
        assert {key for keys in pins for key in keys} == {revision.pk}


def test_expired_running_lease_at_max_attempts_settles_failed_on_reclaim_and_claim(
    monkeypatch: pytest.MonkeyPatch,
    settings: LazySettings,
) -> None:
    day0_start, _ = local_day_bounds(LIVE_SLOT.date(), ZONE)
    t1 = LIVE_SLOT + timedelta(hours=1)
    sweep_at = t1 + timedelta(minutes=1)

    def make_exhausted_running(
        label: str, *, seed_weather: bool = False
    ) -> tuple[ReplayPlant, ForecastUpdateState]:
        rp = _seed_plant(monkeypatch, settings, label=label, seed_weather=seed_weather)
        rp.morning(LIVE_SLOT)
        rp.outage(day0_start, None, recorded_at=t1, effect="reduced_capacity", panels_mw=60.0)
        rp.at(sweep_at)
        reconcile_forecast_updates(sweep_at)
        st = ForecastUpdateState.objects.get(plant=rp.plant, call_scope="ahead")
        attempt_at = sweep_at
        with monkeypatch.context() as mp:
            mp.setattr(
                issue_mod,
                "forecast",
                lambda *_a, **_k: (_ for _ in ()).throw(RuntimeError("crash")),
            )
            for _ in range(MAX_ATTEMPTS - 1):
                rp.at(attempt_at)
                deliver_forecast_update(st.pk, bypass_admission=True)
                st.refresh_from_db()
                attempt_at = st.available_at + timedelta(seconds=1)
        # Claim attempt MAX_ATTEMPTS and simulate worker crash (lease never released).
        rp.at(attempt_at)
        assert _claim_state(st.pk, bypass_admission=True) is not None
        st.refresh_from_db()
        assert st.status == ForecastUpdateStatus.RUNNING
        assert st.attempts == MAX_ATTEMPTS
        return rp, st

    # Part A: sweep reclaim at MAX_ATTEMPTS settles FAILED while preserving due_since.
    rp_a, st_a = make_exhausted_running("expire_sweep", seed_weather=True)
    orig_due_a = st_a.due_since
    assert st_a.lease_expires_at is not None
    expired_a = st_a.lease_expires_at + timedelta(seconds=5)
    rp_a.at(expired_a)
    reconcile_forecast_updates(expired_a)
    st_a.refresh_from_db()
    assert st_a.status == ForecastUpdateStatus.FAILED
    assert st_a.settled_at is not None
    assert st_a.lease_token is None
    assert st_a.due_since == orig_due_a
    assert st_a.attempts == MAX_ATTEMPTS
    assert st_a.last_error == "lease_expired"

    # Part B: direct worker claim on expired RUNNING lease at MAX_ATTEMPTS also settles FAILED.
    rp_b, st_b = make_exhausted_running("expire_claim")
    orig_due_b = st_b.due_since
    assert st_b.lease_expires_at is not None
    expired_b = st_b.lease_expires_at + timedelta(seconds=5)
    rp_b.at(expired_b)
    fit_called = False

    def should_not_run(*_args: object, **_kwargs: object) -> MethodOutput:
        nonlocal fit_called
        fit_called = True
        raise AssertionError("Fit must not run after attempt limit exhaustion")

    with monkeypatch.context() as mp:
        mp.setattr(issue_mod, "forecast", should_not_run)
        deliver_forecast_update(st_b.pk, bypass_admission=True)

    assert not fit_called
    st_b.refresh_from_db()
    assert st_b.status == ForecastUpdateStatus.FAILED
    assert st_b.settled_at is not None
    assert st_b.lease_token is None
    assert st_b.due_since == orig_due_b
    assert st_b.last_error == "lease_expired"

    # Part C: a genuine new outage edit revives the FAILED row back to PENDING with attempts=0.
    revive_at = expired_a + timedelta(minutes=5)
    rp_a.outage(day0_start, None, recorded_at=revive_at, effect="reduced_capacity", panels_mw=40.0)
    rp_a.at(revive_at + timedelta(seconds=10))
    reconcile_forecast_updates(revive_at + timedelta(seconds=10))
    st_a.refresh_from_db()
    assert st_a.status == ForecastUpdateStatus.PENDING
    assert st_a.attempts == 0
    assert st_a.settled_at is None


@pytest.mark.parametrize("refuse", [False, True])
def test_delivery_between_assessment_and_sweep_does_not_recreate_work(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings, refuse: bool
) -> None:
    from concurrent.futures import ThreadPoolExecutor
    from datetime import datetime
    from typing import Any
    from unittest.mock import patch

    from django.test import Client

    from pyracast.method_forecasts import forecast_update_reconcile as sweep
    from pyracast.method_forecasts.forecast_update_scope import (
        PlantAssessment,
        assess_plant_calls,
    )
    from tests.support.forecast_replay import hourly_method

    rp = _seed_plant(monkeypatch, settings)
    rp.morning()
    start, _ = local_day_bounds(LIVE_SLOT.date(), ZONE)
    now = LIVE_SLOT + HOUR
    rp.outage(start, None, recorded_at=now, effect="reduced_capacity", panels_mw=60)
    reconcile_forecast_updates(now)
    state = ForecastUpdateState.objects.get(plant=rp.plant, call_scope="ahead")
    rp.outage(start, start + HOUR, recorded_at=now, effect="unknown")
    if refuse:
        rp.issue_with(hourly_method(VERSION, None, status_on={FIRST: "short_meter_history"}))
    assessed = threading.Event()
    resume = threading.Event()

    def visit() -> None:
        try:
            reconcile_forecast_updates(now)
        finally:
            connections.close_all()

    def pause(
        plant: Plant,
        at: datetime,
        **kwargs: Any,
    ) -> PlantAssessment:
        result = assess_plant_calls(plant, at, **kwargs)
        assessed.set()
        if not resume.wait(timeout=10):
            raise TimeoutError
        return result

    with (
        patch.object(sweep, "assess_plant_calls", side_effect=pause),
        ThreadPoolExecutor(1) as pool,
    ):
        future = pool.submit(visit)
        try:
            assert assessed.wait(timeout=10)
            deliver_forecast_update(state.pk, bypass_admission=True)
        finally:
            resume.set()
        future.result()
    rp.plant.refresh_from_db()
    assert rp.plant.forecast_updates_dirty_since == now
    assert MethodIssueVersion.objects.filter(plant=rp.plant).count() == (0 if refuse else 2)
    assert MethodIssueRefusal.objects.filter(plant=rp.plant).count() == (2 if refuse else 0)
    assert not ForecastUpdateState.objects.filter(
        plant=rp.plant, call_scope="ahead", status="pending"
    ).exists()
    client = Client()
    client.force_login(rp.system.member)
    url = (
        f"/api/tenants/{rp.system.tenant.pk}/regions/{rp.system.region.pk}"
        f"/plants/{rp.plant.pk}/forecast/"
    )
    response = client.get(url, {"date": FIRST.isoformat()})
    assert response.json()["forecast_update"]["state"] == ("failed" if refuse else "updated")
    reconcile_forecast_updates(now)
    assert Plant.objects.get(pk=rp.plant.pk).forecast_updates_dirty_since is None
    assert not ForecastUpdateState.objects.filter(
        plant=rp.plant, status="pending", call_scope="ahead"
    ).exists()


def test_contended_completion_refunds_only_the_owned_delivery(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    from concurrent.futures import ThreadPoolExecutor

    from django.db import transaction

    from pyracast.accounts.models import Tenant

    rp = _seed_plant(monkeypatch, settings)
    rp.morning()
    start, _ = local_day_bounds(LIVE_SLOT.date(), ZONE)
    now = LIVE_SLOT + HOUR
    rp.outage(start, None, recorded_at=now, effect="reduced_capacity", panels_mw=60)
    reconcile_forecast_updates(now)
    row = ForecastUpdateState.objects.get(plant=rp.plant, call_scope="ahead")

    def deliver() -> None:
        try:
            deliver_forecast_update(row.pk, bypass_admission=True)
        finally:
            connections.close_all()

    with ThreadPoolExecutor(1) as pool, transaction.atomic():
        Tenant.objects.select_for_update().get(pk=rp.system.tenant.pk)
        pool.submit(deliver).result(timeout=5)
    row.refresh_from_db()
    assert row.status == ForecastUpdateStatus.PENDING
    assert row.lease_token is None
    assert row.attempts == 0
    assert row.due_since == now
    assert not MethodIssueVersion.objects.exists()
    deliver_forecast_update(row.pk, bypass_admission=True)
    assert MethodIssueVersion.objects.filter(plant=rp.plant).count() == 2


def test_fresh_catch_up_of_old_revision_is_overdue_only_after_threshold_from_activation(
    monkeypatch: pytest.MonkeyPatch,
    settings: LazySettings,
) -> None:
    from dataclasses import replace

    from django.db import transaction

    from pyracast.method_forecasts.forecast_update_scope import target_due_since
    from pyracast.plants.models import MeasurementBasis, wake_forecast_updates
    from pyracast.plants.operations import activate_configuration
    from pyracast.plants.parameters import PlantParameters

    assert target_due_since(None, activation_at=None, fallback=LIVE_SLOT) == LIVE_SLOT
    assert target_due_since(LIVE_SLOT, activation_at=None, fallback=LIVE_SLOT + HOUR) == LIVE_SLOT
    assert (
        target_due_since(None, activation_at=LIVE_SLOT + HOUR, fallback=LIVE_SLOT)
        == LIVE_SLOT + HOUR
    )
    assert (
        target_due_since(LIVE_SLOT, activation_at=LIVE_SLOT + HOUR, fallback=LIVE_SLOT + 2 * HOUR)
        == LIVE_SLOT + HOUR
    )

    rp = _seed_plant(monkeypatch, settings, label="catchup_age", seed_weather=True)
    rp.morning(LIVE_SLOT)
    later_slot = LIVE_SLOT + timedelta(days=3)
    for offset in (3, 4):
        rp.named_runs(
            FIRST + timedelta(days=offset),
            (Member.ICON_GLOBAL, Member.GFS),
            later_slot - HOUR,
        )
    rp.morning(later_slot)

    day0_start, _ = local_day_bounds(LIVE_SLOT.date(), ZONE)
    old_edit_at = later_slot + timedelta(minutes=5)
    rp.outage(day0_start, None, recorded_at=old_edit_at, effect="reduced_capacity", panels_mw=60.0)
    # Clear dirty_since and states to model a pre-release record before catch-up activation.
    Plant.objects.filter(pk=rp.plant.pk).update(forecast_updates_dirty_since=None)
    ForecastUpdateState.objects.filter(plant=rp.plant).delete()

    activation_at = later_slot + timedelta(hours=2)
    rp.at(activation_at)
    wake_forecast_updates(rp.system.region.pk, activation_at)

    first_cycle = activation_at + timedelta(minutes=1)
    rp.at(first_cycle)
    reconcile_forecast_updates(first_cycle)

    fwd_state = ForecastUpdateState.objects.get(
        plant=rp.plant, slot_at=later_slot, call_scope="ahead"
    )
    bg_state = ForecastUpdateState.objects.get(
        plant=rp.plant, slot_at=LIVE_SLOT, call_scope="ahead"
    )
    assert fwd_state.lane == ForecastUpdateLane.FORWARD
    # The past day's own round judges its later hours, so it waits like the earlier one.
    daylight_state = ForecastUpdateState.objects.get(
        plant=rp.plant, slot_at=LIVE_SLOT, call_scope="today"
    )
    assert bg_state.lane == daylight_state.lane == ForecastUpdateLane.BACKGROUND
    assert fwd_state.due_since == activation_at
    assert bg_state.due_since == daylight_state.due_since == activation_at
    assert health_count("overdue_forecast_updates", first_cycle) == 0
    assert health_count("overdue_forecast_updates", activation_at + timedelta(minutes=29)) == 0
    assert health_count("overdue_forecast_updates", activation_at + timedelta(minutes=31)) == 1

    rp.at(activation_at + timedelta(minutes=5))
    for forward_state in ForecastUpdateState.objects.filter(
        plant=rp.plant, lane=ForecastUpdateLane.FORWARD
    ):
        deliver_forecast_update(forward_state.pk, bypass_admission=True)
    assert not ForecastUpdateState.objects.filter(
        plant=rp.plant, lane=ForecastUpdateLane.FORWARD
    ).exists()
    assert (
        health_count("overdue_forecast_updates", activation_at + timedelta(hours=23, minutes=59))
        == 0
    )
    assert (
        health_count("overdue_forecast_updates", activation_at + timedelta(hours=24, minutes=1))
        == 1
    )

    served_at = activation_at + timedelta(minutes=6)
    rp.at(served_at)
    for past_state in (bg_state, daylight_state):
        deliver_forecast_update(past_state.pk, bypass_admission=True)
    assert not ForecastUpdateState.objects.filter(plant=rp.plant).exists()
    assert not assess_plant_calls(rp.plant, served_at).due
    assert health_count("overdue_forecast_updates", activation_at + timedelta(hours=25)) == 0

    restored = _seed_plant(monkeypatch, settings, label="basis_restore_age", seed_weather=False)
    restored.morning(LIVE_SLOT)
    edit_at = LIVE_SLOT + timedelta(minutes=10)
    restored.outage(day0_start, None, recorded_at=edit_at, effect="reduced_capacity", panels_mw=55)
    original_params = PlantParameters.of(restored.plant.name, restored.configuration)
    restored.at(edit_at + timedelta(minutes=1))
    with transaction.atomic():
        activate_configuration(
            restored.system.admin,
            restored.plant,
            restored.system.region,
            replace(original_params, measurement_basis=MeasurementBasis.AC_GENERATION),
        )
    reconcile_forecast_updates(edit_at + timedelta(minutes=1))
    assert not ForecastUpdateState.objects.filter(plant=restored.plant).exists()

    reactivated_at = edit_at + timedelta(hours=2)
    restored.at(reactivated_at)
    with transaction.atomic():
        activate_configuration(
            restored.system.admin,
            restored.plant,
            restored.system.region,
            original_params,
        )
    reconcile_forecast_updates(reactivated_at + timedelta(minutes=1))
    restored_state = ForecastUpdateState.objects.get(plant=restored.plant, call_scope="ahead")
    assert restored_state.due_since == reactivated_at
    assert health_count("overdue_forecast_updates", reactivated_at + timedelta(minutes=1)) == 0
    assert health_count("overdue_forecast_updates", reactivated_at + timedelta(minutes=31)) == 1


def test_issue_published_behind_older_edit_is_due_from_publication_not_edit(
    monkeypatch: pytest.MonkeyPatch,
    settings: LazySettings,
) -> None:

    day0_start, _ = local_day_bounds(LIVE_SLOT.date(), ZONE)
    edit_at = LIVE_SLOT + timedelta(minutes=5)
    sweep_at = LIVE_SLOT + timedelta(minutes=6)
    published_at = LIVE_SLOT + timedelta(minutes=45)

    rp_a = _seed_plant(monkeypatch, settings, label="behind_cleared", seed_weather=True)
    rp_a.at(LIVE_SLOT)
    job_a = pending_slot(rp_a.plant, LIVE_SLOT)
    rp_a.outage(day0_start, None, recorded_at=edit_at, effect="reduced_capacity", panels_mw=60.0)
    rp_a.at(sweep_at)
    reconcile_forecast_updates(sweep_at)
    rp_a.plant.refresh_from_db()
    assert rp_a.plant.forecast_updates_dirty_since is None

    rp_a.at(published_at)
    deliver_method_issue(job_a.pk)
    rp_a.plant.refresh_from_db()
    assert rp_a.plant.forecast_updates_dirty_since == published_at
    assert health_count("overdue_forecast_updates", published_at) == 0

    reconcile_forecast_updates(published_at + timedelta(minutes=1))
    state_a = ForecastUpdateState.objects.get(plant=rp_a.plant, call_scope="ahead")
    assert state_a.due_since == published_at
    assert health_count("overdue_forecast_updates", published_at + timedelta(minutes=1)) == 0
    assert health_count("overdue_forecast_updates", published_at + timedelta(minutes=31)) == 1

    rp_a.at(published_at + timedelta(minutes=2))
    for open_state in ForecastUpdateState.objects.filter(plant=rp_a.plant):
        deliver_forecast_update(open_state.pk, bypass_admission=True)
    assert not ForecastUpdateState.objects.filter(plant=rp_a.plant).exists()

    rp_b = _seed_plant(monkeypatch, settings, label="behind_dirty", seed_weather=False)
    rp_b.at(LIVE_SLOT)
    job_b = pending_slot(rp_b.plant, LIVE_SLOT)
    rp_b.outage(day0_start, None, recorded_at=edit_at, effect="reduced_capacity", panels_mw=60.0)
    rp_b.at(published_at)
    deliver_method_issue(job_b.pk)

    reconcile_forecast_updates(published_at + timedelta(minutes=1))
    state_b = ForecastUpdateState.objects.get(plant=rp_b.plant, call_scope="ahead")
    assert state_b.due_since == published_at
    assert health_count("overdue_forecast_updates", published_at + timedelta(minutes=1)) == 0
    assert health_count("overdue_forecast_updates", published_at + timedelta(minutes=31)) == 1


def test_outstanding_target_keeps_age_across_retry_suspension_requeue_and_unrelated_edit(
    monkeypatch: pytest.MonkeyPatch,
    settings: LazySettings,
) -> None:
    from unittest.mock import patch

    from pyracast.trash import restore_region, trash_region

    rp = _seed_plant(monkeypatch, settings, label="preserve_age", seed_weather=True)
    rp.morning(LIVE_SLOT)
    day0_start, _ = local_day_bounds(LIVE_SLOT.date(), ZONE)

    t1 = LIVE_SLOT + timedelta(hours=1)
    rp.outage(day0_start, None, recorded_at=t1, effect="reduced_capacity", panels_mw=60.0)
    rp.at(t1 + timedelta(minutes=1))
    reconcile_forecast_updates(t1 + timedelta(minutes=1))
    state = ForecastUpdateState.objects.get(plant=rp.plant, call_scope="ahead")
    assert state.due_since == t1

    retry_at = t1 + timedelta(minutes=10)
    rp.at(retry_at)
    with patch("pyracast.method_forecasts.issue.forecast", side_effect=TimeoutError):
        deliver_forecast_update(state.pk, bypass_admission=True)
    state.refresh_from_db()
    assert state.status == ForecastUpdateStatus.RETRY
    assert state.due_since == t1

    unrelated_at = t1 + timedelta(minutes=15)
    rp.outage(
        day0_start + timedelta(hours=2),
        day0_start + timedelta(hours=3),
        recorded_at=unrelated_at,
        effect="unknown",
    )
    rp.at(unrelated_at + timedelta(minutes=1))
    reconcile_forecast_updates(unrelated_at + timedelta(minutes=1))
    state.refresh_from_db()
    assert state.due_since == t1

    scope = (WorkspaceMember(rp.system.member), rp.system.tenant.pk, rp.system.region.pk)
    rp.at(t1 + timedelta(minutes=20))
    trash_region(*scope)
    restored_at = t1 + timedelta(minutes=35)
    rp.at(restored_at)
    restore_region(*scope)
    rp.plant.refresh_from_db()
    assert rp.plant.forecast_updates_dirty_since == restored_at
    reconcile_forecast_updates(restored_at)
    state.refresh_from_db()
    assert state.due_since == t1
    assert health_count("overdue_forecast_updates", restored_at) == 1

    claim_at = restored_at + timedelta(minutes=1)
    rp.at(claim_at)
    assert _claim_state(state.pk, bypass_admission=True) is not None
    state.refresh_from_db()
    assert state.lease_expires_at is not None
    requeue_at = state.lease_expires_at + timedelta(seconds=5)
    rp.at(requeue_at)
    reconcile_forecast_updates(requeue_at)
    state.refresh_from_db()
    assert state.status == ForecastUpdateStatus.PENDING
    assert state.due_since == t1


def test_retargeting_to_older_revision_uses_activation_time_in_reconcile_and_worker(
    monkeypatch: pytest.MonkeyPatch,
    settings: LazySettings,
) -> None:

    day0_start, _ = local_day_bounds(LIVE_SLOT.date(), ZONE)
    t1 = LIVE_SLOT + timedelta(hours=1)
    t2 = t1 + timedelta(minutes=5)
    t3 = t2 + timedelta(minutes=45)

    rp_a = _seed_plant(monkeypatch, settings, label="retarget_rec", seed_weather=True)
    rp_a.morning(LIVE_SLOT)
    rp_a.outage(day0_start, None, recorded_at=t1, effect="reduced_capacity", panels_mw=60.0)
    reconcile_forecast_updates(t1 + timedelta(minutes=1))
    second_a = rp_a.outage(
        day0_start, None, recorded_at=t2, effect="reduced_capacity", panels_mw=40.0
    )
    reconcile_forecast_updates(t2 + timedelta(minutes=1))
    state_a = ForecastUpdateState.objects.get(plant=rp_a.plant, call_scope="ahead")
    assert state_a.due_since == t2

    rp_a.cancel(second_a, t3)
    rp_a.at(t3 + timedelta(minutes=1))
    reconcile_forecast_updates(t3 + timedelta(minutes=1))
    state_a.refresh_from_db()
    assert state_a.due_since == t3
    assert health_count("overdue_forecast_updates", t3 + timedelta(minutes=1)) == 0
    assert health_count("overdue_forecast_updates", t3 + timedelta(minutes=31)) == 1

    rp_a.at(t3 + timedelta(minutes=2))
    for open_state in ForecastUpdateState.objects.filter(plant=rp_a.plant):
        deliver_forecast_update(open_state.pk, bypass_admission=True)
    assert not ForecastUpdateState.objects.filter(plant=rp_a.plant).exists()

    rp_b = _seed_plant(monkeypatch, settings, label="retarget_worker", seed_weather=False)
    rp_b.morning(LIVE_SLOT)
    rp_b.outage(day0_start, None, recorded_at=t1, effect="reduced_capacity", panels_mw=60.0)
    reconcile_forecast_updates(t1 + timedelta(minutes=1))
    second_b = rp_b.outage(
        day0_start, None, recorded_at=t2, effect="reduced_capacity", panels_mw=40.0
    )
    reconcile_forecast_updates(t2 + timedelta(minutes=1))
    rp_b.at(t2 + timedelta(minutes=2))
    for today_state in ForecastUpdateState.objects.filter(plant=rp_b.plant, call_scope="today"):
        deliver_forecast_update(today_state.pk, bypass_admission=True)
    state_b = ForecastUpdateState.objects.get(plant=rp_b.plant, call_scope="ahead")
    assert state_b.due_since == t2

    real_forecast = issue_mod.forecast
    cancelled = False

    def cancel_during_fit(
        calculation: Calculation, prepared: Prepared, asked: tuple[date, ...]
    ) -> MethodOutput:
        nonlocal cancelled
        result = real_forecast(calculation, prepared, asked)
        if not cancelled:
            cancelled = True
            rp_b.cancel(second_b, t3)
            rp_b.at(t3 + timedelta(seconds=5))
        return result

    rp_b.at(t3 - timedelta(seconds=5))
    with monkeypatch.context() as mp:
        mp.setattr(issue_mod, "forecast", cancel_during_fit)
        deliver_forecast_update(state_b.pk, bypass_admission=True)

    assert not MethodIssueVersion.objects.filter(
        plant=rp_b.plant, issue=rp_b.issue_on(FIRST)
    ).exists()
    state_b.refresh_from_db()
    assert state_b.status == ForecastUpdateStatus.PENDING
    assert state_b.attempts == 0
    assert state_b.due_since == t3
    assert health_count("overdue_forecast_updates", t3 + timedelta(minutes=1)) == 0
    assert health_count("overdue_forecast_updates", t3 + timedelta(minutes=31)) == 1
    rp_b.at(t3 + timedelta(minutes=2))
    reconcile_forecast_updates(t3 + timedelta(minutes=2))
    state_b.refresh_from_db()
    assert state_b.due_since == t3
    assert health_count("overdue_forecast_updates", t3 + timedelta(minutes=2)) == 0
    assert health_count("overdue_forecast_updates", t3 + timedelta(minutes=31)) == 1
