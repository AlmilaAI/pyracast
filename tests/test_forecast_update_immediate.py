import json
import threading
import time
from collections.abc import Callable, Iterator, Sequence
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import ExitStack, contextmanager
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

import pytest
from django.conf import LazySettings
from django.contrib.auth.models import User
from django.db import connection, connections, transaction
from django.db.models import QuerySet
from django.test.utils import CaptureQueriesContext
from dramatiq import Actor
from dramatiq.brokers.stub import StubBroker

from pyracast.accounts.authorization import Member as WorkspaceMember
from pyracast.accounts.models import Membership, WorkspaceRole
from pyracast.background.admission import try_forward_update_lock
from pyracast.change_requests.models import IncidentChangeAction
from pyracast.change_requests.operations import approve_request, submit_incident
from pyracast.change_requests.preparation import decision_context, digest
from pyracast.forecast_method.contract import (
    DayDiagnostics,
    DayForecast,
    HourForecast,
    Member,
    MethodInput,
    MethodOutput,
)
from pyracast.incidents.candidates import RejectCandidate, review_candidate
from pyracast.incidents.models import (
    IncidentRevision,
    OutageCandidate,
    OutageCandidateKind,
    OutageReviewStatus,
)
from pyracast.incidents.operations import (
    finish_incident,
    lock_incident_plant,
    move_end_from_production,
    save_incident,
)
from pyracast.local_time import local_day_bounds
from pyracast.method_forecasts import forecast_update_reconcile as reconcile_mod
from pyracast.method_forecasts import forecast_update_runtime as runtime_mod
from pyracast.method_forecasts import morning_turns, open_stop_runtime
from pyracast.method_forecasts.background_admission import (
    Resource,
    forecast_updates_in_flight,
    forward_update_active,
    may_prepare_past,
    may_start,
)
from pyracast.method_forecasts.capacity_save import save_capacity
from pyracast.method_forecasts.forecast_update_observation import Observation, observe
from pyracast.method_forecasts.forecast_update_reconcile import (
    RECONCILE_LOCK_MILLISECONDS,
    RECONCILE_SECONDS,
    reconcile_forecast_updates,
    reconcile_forward_plant,
)
from pyracast.method_forecasts.forecast_update_runtime import (
    _claim_state,
    deliver_forecast_update,
)
from pyracast.method_forecasts.forecast_update_scope import CallKey, PlantAssessment
from pyracast.method_forecasts.models import MethodSlotJob
from pyracast.method_forecasts.retrospective_throttle import customer_work_held
from pyracast.method_forecasts.runtime import deliver_method_issue, lock_plant_for_forecast
from pyracast.notifications.models import (
    DEFAULT_SEND_TIME,
    ForecastUpdates,
    NotificationDelivery,
)
from pyracast.notifications.scheduler import enqueue_due
from pyracast.notifications.send_window import QUIET_PERIOD, regular_slot
from pyracast.orchestration import background as bg_mod
from pyracast.orchestration import dispatcher as dispatcher_mod
from pyracast.orchestration.background import (
    BackgroundRefill,
    dispatch_forward_forecast_updates,
    publish_forward_forecast_updates,
    wake_forward_forecast_updates,
)
from pyracast.orchestration.kinds import FORECAST_UPDATE_FORWARD, register_actors
from pyracast.plants.capacity import Correct, capacity_rows, latest_capacity
from pyracast.plants.models import (
    ForecastUpdateLane,
    ForecastUpdateState,
    ForecastUpdateStatus,
    MethodIssueVersion,
    Plant,
)
from pyracast.regions.customer_order import CustomerRank
from tests.support.concurrency import _backend_pid, _waits_for, committed_elsewhere
from tests.support.customer_ranks import mail_to, only_pyracast_looks
from tests.support.forecast_replay import (
    DAY,
    FIRST,
    HOUR,
    ReplayPlant,
    replay_plant,
    without_reconcile_time_budget,
)
from tests.support.method_issues import (
    LIVE_SLOT,
    VERSION,
    pending_slot,
    sample_stages,
)
from tests.support.rabbitmq import FakeRabbitmq, install_fake_rabbitmq
from tests.support.trash_operations import sibling_plant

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
    label: str = "imm",
    with_morning: bool = True,
) -> ReplayPlant:
    rp = replay_plant(monkeypatch, settings, label=label)
    rp.issue_with(_dc_scaled_method)
    for day in HISTORY_DAYS:
        rp.meters(day, kind="realtime_generation", value="20")
    if with_morning:
        rp.morning(LIVE_SLOT)
    return rp


def _pop_method_state_ids(server: FakeRabbitmq) -> list[int]:
    raw = server.queues.get("method", [])
    ids: list[int] = []
    for body in raw:
        payload = json.loads(body.decode("utf-8"))
        if payload["actor_name"] == FORECAST_UPDATE_FORWARD.actor:
            ids.append(int(payload["args"][0]))
    server.queues["method"] = []
    return ids


def test_person_outage_commit_assesses_today_and_tomorrow_at_once_while_older_days_wait_for_round(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    server = install_fake_rabbitmq(monkeypatch)
    rp = _seed_plant(monkeypatch, settings, label="imm_days", with_morning=False)
    past_slot = LIVE_SLOT - timedelta(days=1)
    rp.morning(past_slot)
    rp.morning(LIVE_SLOT)

    now = LIVE_SLOT + timedelta(hours=1)
    past_start, _ = local_day_bounds(LIVE_SLOT.date() - timedelta(days=1), ZONE)
    rp.outage(past_start, None, recorded_at=now, effect="reduced_capacity", panels_mw=60.0)

    # Without running reconcile_forecast_updates: today and tomorrow are already assessed and sent.
    states = list(ForecastUpdateState.objects.filter(plant=rp.plant).order_by("call_scope"))
    assert {(s.slot_at, s.call_scope, s.lane, s.priority_band) for s in states} == {
        (LIVE_SLOT, "ahead", ForecastUpdateLane.FORWARD, 0),
        (LIVE_SLOT, "today", ForecastUpdateLane.FORWARD, 0),
    }
    sent = _pop_method_state_ids(server)
    assert len(sent) == 1
    assert sent[0] == ForecastUpdateState.objects.get(plant=rp.plant, call_scope="ahead").pk

    # Older days remain untouched for the dispatcher round because dirty_since stays set.
    rp.plant.refresh_from_db()
    assert rp.plant.forecast_updates_dirty_since == now
    assert not ForecastUpdateState.objects.filter(
        plant=rp.plant, lane=ForecastUpdateLane.BACKGROUND
    ).exists()

    # Running the sent forward update immediately chains the second forward state (today) too.
    deliver_forecast_update(sent[0], lane=ForecastUpdateLane.FORWARD)
    chained = _pop_method_state_ids(server)
    assert chained == [ForecastUpdateState.objects.get(plant=rp.plant, call_scope="today").pk]
    deliver_forecast_update(chained[0], lane=ForecastUpdateLane.FORWARD)
    assert _pop_method_state_ids(server) == []
    assert MethodIssueVersion.objects.filter(plant=rp.plant).count() == 3

    # Later the dispatcher round sweeps older days into the background lane and clears dirty_since.
    reconcile_forecast_updates(now + timedelta(seconds=30))
    assert (
        Plant.objects.values_list("forecast_updates_dirty_since", flat=True).get(pk=rp.plant.pk)
        is None
    )
    assert ForecastUpdateState.objects.filter(
        plant=rp.plant, slot_at=past_slot, lane=ForecastUpdateLane.BACKGROUND
    ).exists()


def test_capacity_change_request_approval_cancel_and_stop_refusal_wake_immediately(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    server = install_fake_rabbitmq(monkeypatch)
    rp = _seed_plant(monkeypatch, settings, label="imm_entries")
    now = LIVE_SLOT + timedelta(hours=1)
    rp.at(now)

    # 1. Capacity change wakes forward updates on commit.
    cap = latest_capacity(rp.plant.pk)
    assert cap is not None
    rows = capacity_rows(cap)
    updated_row = replace(
        rows[0],
        export_limit_mw=(rows[0].export_limit_mw or 70.0) - 5.0,
    )
    save_capacity(
        WorkspaceMember(rp.system.member),
        rp.system.tenant.pk,
        rp.system.region.pk,
        rp.plant.pk,
        cap.revision,
        Correct(updated_row),
    )
    cap_sent = _pop_method_state_ids(server)
    assert len(cap_sent) == 1
    deliver_forecast_update(cap_sent[0], lane=ForecastUpdateLane.FORWARD)
    for follow_id in _pop_method_state_ids(server):
        deliver_forecast_update(follow_id, lane=ForecastUpdateLane.FORWARD)
    reconcile_forecast_updates(now + timedelta(seconds=5))

    # 2. Submitting an outage change request (by a viewer) does NOT wake; admin approving it DOES.
    viewer = User.objects.create_user(username="imm_viewer", email="viewer@example.com")
    Membership.objects.create(tenant=rp.system.tenant, user=viewer, role=WorkspaceRole.VIEWER)
    t2 = now + timedelta(minutes=2)
    rp.at(t2)
    start, end = local_day_bounds(FIRST, ZONE)
    req = submit_incident(
        WorkspaceMember(viewer),
        rp.system.tenant.pk,
        rp.system.region.pk,
        rp.plant.pk,
        action=IncidentChangeAction.CREATE,
        idempotency_key=uuid4(),
        values={
            "kind": "grid",
            "title": "Planned partial",
            "notes": "",
            "starts_at": start,
            "ends_at": end,
            "effect": "reduced_capacity",
            "stations_out": [],
            "available_dc_mw": 55.0,
        },
    )
    assert _pop_method_state_ids(server) == []
    assert not ForecastUpdateState.objects.filter(plant=rp.plant).exists()

    ctx = decision_context(req, rp.plant)
    approved = approve_request(
        WorkspaceMember(rp.system.member),
        rp.system.tenant.pk,
        req.pk,
        review_fingerprint="v1:" + digest(ctx["context"]),
    )
    approval_sent = _pop_method_state_ids(server)
    assert len(approval_sent) == 1

    # 3. Withdrawing (cancelling) the outage right back to baseline deletes the pending state.
    applied = approved.incident_change.applied_revision
    assert applied is not None
    incident = applied.incident
    t3 = t2 + timedelta(seconds=10)
    rp.at(t3)
    finish_incident(
        WorkspaceMember(rp.system.member),
        rp.system.tenant.pk,
        rp.system.region.pk,
        rp.plant.pk,
        incident_id=incident.pk,
        expected_revision=incident.revision,
        cancel=True,
    )
    assert not ForecastUpdateState.objects.filter(plant=rp.plant).exists()
    assert _pop_method_state_ids(server) == []

    # 4. Rejecting a full-stop candidate wakes forward assessment on commit.
    t4 = t3 + timedelta(minutes=1)
    rp.at(t4)
    cand_start, _cand_end = local_day_bounds(HISTORY_DAYS[-1], ZONE)
    candidate = OutageCandidate.objects.create(
        plant=rp.plant,
        kind=OutageCandidateKind.FULL_STOP,
        status="recovered",
        priority="red",
        starts_at=cand_start + 9 * HOUR,
        ends_at=cand_start + 13 * HOUR,
        observed_through=cand_start + 13 * HOUR,
        actual_mwh=0.0,
        expected_mwh=5.0,
        severity=1.0,
        evidence={},
        evidence_start=cand_start + 9 * HOUR,
        evidence_end=cand_start + 13 * HOUR,
        evaluated_at=t4,
        algorithm_version="v1",
        tracked_from=cand_start + 9 * HOUR,
        tracked_through=cand_start + 13 * HOUR,
        review_status=OutageReviewStatus.PENDING,
    )
    with patch.object(bg_mod, "reconcile_forward_plant", return_value=False) as wake_spy:
        review_candidate(
            WorkspaceMember(rp.system.member),
            rp.system.tenant.pk,
            rp.system.region.pk,
            rp.plant.pk,
            candidate_id=candidate.pk,
            expected_revision=candidate.revision,
            decision=RejectCandidate(reason="Plant was running"),
        )
    wake_spy.assert_called_once_with(rp.plant.pk)


def test_worker_meter_ended_stop_waits_for_round_and_unchanged_entry_sends_nothing(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    server = install_fake_rabbitmq(monkeypatch)
    rp = _seed_plant(monkeypatch, settings, label="imm_worker")
    now = LIVE_SLOT + timedelta(hours=1)
    start, _ = local_day_bounds(LIVE_SLOT.date() - timedelta(days=1), ZONE)

    # Create a whole-plant stop and clear its state to test meter-driven move_end_from_production.
    stop = rp.outage(start, None, recorded_at=now, effect="plant_stopped")
    _pop_method_state_ids(server)
    ForecastUpdateState.objects.filter(plant=rp.plant).delete()
    Plant.objects.filter(pk=rp.plant.pk).update(forecast_updates_dirty_since=None)

    # Meter ends the stop (actor=None): marks dirty_since, does NOT immediately assess or send.
    t2 = now + timedelta(minutes=5)
    rp.at(t2)
    rp.plant.refresh_from_db()
    with transaction.atomic():
        move_end_from_production(rp.plant, stop, start + 6 * HOUR)
    rp.plant.refresh_from_db()
    assert rp.plant.forecast_updates_dirty_since == t2
    assert not ForecastUpdateState.objects.filter(plant=rp.plant).exists()
    assert _pop_method_state_ids(server) == []

    # Clear dirty and test notes-only edit (forecast_changed=False): no dirty, no send.
    Plant.objects.filter(pk=rp.plant.pk).update(forecast_updates_dirty_since=None)
    stop.refresh_from_db()
    t3 = t2 + timedelta(minutes=1)
    rp.at(t3)
    save_incident(
        WorkspaceMember(rp.system.member),
        rp.system.tenant.pk,
        rp.system.region.pk,
        rp.plant.pk,
        incident_id=stop.pk,
        expected_revision=stop.revision,
        kind=stop.kind,
        title=stop.title,
        notes="Clarified operator note",
        starts_at=stop.starts_at,
        ends_at=stop.ends_at,
        effect=stop.effect,
        stations_out=list(stop.stations_out),
        available_dc_mw=stop.available_dc_mw,
    )
    assert (
        Plant.objects.values_list("forecast_updates_dirty_since", flat=True).get(pk=rp.plant.pk)
        is None
    )
    assert _pop_method_state_ids(server) == []

    # Outage strictly beyond tomorrow+2 changes no figure for today/tomorrow: sends nothing.
    rp_clean = _seed_plant(monkeypatch, settings, label="imm_unchanged")
    far_start, far_end = local_day_bounds(FIRST + timedelta(days=5), ZONE)
    rp_clean.outage(far_start, far_end, recorded_at=t3, effect="reduced_capacity", panels_mw=40.0)
    assert not ForecastUpdateState.objects.filter(plant=rp_clean.plant).exists()
    assert _pop_method_state_ids(server) == []


def test_burst_of_five_edits_runs_one_calculation_and_never_publishes_intermediate_state(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    server = install_fake_rabbitmq(monkeypatch)
    rp = _seed_plant(monkeypatch, settings, label="imm_burst")
    t0 = LIVE_SLOT + timedelta(hours=1)
    start, end = local_day_bounds(FIRST, ZONE)

    # Part A: 5 rapid edits before worker claims -> 1 calculation across all queued messages,
    # last edit wins.
    inc = rp.outage(start, end, recorded_at=t0, effect="reduced_capacity", panels_mw=80.0)
    for idx, mw in enumerate((75.0, 70.0, 65.0, 50.0), start=1):
        rp.at(t0 + timedelta(seconds=idx * 5))
        inc.refresh_from_db()
        inc = save_incident(
            WorkspaceMember(rp.system.member),
            rp.system.tenant.pk,
            rp.system.region.pk,
            rp.plant.pk,
            incident_id=inc.pk,
            expected_revision=inc.revision,
            kind="grid",
            title="Export restricted",
            notes="",
            starts_at=start,
            ends_at=end,
            effect="reduced_capacity",
            stations_out=[],
            available_dc_mw=mw,
        )

    sent = _pop_method_state_ids(server)
    assert sent
    calc_calls = 0
    original_recalc = runtime_mod._recalculate

    def counting_recalc(*args: object, **kwargs: object) -> object:
        nonlocal calc_calls
        calc_calls += 1
        return original_recalc(*args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(runtime_mod, "_recalculate", counting_recalc)
    for state_id in sent:
        deliver_forecast_update(state_id, lane=ForecastUpdateLane.FORWARD)
    assert calc_calls == 1
    ver = (
        MethodIssueVersion.objects.filter(issue=rp.issue_on(FIRST))
        .order_by("-version_number")
        .get()
    )
    assert ver.version_number == 1
    # 50.0 MW DC * 0.5 = 25.0 MW peak in _dc_scaled_method.
    assert ver.payloads["60"]["intervals"][10]["mean_power_mw"] == pytest.approx(25.0)

    # Part B: 4 edits arrive while calculation is in flight -> intermediate figure is NOT published,
    # and the single follow-up calculation publishes ONLY the final edit (30.0 MW DC -> 15.0 MW).
    t1 = t0 + timedelta(minutes=2)
    rp.at(t1)
    inc.refresh_from_db()
    inc = save_incident(
        WorkspaceMember(rp.system.member),
        rp.system.tenant.pk,
        rp.system.region.pk,
        rp.plant.pk,
        incident_id=inc.pk,
        expected_revision=inc.revision,
        kind="grid",
        title="Export restricted",
        notes="",
        starts_at=start,
        ends_at=end,
        effect="reduced_capacity",
        stations_out=[],
        available_dc_mw=46.0,
    )
    in_flight_sent = _pop_method_state_ids(server)
    assert len(in_flight_sent) == 1

    injected = False
    calc_calls = 0

    def edit_during_recalc(*args: object, **kwargs: object) -> object:
        nonlocal injected, calc_calls, inc
        calc_calls += 1
        result = original_recalc(*args, **kwargs)  # type: ignore[arg-type]
        if not injected:
            injected = True
            for step, mw in enumerate((42.0, 38.0, 34.0, 30.0), start=1):
                rp.at(t1 + timedelta(seconds=step * 2))
                inc.refresh_from_db()
                inc = save_incident(
                    WorkspaceMember(rp.system.member),
                    rp.system.tenant.pk,
                    rp.system.region.pk,
                    rp.plant.pk,
                    incident_id=inc.pk,
                    expected_revision=inc.revision,
                    kind="grid",
                    title="Export restricted",
                    notes="",
                    starts_at=start,
                    ends_at=end,
                    effect="reduced_capacity",
                    stations_out=[],
                    available_dc_mw=mw,
                )
            # Zero extra messages sent while calculation 1 was running.
            assert _pop_method_state_ids(server) == []
        return result

    monkeypatch.setattr(runtime_mod, "_recalculate", edit_during_recalc)
    deliver_forecast_update(in_flight_sent[0], lane=ForecastUpdateLane.FORWARD)
    # Intermediate 46 MW version was discarded, NOT written!
    assert MethodIssueVersion.objects.filter(issue=rp.issue_on(FIRST)).count() == 1
    # Follow-up wake immediately sent ONE message for the final 30 MW edit.
    follow_sent = _pop_method_state_ids(server)
    assert follow_sent == in_flight_sent
    deliver_forecast_update(follow_sent[0], lane=ForecastUpdateLane.FORWARD)
    assert calc_calls == 2
    latest = (
        MethodIssueVersion.objects.filter(issue=rp.issue_on(FIRST))
        .order_by("-version_number")
        .first()
    )
    assert latest is not None
    assert latest.version_number == 2
    assert latest.payloads["60"]["intervals"][10]["mean_power_mw"] == pytest.approx(15.0)


def test_two_people_concurrently_never_lose_last_edit(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    server = install_fake_rabbitmq(monkeypatch)
    rp = _seed_plant(monkeypatch, settings, label="imm_two")
    t0 = LIVE_SLOT + timedelta(hours=1)
    start1, _end1 = local_day_bounds(FIRST, ZONE)
    start2 = start1 + 10 * HOUR
    end2 = start1 + 12 * HOUR
    rp.at(t0)

    barrier = threading.Barrier(2)
    errors: list[BaseException] = []

    def writer(s: datetime, e: datetime, mw: float) -> None:
        try:
            barrier.wait(timeout=5)
            save_incident(
                WorkspaceMember(rp.system.member),
                rp.system.tenant.pk,
                rp.system.region.pk,
                rp.plant.pk,
                kind="grid",
                title=f"Loss {mw}",
                notes="",
                starts_at=s,
                ends_at=e,
                effect="reduced_capacity",
                stations_out=[],
                available_dc_mw=mw,
            )
        except BaseException as exc:
            errors.append(exc)
        finally:
            connections.close_all()

    t_a = threading.Thread(target=writer, args=(start1 + 8 * HOUR, start1 + 10 * HOUR, 60.0))
    t_b = threading.Thread(target=writer, args=(start2, end2, 40.0))
    t_a.start()
    t_b.start()
    t_a.join(timeout=15)
    t_b.join(timeout=15)
    assert not t_a.is_alive()
    assert not t_b.is_alive()
    assert errors == []

    # Drain any dispatched forward updates; the committed version must reflect BOTH outages.
    sent = _pop_method_state_ids(server)
    assert len(sent) == 1
    deliver_forecast_update(sent[0], lane=ForecastUpdateLane.FORWARD)
    for follow_id in _pop_method_state_ids(server):
        deliver_forecast_update(follow_id, lane=ForecastUpdateLane.FORWARD)

    latest = (
        MethodIssueVersion.objects.filter(issue=rp.issue_on(FIRST))
        .order_by("-version_number")
        .first()
    )
    assert latest is not None
    assert len(latest.incident_revision_ids) == 2


def test_entry_while_morning_issue_is_running_wakes_immediately_on_morning_commit(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    server = install_fake_rabbitmq(monkeypatch)
    rp = _seed_plant(monkeypatch, settings, label="imm_morning_race", with_morning=False)
    job = pending_slot(rp.plant, LIVE_SLOT)
    start, end = local_day_bounds(FIRST, ZONE)
    entered = False

    def method_with_concurrent_entry(inputs: MethodInput) -> MethodOutput:
        nonlocal entered
        output = _dc_scaled_method(inputs)
        if not entered:
            entered = True
            rp.outage(
                start,
                end,
                recorded_at=LIVE_SLOT + timedelta(minutes=1),
                effect="reduced_capacity",
                panels_mw=44.0,
            )
        return output

    rp.issue_with(method_with_concurrent_entry)
    rp.at(LIVE_SLOT + timedelta(minutes=1))
    deliver_method_issue(job.pk)

    # Morning commit behind the concurrent outage immediately assessed and sent the forward update.
    sent = _pop_method_state_ids(server)
    assert len(sent) == 1
    deliver_forecast_update(sent[0], lane=ForecastUpdateLane.FORWARD)
    ver = MethodIssueVersion.objects.filter(issue=rp.issue_on(FIRST)).get()
    assert ver.payloads["60"]["intervals"][10]["mean_power_mw"] == pytest.approx(22.0)


def test_broker_unreachable_at_commit_preserves_write_releases_reservation_and_round_delivers(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    server = install_fake_rabbitmq(monkeypatch)
    server.reachable = False
    rp = _seed_plant(monkeypatch, settings, label="imm_broker_down")
    now = LIVE_SLOT + timedelta(hours=1)
    start, end = local_day_bounds(FIRST, ZONE)

    # Outage save still succeeds even though RabbitMQ is unreachable.
    rp.outage(start, end, recorded_at=now, effect="reduced_capacity", panels_mw=52.0)
    state = ForecastUpdateState.objects.get(plant=rp.plant, call_scope="ahead")
    assert state.status == ForecastUpdateStatus.PENDING
    # Reservation was released on send failure (not held for 5 minutes).
    assert state.dispatched_at is None
    assert _pop_method_state_ids(server) == []

    # Broker recovers -> dispatcher round picks it up immediately.
    server.reachable = True
    broker = StubBroker()
    actors = register_actors(broker)
    assert dispatch_forward_forecast_updates(actors[FORECAST_UPDATE_FORWARD.actor], now=now) == 1
    deliver_forecast_update(state.pk, lane=ForecastUpdateLane.FORWARD)
    assert MethodIssueVersion.objects.filter(issue=rp.issue_on(FIRST)).count() == 1

    # Also prove _send_forward_update clears dispatched_at when actor.send itself raises.
    t2 = now + timedelta(minutes=2)
    rp.outage(start, end, recorded_at=t2, effect="reduced_capacity", panels_mw=48.0)
    state2 = ForecastUpdateState.objects.get(plant=rp.plant, call_scope="ahead")
    ForecastUpdateState.objects.filter(pk=state2.pk).update(dispatched_at=None)
    broken_actor = actors[FORECAST_UPDATE_FORWARD.actor]
    with (
        patch.object(broken_actor, "send", side_effect=OSError("broker_gone")),
        pytest.raises(OSError, match="broker_gone"),
    ):
        dispatch_forward_forecast_updates(broken_actor, now=t2)
    state2.refresh_from_db()
    assert state2.dispatched_at is None


def test_ten_plants_entered_in_a_row_chain_without_waiting_for_round(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    server = install_fake_rabbitmq(monkeypatch)
    plants = [_seed_plant(monkeypatch, settings, label=f"imm_ten_{i}") for i in range(10)]
    now = LIVE_SLOT + timedelta(hours=1)
    start, end = local_day_bounds(FIRST, ZONE)

    for idx, rp in enumerate(plants):
        rp.outage(
            start,
            end,
            recorded_at=now + timedelta(seconds=idx),
            effect="reduced_capacity",
            panels_mw=50.0,
        )

    with CaptureQueriesContext(connection) as queries:
        assert reconcile_forward_plant(plants[0].plant.pk, now)
    assert len(queries) <= 21
    locks = [q["sql"] for q in queries if "FOR UPDATE" in q["sql"]]
    assert ["NOWAIT" in sql for sql in locks] == [False, False, False, True]

    # Single-flight lock: only ONE forward update was published initially.
    queue = _pop_method_state_ids(server)
    assert len(queue) == 1

    processed: list[int] = []
    while queue:
        state_id = queue.pop(0)
        processed.append(state_id)
        deliver_forecast_update(state_id, lane=ForecastUpdateLane.FORWARD)
        queue.extend(_pop_method_state_ids(server))

    assert len(processed) == 10
    assert all(MethodIssueVersion.objects.filter(plant=rp.plant).exists() for rp in plants)


def test_priority_yields_to_due_morning_and_internal_yields_to_refresh_and_holds_background(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    server = install_fake_rabbitmq(monkeypatch)
    mailed = _seed_plant(monkeypatch, settings, label="imm_mailed")
    mail_to(mailed.plant)
    silent = _seed_plant(monkeypatch, settings, label="imm_silent")
    only_pyracast_looks(silent.system)
    internal = _seed_plant(monkeypatch, settings, label="imm_internal")
    internal.system.tenant.is_internal = True
    internal.system.tenant.save(update_fields=("is_internal",))

    now = LIVE_SLOT + timedelta(minutes=20)
    start, end = local_day_bounds(FIRST, ZONE)

    # 1. A waiting SILENT morning job does NOT block or starve a MAILED plant's entry.
    silent_morning = pending_slot(silent.plant, now)
    mailed.outage(start, end, recorded_at=now, effect="reduced_capacity", panels_mw=55.0)
    mailed_state = ForecastUpdateState.objects.get(plant=mailed.plant, call_scope="ahead")
    assert _pop_method_state_ids(server) == [mailed_state.pk]
    assert forward_update_active(now) is True
    assert may_start(now, Resource.COMPUTATION) is False
    assert may_prepare_past(now) is False

    # Even when morning_turns runs a queued morning message, MAILED update leads SILENT morning.
    turns = morning_turns.waiting_turns(now)
    assert turns[0][2] == mailed_state.pk

    # 2. A due MAILED morning job holds the MAILED forward update AND clears dispatched_at on claim.
    mailed_morning = pending_slot(mailed.plant, now)
    assert customer_work_held(now, CustomerRank.MAILED) is True
    assert _claim_state(mailed_state.pk, ForecastUpdateLane.FORWARD) is None
    mailed_state.refresh_from_db()
    assert mailed_state.dispatched_at is None
    mailed_morning.delete()

    # 3. A blocked SILENT band-0 update does not starve an unblocked MAILED update.
    silent.outage(start, end, recorded_at=now, effect="reduced_capacity", panels_mw=55.0)
    _pop_method_state_ids(server)
    ForecastUpdateState.objects.filter(plant=mailed.plant).update(dispatched_at=None)
    ForecastUpdateState.objects.filter(plant=silent.plant).update(dispatched_at=None)
    broker = StubBroker()
    actors = register_actors(broker)
    assert dispatch_forward_forecast_updates(actors[FORECAST_UPDATE_FORWARD.actor], now=now) == 1
    assert (
        ForecastUpdateState.objects.values_list("dispatched_at", flat=True).get(pk=mailed_state.pk)
        is not None
    )

    # Finish mailed & silent forward updates.
    deliver_forecast_update(mailed_state.pk, lane=ForecastUpdateLane.FORWARD)
    silent_morning.delete()
    for state in ForecastUpdateState.objects.filter(
        plant=silent.plant, lane=ForecastUpdateLane.FORWARD
    ):
        deliver_forecast_update(state.pk, lane=ForecastUpdateLane.FORWARD)
    _pop_method_state_ids(server)

    # 4. Internal plant's forward update yields to ANY customer's due refresh across ranks
    # (even when the internal plant has daily mail enabled and the customer is only VISIBLE),
    # whereas a customer's forward update leads refreshes (post ONE_REFERENCE_FROM).
    mail_to(internal.plant)
    visible = _seed_plant(monkeypatch, settings, label="imm_visible_refresh")
    refresh_slot = datetime(2026, 12, 10, 8, 40, tzinfo=UTC)
    refresh_at = refresh_slot + timedelta(minutes=1)
    MethodSlotJob.objects.create(plant=visible.plant, slot_at=refresh_slot, available_at=refresh_at)
    assert customer_work_held(refresh_at, CustomerRank.VISIBLE, is_internal=False) is False
    assert customer_work_held(refresh_at, CustomerRank.MAILED, is_internal=True) is True
    # Seed a forward state on the mailed internal plant; both dispatch and claim must yield.
    internal_state = ForecastUpdateState.objects.create(
        plant=internal.plant,
        reference_at=LIVE_SLOT,
        slot_at=LIVE_SLOT,
        call_scope="ahead",
        lane=ForecastUpdateLane.FORWARD,
        priority_band=0,
        focus_date=FIRST,
        directly_covered=True,
        automatic_candidate=True,
        target_call_fingerprint="a" * 64,
        target_issues=[[internal.issue_on(FIRST).pk, "b" * 64]],
        due_since=refresh_at,
        available_at=refresh_at,
        status=ForecastUpdateStatus.PENDING,
    )
    assert (
        dispatch_forward_forecast_updates(actors[FORECAST_UPDATE_FORWARD.actor], now=refresh_at)
        == 0
    )
    internal.at(refresh_at)
    assert _claim_state(internal_state.pk, ForecastUpdateLane.FORWARD) is None


def test_between_cycles_dispatches_forward_update_once_morning_hold_ends(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    install_fake_rabbitmq(monkeypatch)
    rp = _seed_plant(monkeypatch, settings, label="imm_between")
    now = LIVE_SLOT + timedelta(minutes=15)
    morning_job = pending_slot(rp.plant, now)
    start, end = local_day_bounds(FIRST, ZONE)

    # Entry commits while same-rank morning job is due -> held, dispatched_at is None.
    rp.outage(start, end, recorded_at=now, effect="reduced_capacity", panels_mw=55.0)
    state = ForecastUpdateState.objects.get(plant=rp.plant, call_scope="ahead")
    assert state.dispatched_at is None

    # Morning job finishes -> between-cycles tick immediately dispatches the forward update.
    morning_job.delete()
    broker = StubBroker()
    actors = register_actors(broker)
    monkeypatch.setattr(dispatcher_mod, "publish_outbound_mail", lambda _actor: 0)
    monkeypatch.setattr(dispatcher_mod, "publish_outreach_mail", lambda _actor: 0)
    monkeypatch.setattr(dispatcher_mod, "reconcile_pending_proposals", lambda _now: None)
    monkeypatch.setattr(dispatcher_mod, "reconcile_production", lambda: None)
    monkeypatch.setattr(dispatcher_mod, "_publish_market_turn", lambda _actors: None)
    dispatcher_mod._publish_between_cycles(actors, BackgroundRefill({}))
    state.refresh_from_db()
    assert state.dispatched_at is not None


def test_immediate_update_never_sends_update_mail_earlier_or_twice(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    from django.core import mail

    from pyracast.notifications.jobs import process_notification
    from pyracast.notifications.operations import configure_reminders
    from pyracast.regions.models import Region
    from tests.support.notifications import member_set

    server = install_fake_rabbitmq(monkeypatch)
    rp = _seed_plant(monkeypatch, settings, label="imm_mail")
    Region.objects.filter(pk=rp.system.region.pk).update(approved_at=LIVE_SLOT - 2 * DAY)
    rp.system.region.refresh_from_db()
    schedule = configure_reminders(
        WorkspaceMember(rp.system.member),
        rp.system.tenant.pk,
        rp.system.region.pk,
        expected_member_set=member_set(rp.system.tenant.pk),
        enabled=True,
        language="en",
        updates=ForecastUpdates.DAY,
        recipients=["trader@example.com"],
        now=LIVE_SLOT,
    )

    regular_at = regular_slot(LIVE_SLOT.date(), ZONE, DEFAULT_SEND_TIME)
    rp.at(regular_at)
    (regular_id,) = enqueue_due(regular_at)
    assert process_notification(regular_id, regular_at)
    assert len(mail.outbox) == 1

    morning_issue = rp.issue_on(FIRST)
    # Person enters a large partial outage; fast path commits MethodIssueVersion at once.
    edit_at = regular_at + timedelta(minutes=20)
    start, end = local_day_bounds(FIRST, ZONE)
    rp.outage(start, end, recorded_at=edit_at, effect="reduced_capacity", panels_mw=40.0)
    sent_ids = _pop_method_state_ids(server)
    assert len(sent_ids) == 1
    rp.at(edit_at + timedelta(seconds=10))
    deliver_forecast_update(sent_ids[0], lane=ForecastUpdateLane.FORWARD)
    assert MethodIssueVersion.objects.filter(issue=morning_issue).count() == 1

    # 1 minute after edit (inside 15-min QUIET_PERIOD): update mail waits for edit_at + QUIET_PERIOD
    # and must NOT send early.
    early = edit_at + timedelta(minutes=1)
    rp.at(early)
    enqueue_due(early)
    pending_update = NotificationDelivery.objects.filter(schedule=schedule, gate="sale").get()
    assert pending_update.available_at == edit_at + QUIET_PERIOD
    assert not process_notification(pending_update.pk, early)
    assert len(mail.outbox) == 1

    # Once QUIET_PERIOD elapses, exactly ONE update mail sends (30s round never triggers a second).
    due_at = edit_at + QUIET_PERIOD
    rp.at(due_at)
    assert process_notification(pending_update.pk, due_at)
    assert len(mail.outbox) == 2

    reconcile_forecast_updates(due_at + timedelta(seconds=30))
    rp.at(due_at + timedelta(minutes=1))
    enqueue_due(due_at + timedelta(minutes=1))
    assert list(
        NotificationDelivery.objects.filter(schedule=schedule)
        .order_by("pk")
        .values_list("gate", "status")
    ) == [("", "sent"), ("sale", "sent")]
    assert len(mail.outbox) == 2


def test_reconcile_forward_plant_edge_branches_and_deploy_recovery(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    install_fake_rabbitmq(monkeypatch)
    rp = _seed_plant(monkeypatch, settings, label="imm_edges")
    now = LIVE_SLOT + timedelta(hours=1)
    start, end = local_day_bounds(FIRST, ZONE)

    from django.db import OperationalError

    # Ineligible plant / non-dirty plant / lock contention / OperationalError / unexpected error
    # all degrade safely.
    assert reconcile_forward_plant(999_999_999, now) is False
    assert reconcile_forward_plant(rp.plant.pk, now) is False
    Plant.objects.filter(pk=rp.plant.pk).update(forecast_updates_dirty_since=now)
    with patch.object(reconcile_mod, "lock_plant_for_forecast", return_value=None):
        assert reconcile_forward_plant(rp.plant.pk, now) is False
    with patch.object(reconcile_mod, "assess_plant_calls", side_effect=OperationalError("busy")):
        assert reconcile_forward_plant(rp.plant.pk, now) is False
    with patch.object(reconcile_mod, "assess_plant_calls", side_effect=RuntimeError("boom")):
        wake_forward_forecast_updates(rp.plant.pk)

    # Empty broker URL skips broker without error.
    settings.DEBUG = False
    settings.PYRACAST_RABBITMQ_URL = ""
    assert publish_forward_forecast_updates(now) == 0

    # Deploy between commit and calculation: state survives in DB and round delivers after restart.
    rp.outage(start, end, recorded_at=now, effect="reduced_capacity", panels_mw=50.0)
    state = ForecastUpdateState.objects.get(plant=rp.plant, call_scope="ahead")
    # Simulate old worker gone and broker restarted with empty queue + expired reservation.
    ForecastUpdateState.objects.filter(pk=state.pk).update(
        dispatched_at=now - timedelta(minutes=10)
    )
    fresh_broker = StubBroker()
    fresh_actors = register_actors(fresh_broker)
    assert (
        dispatch_forward_forecast_updates(
            fresh_actors[FORECAST_UPDATE_FORWARD.actor], now=now + timedelta(minutes=1)
        )
        == 1
    )
    deliver_forecast_update(state.pk, lane=ForecastUpdateLane.FORWARD)
    assert MethodIssueVersion.objects.filter(issue=rp.issue_on(FIRST)).count() == 1

    # If a cancel's fast reconcile misses on lock contention, the worker clears the obsolete state
    # before calculating (due is None path).
    t2 = now + timedelta(minutes=5)
    loss2 = rp.outage(start, end, recorded_at=t2, effect="reduced_capacity", panels_mw=40.0)
    obsolete = ForecastUpdateState.objects.get(plant=rp.plant, call_scope="ahead")
    with patch.object(reconcile_mod, "lock_plant_for_forecast", return_value=None):
        rp.cancel(loss2, t2 + timedelta(seconds=5))
    Plant.objects.filter(pk=rp.plant.pk).update(forecast_updates_dirty_since=None)
    deliver_forecast_update(obsolete.pk, lane=ForecastUpdateLane.FORWARD)
    assert not ForecastUpdateState.objects.filter(pk=obsolete.pk).exists()
    assert MethodIssueVersion.objects.filter(issue=rp.issue_on(FIRST)).count() == 1


def test_consumed_message_during_second_edit_lock_never_stalls_forward_dispatch(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    server = install_fake_rabbitmq(monkeypatch)
    rp = _seed_plant(monkeypatch, settings, label="imm_lock_consume")
    now = LIVE_SLOT + HOUR
    start, end = local_day_bounds(FIRST, ZONE)
    inc = rp.outage(start, end, recorded_at=now, effect="reduced_capacity", panels_mw=75.0)
    state = ForecastUpdateState.objects.get(plant=rp.plant, call_scope="ahead")

    rp.at(now + timedelta(seconds=5))
    inc.refresh_from_db()
    with _consume_during_apply(server) as consumed:
        save_incident(
            WorkspaceMember(rp.system.member),
            rp.system.tenant.pk,
            rp.system.region.pk,
            rp.plant.pk,
            incident_id=inc.pk,
            expected_revision=inc.revision,
            kind="grid",
            title="Export restricted",
            notes="",
            starts_at=start,
            ends_at=end,
            effect="reduced_capacity",
            stations_out=[],
            available_dc_mw=55.0,
        )
    assert consumed == [state.pk]
    assert _pop_method_state_ids(server) == [state.pk]
    deliver_forecast_update(state.pk, lane=ForecastUpdateLane.FORWARD)
    assert MethodIssueVersion.objects.filter(issue=rp.issue_on(FIRST)).count() == 1


def test_table_lock_during_publish_never_fails_committed_edit(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    import psycopg

    install_fake_rabbitmq(monkeypatch)
    rp = _seed_plant(monkeypatch, settings, label="imm_table_lock")
    t0 = LIVE_SLOT + timedelta(hours=1)
    start, end = local_day_bounds(FIRST, ZONE)
    params = connection.get_connection_params()

    original_publish = bg_mod.publish_forward_forecast_updates

    def publish_under_table_lock(now: datetime | None = None) -> int:
        with psycopg.connect(**params, autocommit=False) as blocker:
            with blocker.cursor() as cur:
                cur.execute("LOCK TABLE plants_forecastupdatestate IN ACCESS EXCLUSIVE MODE")
            with connection.cursor() as main_cur:
                main_cur.execute("SET lock_timeout = '50ms'")
            try:
                return original_publish(now)
            finally:
                with connection.cursor() as main_cur:
                    main_cur.execute("SET lock_timeout = '0'")
                blocker.rollback()

    monkeypatch.setattr(bg_mod, "publish_forward_forecast_updates", publish_under_table_lock)

    # Save must succeed without raising OperationalError despite table lock during publish probes.
    inc = rp.outage(start, end, recorded_at=t0, effect="reduced_capacity", panels_mw=60.0)
    assert inc.pk is not None
    state = ForecastUpdateState.objects.get(plant=rp.plant, call_scope="ahead")
    assert state.dispatched_at is None

    # Once the lock is gone, the dispatcher round delivers normally.
    broker = StubBroker()
    actors = register_actors(broker)
    assert (
        dispatch_forward_forecast_updates(
            actors[FORECAST_UPDATE_FORWARD.actor], now=t0 + timedelta(seconds=30)
        )
        == 1
    )


def test_withdrawing_outage_during_calculation_defers_instead_of_looping(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    from pyracast.background.deadlines import DISPATCH_POLL_SECONDS
    from pyracast.method_forecasts import issue as issue_mod

    server = install_fake_rabbitmq(monkeypatch)
    rp = _seed_plant(monkeypatch, settings, label="imm_withdraw_loop")
    t1 = LIVE_SLOT + timedelta(hours=1)
    start, end = local_day_bounds(FIRST, ZONE)
    loss = rp.outage(start, end, recorded_at=t1, effect="reduced_capacity", panels_mw=55.0)
    sent = _pop_method_state_ids(server)
    assert len(sent) == 1
    state_id = sent[0]

    t2 = t1 + timedelta(seconds=10)
    real_forecast = issue_mod.forecast

    def cancel_during_fit(*args: object, **kwargs: object) -> object:
        result = real_forecast(*args, **kwargs)  # type: ignore[arg-type]
        rp.cancel(loss, t2)
        return result

    with monkeypatch.context() as mp:
        mp.setattr(issue_mod, "forecast", cancel_during_fit)
        deliver_forecast_update(state_id, lane=ForecastUpdateLane.FORWARD)

    # Must commit nothing AND publish ZERO follow-up messages (no immediate retry loop!).
    assert not MethodIssueVersion.objects.filter(plant=rp.plant).exists()
    assert _pop_method_state_ids(server) == []
    state = ForecastUpdateState.objects.get(pk=state_id)
    assert state.status == ForecastUpdateStatus.PENDING
    assert state.attempts == 0
    assert state.available_at >= t2 + timedelta(seconds=DISPATCH_POLL_SECONDS)

    # A new edit before the sweep still resets available_at and dispatches immediately.
    t3 = t2 + timedelta(seconds=5)
    rp.outage(start, end, recorded_at=t3, effect="reduced_capacity", panels_mw=45.0)
    resumed = _pop_method_state_ids(server)
    assert resumed == [state_id]
    deliver_forecast_update(resumed[0], lane=ForecastUpdateLane.FORWARD)
    assert MethodIssueVersion.objects.filter(issue=rp.issue_on(FIRST)).count() == 1


def test_multi_period_submission_and_partial_return_wake_once(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    from uuid import uuid4

    from pyracast.incidents.operations import create_incidents, return_stations
    from tests.support.method_issues import count_stations

    install_fake_rabbitmq(monkeypatch)
    rp = _seed_plant(monkeypatch, settings, label="imm_multiperiod")
    t0 = LIVE_SLOT + timedelta(hours=1)
    rp.at(t0)

    # 12 periods in one submission -> exactly 1 wake (1 reconcile + 1 broker publish).
    day_start, _ = local_day_bounds(FIRST, ZONE)
    periods = [(day_start + idx * HOUR, day_start + (idx + 1) * HOUR) for idx in range(6, 18)]
    idem_key = uuid4()
    reconcile_calls = 0
    original_reconcile = reconcile_forward_plant

    def count_reconcile(plant_id: int) -> bool:
        nonlocal reconcile_calls
        reconcile_calls += 1
        return original_reconcile(plant_id)

    monkeypatch.setattr(bg_mod, "reconcile_forward_plant", count_reconcile)
    rows = create_incidents(
        WorkspaceMember(rp.system.member),
        rp.system.tenant.pk,
        rp.system.region.pk,
        rp.plant.pk,
        periods=periods,
        idempotency_key=idem_key,
        kind="grid",
        title="Scheduled hours",
        notes="",
        effect="reduced_capacity",
        stations_out=[],
        available_dc_mw=60.0,
    )
    assert len(rows) == 12
    assert reconcile_calls == 1

    # Idempotent replay of the same key triggers zero additional wakes.
    replayed = create_incidents(
        WorkspaceMember(rp.system.member),
        rp.system.tenant.pk,
        rp.system.region.pk,
        rp.plant.pk,
        periods=periods,
        idempotency_key=idem_key,
        kind="grid",
        title="Scheduled hours",
        notes="",
        effect="reduced_capacity",
        stations_out=[],
        available_dc_mw=60.0,
    )
    assert len(replayed) == 12
    assert reconcile_calls == 1

    # Partial station return writes 2 revisions in one transaction -> still wakes only ONCE.
    t1 = t0 + timedelta(minutes=5)
    rp.at(t1)
    count_stations(rp.plant, rp.system.member, t1, count=4)
    open_partial = save_incident(
        WorkspaceMember(rp.system.member),
        rp.system.tenant.pk,
        rp.system.region.pk,
        rp.plant.pk,
        kind="inverter",
        title="Stations out",
        notes="",
        starts_at=t1 - timedelta(hours=1),
        ends_at=None,
        effect="stations_out",
        stations_out=[1, 2],
        available_dc_mw=None,
    )
    reconcile_calls = 0
    return_stations(
        WorkspaceMember(rp.system.member),
        rp.system.tenant.pk,
        rp.system.region.pk,
        rp.plant.pk,
        incident_id=open_partial.pk,
        expected_revision=open_partial.revision,
        stations_back=[1],
        ends_at=t1,
    )
    assert reconcile_calls == 1


def _lock_limit() -> int:
    with connection.cursor() as cursor:
        cursor.execute("SELECT setting::int FROM pg_settings WHERE name = 'lock_timeout'")
        return int(cursor.fetchone()[0])


@pytest.mark.usefixtures("real_lock_budget")
@pytest.mark.parametrize(("assessment", "retry_limits"), [(0.0, [187, 125]), (1.8125, [125, 62])])
def test_reconcile_forward_plant_stops_retrying_after_two_stale_observations(
    monkeypatch: pytest.MonkeyPatch,
    settings: LazySettings,
    assessment: float,
    retry_limits: list[int],
) -> None:
    install_fake_rabbitmq(monkeypatch)
    rp = _seed_plant(monkeypatch, settings, label="imm_stale_cap")
    t0 = LIVE_SLOT + timedelta(hours=1)
    Plant.objects.filter(pk=rp.plant.pk).update(forecast_updates_dirty_since=t0)
    elapsed = 0.0
    limits: list[int] = []
    observations: list[int] = []

    def always_changing(plant: Plant, now: datetime) -> Observation:
        nonlocal elapsed
        observations.append(_lock_limit())
        if len(observations) == 3:
            elapsed += assessment
        return replace(observe(plant, now), dirty=t0 + timedelta(seconds=len(observations)))

    def lock(tenant_id: int, region_id: int, plant_id: int) -> Plant | None:
        nonlocal elapsed
        limits.append(_lock_limit())
        # One sixteenth of a second is exact and tests rounding down to whole milliseconds.
        elapsed += 0.0625
        limits.append(_lock_limit())
        return lock_plant_for_forecast(tenant_id, region_id, plant_id)

    monkeypatch.setattr(reconcile_mod, "time", SimpleNamespace(monotonic=lambda: elapsed))
    monkeypatch.setattr(reconcile_mod, "observe", always_changing)
    monkeypatch.setattr(reconcile_mod, "lock_plant_for_forecast", lock)
    assert reconcile_forward_plant(rp.plant.pk, t0) is False
    assert observations == [1, 1, 1, 1]
    assert limits == [250, 187, *retry_limits]


@pytest.fixture
def real_lock_budget(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(reconcile_mod, "time", time)
    monkeypatch.setattr(reconcile_mod, "RECONCILE_LOCK_MILLISECONDS", RECONCILE_LOCK_MILLISECONDS)
    monkeypatch.setattr(reconcile_mod, "RECONCILE_SECONDS", RECONCILE_SECONDS)


def _blocked_by_this_transaction(waiter: int, task: Future[None]) -> bool:
    holder = _backend_pid()
    limit = time.monotonic() + 10
    while not task.done():
        if _waits_for(holder, waiter):
            return True
        assert time.monotonic() < limit
    return False


@contextmanager
def _committed_edit(rp: ReplayPlant, now: datetime) -> Iterator[Callable[[], None]]:
    committed, resume = threading.Event(), threading.Event()
    writer_pid = 0
    blocked = False
    check = open_stop_runtime.check_changed_plant

    def pause(plant_id: int) -> None:
        nonlocal writer_pid
        writer_pid = _backend_pid()
        committed.set()
        assert resume.wait(timeout=10)
        check(plant_id)

    def write() -> None:
        try:
            start, _ = local_day_bounds(LIVE_SLOT.date(), ZONE)
            rp.outage(start, None, recorded_at=now, effect="reduced_capacity", panels_mw=40.0)
        finally:
            connections.close_all()

    def resume_writer() -> None:
        nonlocal blocked
        resume.set()
        blocked = _blocked_by_this_transaction(writer_pid, writer)

    with ThreadPoolExecutor(1) as pool:
        with patch.object(open_stop_runtime, "check_changed_plant", pause):
            writer = pool.submit(write)
            ready = committed.wait(timeout=10)
        try:
            assert ready
            yield resume_writer
        finally:
            resume.set()
            writer.result(timeout=10)
    assert blocked


def _drain_forward_updates(rp: ReplayPlant, server: FakeRabbitmq) -> None:
    states = list(ForecastUpdateState.objects.filter(plant=rp.plant).order_by("call_scope"))
    assert [(s.call_scope, s.attempts) for s in states] == [("ahead", 0), ("today", 0)]
    with _one_calculation_per_target(rp):
        for state in states:
            assert _pop_method_state_ids(server) == [state.pk]
            deliver_forecast_update(state.pk, lane=ForecastUpdateLane.FORWARD)
            deliver_forecast_update(state.pk, lane=ForecastUpdateLane.FORWARD)
    assert _pop_method_state_ids(server) == []


@contextmanager
def _one_calculation_per_target(rp: ReplayPlant) -> Iterator[None]:
    with patch.object(runtime_mod, "_recalculate", wraps=runtime_mod._recalculate) as calculate:
        yield
    assert [call.args[1].focus_date for call in calculate.call_args_list] == [
        FIRST,
        LIVE_SLOT.date(),
    ]
    revisions = sorted(
        IncidentRevision.objects.filter(incident__plant=rp.plant)
        .order_by("incident_id", "-revision")
        .distinct("incident_id")
        .values_list("pk", flat=True)
    )
    for day in (FIRST, LIVE_SLOT.date()):
        version = MethodIssueVersion.objects.get(issue=rp.issue_on(day))
        assert version.incident_revision_ids == revisions


@pytest.mark.usefixtures("real_lock_budget")
def test_committed_outage_wakes_behind_stop_worker(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    server = install_fake_rabbitmq(monkeypatch)
    rp = _seed_plant(monkeypatch, settings, label="imm_stop_lock")
    now = LIVE_SLOT + HOUR
    with _committed_edit(rp, now) as resume_writer, transaction.atomic():
        open_stop_runtime.check_open_stops(now)
        resume_writer()
    _drain_forward_updates(rp, server)


@contextmanager
def _consume_while_locked(server: FakeRabbitmq) -> Iterator[int]:
    worker_pid: Future[int] = Future()
    (state_id,) = _pop_method_state_ids(server)

    def deliver() -> None:
        try:
            worker_pid.set_result(_backend_pid())
            deliver_forecast_update(state_id, lane=ForecastUpdateLane.FORWARD)
        finally:
            connections.close_all()

    with ThreadPoolExecutor(1) as pool:
        delivery = pool.submit(deliver)
        blocked = _blocked_by_this_transaction(worker_pid.result(timeout=10), delivery)
        yield state_id
        delivery.result(timeout=10)
        assert blocked


@pytest.mark.parametrize("priority", ["morning", "running"])
def test_reserved_delivery_yields_to_work_committed_while_waiting(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings, priority: str
) -> None:
    server = install_fake_rabbitmq(monkeypatch)
    rp = _seed_plant(monkeypatch, settings, label="imm_yield")
    now = LIVE_SLOT + HOUR
    start, _ = local_day_bounds(LIVE_SLOT.date(), ZONE)
    rp.outage(start, None, recorded_at=now, effect="reduced_capacity", panels_mw=60.0)
    with ExitStack() as stack, transaction.atomic():
        assert try_forward_update_lock()
        if priority == "morning":
            pending_slot(rp.plant, now)
        else:
            today = ForecastUpdateState.objects.get(plant=rp.plant, call_scope="today")
            assert _claim_state(today.pk, ForecastUpdateLane.FORWARD) is not None
        consumed = stack.enter_context(_consume_while_locked(server))
    row = ForecastUpdateState.objects.get(pk=consumed)
    assert row.dispatched_at is None
    assert row.attempts == 0
    assert not MethodIssueVersion.objects.filter(plant=rp.plant).exists()
    assert _pop_method_state_ids(server) == []


@pytest.mark.parametrize(("elapsed", "limits"), [(0.125, [125]), (0.250, [])])
def test_consumed_reservation_is_released_when_the_lane_wait_runs_out(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings, elapsed: float, limits: list[int]
) -> None:
    server = install_fake_rabbitmq(monkeypatch)
    rp = _seed_plant(monkeypatch, settings, label="imm_lane_limit")
    now = LIVE_SLOT + HOUR
    start, end = local_day_bounds(FIRST, ZONE)
    rp.outage(start, end, recorded_at=now, effect="reduced_capacity", panels_mw=60.0)
    (state_id,) = _pop_method_state_ids(server)
    clock = SimpleNamespace(monotonic=lambda: 0.0)

    lock_lane = runtime_mod._lock_forward_lane
    observed: list[int] = []

    def try_lane() -> bool:
        clock.monotonic = lambda: elapsed
        return try_forward_update_lock()

    def wait_for_lane() -> bool:
        observed.append(_lock_limit())
        return lock_lane()

    with (
        transaction.atomic(),
        patch.object(runtime_mod, "try_forward_update_lock", try_lane),
        patch.object(runtime_mod, "_lock_forward_lane", wait_for_lane),
        patch.object(runtime_mod, "time", clock),
    ):
        assert try_forward_update_lock()
        committed_elsewhere(
            lambda: deliver_forecast_update(state_id, lane=ForecastUpdateLane.FORWARD)
        )
    assert observed == limits
    row = ForecastUpdateState.objects.get(pk=state_id)
    assert row.dispatched_at is None
    assert row.attempts == 0
    assert publish_forward_forecast_updates(now) == 1
    assert _pop_method_state_ids(server) == [state_id]


@contextmanager
def _consume_during_apply(server: FakeRabbitmq) -> Iterator[list[int]]:
    holder = threading.get_ident()
    apply = reconcile_mod._apply_page
    sent: list[int] = []

    def apply_and_consume(
        plant: Plant, now: datetime, keys: Sequence[CallKey], result: PlantAssessment
    ) -> None:
        apply(plant, now, keys, result)
        if threading.get_ident() == holder:
            sent.append(stack.enter_context(_consume_while_locked(server)))

    with ExitStack() as stack, patch.object(reconcile_mod, "_apply_page", apply_and_consume):
        yield sent
    assert len(sent) == 1


@contextmanager
def _consume_during_dispatch(server: FakeRabbitmq) -> Iterator[list[int]]:
    holder = threading.get_ident()
    both_ready = threading.Barrier(2)
    published = threading.Event()
    sent: list[int] = []
    counts: list[int] = []

    def consume(now: datetime, lane: ForecastUpdateLane) -> QuerySet[ForecastUpdateState]:
        if threading.get_ident() == holder:
            sent.append(stack.enter_context(_consume_while_locked(server)))
        return forecast_updates_in_flight(now, lane)

    def ordered(actor: Actor[[int], None], *, now: datetime | None = None) -> int:
        if published.is_set():
            return dispatch_forward_forecast_updates(actor, now=now)
        both_ready.wait(timeout=10)
        if threading.get_ident() != holder:
            count = dispatch_forward_forecast_updates(actor, now=now)
            counts.append(count)
            published.set()
            return count
        if not published.wait(timeout=10):
            raise TimeoutError("The newer edit did not finish dispatching")
        with patch.object(bg_mod, "forecast_updates_in_flight", consume):
            count = dispatch_forward_forecast_updates(actor, now=now)
        counts.append(count)
        return count

    with ExitStack() as stack, patch.object(bg_mod, "dispatch_forward_forecast_updates", ordered):
        yield sent
    assert counts == [1, 0]
    assert len(sent) == 1


@pytest.mark.usefixtures("real_lock_budget")
@pytest.mark.parametrize("scenario", ["earlier-edit", "sweep", "delivery", "publishers"])
def test_stale_reconcile_releases_the_waiting_edit(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings, scenario: str
) -> None:
    server = install_fake_rabbitmq(monkeypatch)
    rp = _seed_plant(monkeypatch, settings, label="imm_stale_lock")
    now = LIVE_SLOT + HOUR
    start, _ = local_day_bounds(LIVE_SLOT.date(), ZONE)
    sweep = scenario == "sweep"
    holder = threading.get_ident()
    observations: list[Observation] = []
    resume_writer: Callable[[], None]

    def overlap(plant: Plant, moment: datetime) -> Observation:
        nonlocal resume_writer
        seen = observe(plant, moment)
        if threading.get_ident() == holder:
            observations.append(seen)
            if len(observations) == 1:
                resume_writer = stack.enter_context(_committed_edit(rp, now))
            elif len(observations) == 2:
                resume_writer()
            elif len(observations) == 3 and scenario == "delivery":
                # Finish the newer edit's publish before the older edit takes its second lock.
                stack.close()
        return seen

    def first_edit() -> None:
        rp.outage(start, None, recorded_at=now, effect="reduced_capacity", panels_mw=60.0)

    with ExitStack() as stack, patch.object(reconcile_mod, "observe", overlap):
        if sweep:
            with patch.object(bg_mod, "reconcile_forward_plant", return_value=False):
                first_edit()
            assert not reconcile_forecast_updates(now)
        elif scenario in ("delivery", "publishers"):
            consume = _consume_during_apply if scenario == "delivery" else _consume_during_dispatch
            with _one_calculation_per_target(rp):
                with consume(server) as consumed:
                    first_edit()
                assert MethodIssueVersion.objects.filter(issue=rp.issue_on(FIRST)).count() == 1
                today = ForecastUpdateState.objects.get(plant=rp.plant, call_scope="today")
                assert _pop_method_state_ids(server) == [today.pk]
                for state_id in (consumed[0], today.pk, today.pk):
                    deliver_forecast_update(state_id, lane=ForecastUpdateLane.FORWARD)
                assert _pop_method_state_ids(server) == []
        else:
            first_edit()
    assert observations[0] != observations[1]
    assert observations[2:] == ([] if sweep else [observations[1]] * 2)
    assert IncidentRevision.objects.filter(incident__plant=rp.plant).count() == 2
    if scenario in ("earlier-edit", "sweep"):
        _drain_forward_updates(rp, server)


@pytest.mark.usefixtures("real_lock_budget")
@pytest.mark.parametrize("rollback", [False, True], ids=["commit", "rollback"])
def test_meter_changes_the_end_while_the_committed_edit_waits(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings, rollback: bool
) -> None:
    server = install_fake_rabbitmq(monkeypatch)
    rp = _seed_plant(monkeypatch, settings, label="imm_meter_lock", with_morning=False)
    start, _ = local_day_bounds(LIVE_SLOT.date(), ZONE)
    stop = rp.outage(start, None, recorded_at=LIVE_SLOT - HOUR)
    rp.morning()
    now = LIVE_SLOT + 4 * HOUR
    with _committed_edit(rp, now) as resume_writer, transaction.atomic():
        plant = lock_incident_plant(rp.system.tenant.pk, rp.system.region.pk, rp.plant.pk)
        move_end_from_production(plant, stop, start + 10 * HOUR)
        resume_writer()
        transaction.set_rollback(rollback)
    assert stop.revisions.count() == (1 if rollback else 2)
    _drain_forward_updates(rp, server)


@pytest.mark.usefixtures("real_lock_budget")
def test_held_region_releases_the_workspace_and_leaves_the_update_for_the_round(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    server = install_fake_rabbitmq(monkeypatch)
    rp = _seed_plant(monkeypatch, settings, label="imm_held")
    other = sibling_plant(rp.system)
    tenant_id = rp.system.tenant.pk
    now = LIVE_SLOT + HOUR

    def lock_sibling() -> Plant | None:
        return lock_plant_for_forecast(tenant_id, other.region_id, other.pk)

    with transaction.atomic(), _committed_edit(rp, now) as resume_writer:
        lock_incident_plant(tenant_id, rp.system.region.pk, rp.plant.pk)
        resume_writer()
        assert committed_elsewhere(lock_sibling) == other
    rp.plant.refresh_from_db()
    assert rp.plant.forecast_updates_dirty_since == now
    assert not ForecastUpdateState.objects.filter(plant=rp.plant).exists()
    assert _pop_method_state_ids(server) == []
    later = now + timedelta(seconds=30)
    rp.at(later)
    assert reconcile_forecast_updates(later)
    assert publish_forward_forecast_updates(later) == 1
    _drain_forward_updates(rp, server)
