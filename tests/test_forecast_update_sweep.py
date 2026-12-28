from collections.abc import Iterator
from datetime import date, timedelta

import pytest
from django.apps import apps
from django.conf import LazySettings
from django.db import connection
from django.test.utils import CaptureQueriesContext
from dramatiq.brokers.stub import StubBroker

from pyracast.accounts.authorization import Member as WorkspaceMember
from pyracast.forecast_method.contract import Member
from pyracast.incidents.operations import save_incident
from pyracast.local_time import local_day_bounds
from pyracast.orchestration import reconcile
from pyracast.orchestration.dispatcher import dispatch_cycle
from pyracast.orchestration.kinds import register_actors
from pyracast.plants.models import Plant
from tests.support.forecast_replay import (
    FIRST,
    ReplayPlant,
    replay_plant,
    without_reconcile_time_budget,
)
from tests.support.method_issues import LIVE_SLOT, count_stations

HISTORY_DAYS = (date(2026, 11, 25), date(2026, 11, 26), date(2026, 11, 27))

pytestmark = pytest.mark.django_db(transaction=True)


@pytest.fixture(autouse=True)
def _hold_reconcile_time_budget() -> Iterator[None]:
    with without_reconcile_time_budget():
        yield


ZONE = "Europe/Istanbul"


def _setup(monkeypatch: pytest.MonkeyPatch, settings: LazySettings) -> ReplayPlant:
    rp = replay_plant(monkeypatch, settings)
    rp.register()
    count_stations(rp.plant, rp.system.admin, LIVE_SLOT - timedelta(days=5), count=10)
    for day in HISTORY_DAYS:
        rp.meters(day, kind="realtime_generation", value="20")
    rp.named_runs(FIRST, (Member.ICON_GLOBAL, Member.GFS), LIVE_SLOT - timedelta(hours=1))
    rp.named_runs(
        FIRST + timedelta(days=1), (Member.ICON_GLOBAL, Member.GFS), LIVE_SLOT - timedelta(hours=1)
    )
    rp.morning(LIVE_SLOT)
    return rp


def test_six_field_dirty_mark_title_notes_no_op_and_morning_issue_race(
    monkeypatch: pytest.MonkeyPatch,
    settings: LazySettings,
) -> None:
    try:
        state_model = apps.get_model("plants", "ForecastUpdateState")
    except LookupError as error:
        raise AssertionError("ForecastUpdateState model does not exist yet") from error

    rp = _setup(monkeypatch, settings)
    assert hasattr(rp.plant, "forecast_updates_dirty_since")
    rp.plant.refresh_from_db()
    assert rp.plant.forecast_updates_dirty_since is None

    # Save partial outage at 05:35 UTC before next morning issue commits at 05:40 UTC.
    save_at = LIVE_SLOT + timedelta(days=1) - timedelta(minutes=5)
    start, _ = local_day_bounds(FIRST, ZONE)
    inc = rp.outage(start, None, recorded_at=save_at, effect="reduced_capacity", panels_mw=60.0)
    rp.plant.refresh_from_db()
    assert rp.plant.forecast_updates_dirty_since == save_at

    # Morning issue commits at 05:40 UTC before sweep runs!
    next_slot = LIVE_SLOT + timedelta(days=1)
    rp.named_runs(
        FIRST + timedelta(days=2), (Member.ICON_GLOBAL, Member.GFS), next_slot - timedelta(hours=1)
    )
    rp.morning(next_slot)

    # Sweep at 05:43 UTC must still select plant via dirty mark and queue with due_since == save_at.
    sweep_at = next_slot + timedelta(minutes=3)
    rp.at(sweep_at)
    broker = StubBroker()
    actors = register_actors(broker)
    dispatch_cycle(actors, sweep_at)

    rp.plant.refresh_from_db()
    assert rp.plant.forecast_updates_dirty_since is None
    states = list(state_model.objects.filter(plant=rp.plant))
    assert states
    assert any(s.due_since == save_at for s in states)

    # Editing title/notes ONLY must NOT stamp dirty_since.
    notes_at = sweep_at + timedelta(minutes=5)
    rp.at(notes_at)
    save_incident(
        WorkspaceMember(rp.system.member),
        rp.system.tenant.pk,
        rp.system.region.pk,
        rp.plant.pk,
        incident_id=inc.pk,
        expected_revision=inc.revision,
        kind="other",
        title="Edited title only",
        notes="New notes",
        starts_at=start,
        ends_at=None,
        effect="reduced_capacity",
        stations_out=[],
        available_dc_mw=60.0,
    )
    rp.plant.refresh_from_db()
    assert rp.plant.forecast_updates_dirty_since is None

    # Editing available_dc_mw ONLY (one of the two newly widened fields) MUST stamp dirty_since.
    resize_at = notes_at + timedelta(minutes=1)
    rp.at(resize_at)
    inc.refresh_from_db()
    save_incident(
        WorkspaceMember(rp.system.member),
        rp.system.tenant.pk,
        rp.system.region.pk,
        rp.plant.pk,
        incident_id=inc.pk,
        expected_revision=inc.revision,
        kind="other",
        title="Edited title only",
        notes="New notes",
        starts_at=start,
        ends_at=None,
        effect="reduced_capacity",
        stations_out=[],
        available_dc_mw=50.0,
    )
    rp.plant.refresh_from_db()
    assert rp.plant.forecast_updates_dirty_since == resize_at


def test_settled_refused_plant_without_dirty_mark_is_not_selected_or_locked_on_sweep(
    monkeypatch: pytest.MonkeyPatch,
    settings: LazySettings,
) -> None:
    """A plant with only a settled refused row and no dirty mark is never selected
    or locked on a dispatcher cycle; a later record change selects it once."""
    try:
        state_model = apps.get_model("plants", "ForecastUpdateState")
    except LookupError as error:
        raise AssertionError("ForecastUpdateState model does not exist yet") from error

    rp = _setup(monkeypatch, settings)
    now = LIVE_SLOT + timedelta(hours=2)
    rp.at(now)
    state_model.objects.create(
        plant=rp.plant,
        reference_at=LIVE_SLOT,
        slot_at=LIVE_SLOT,
        call_scope="ahead",
        lane="background",
        priority_band=2,
        focus_date=FIRST,
        automatic_candidate=True,
        target_call_fingerprint="a" * 64,
        due_since=now - timedelta(hours=1),
        status="refused",
        last_error="weather_withdrawn",
        available_at=now - timedelta(hours=1),
        settled_at=now - timedelta(hours=1),
    )
    Plant.objects.filter(pk=rp.plant.pk).update(forecast_updates_dirty_since=None)
    # The planner of past days locks any quiet plant for its own work.
    monkeypatch.setattr(reconcile, "reconcile_retrospective", lambda *_args, **_kwargs: None)

    broker = StubBroker()
    actors = register_actors(broker)
    with CaptureQueriesContext(connection) as queries:
        dispatch_cycle(actors, now)

    plant_locks = [
        q["sql"] for q in queries if 'FROM "plants_plant"' in q["sql"] and "FOR UPDATE" in q["sql"]
    ]
    assert not plant_locks, f"Settled refused plant should not be locked: {plant_locks}"


def test_reconcile_reclaims_expired_lease_updates_running_and_clears_reverted_work(
    monkeypatch: pytest.MonkeyPatch,
    settings: LazySettings,
) -> None:
    from uuid import uuid4

    from django.utils import translation

    from pyracast.method_forecasts.forecast_update_reconcile import (
        forecast_update_summary,
        reconcile_forecast_updates,
    )
    from pyracast.plants.models import ForecastUpdateState, ForecastUpdateStatus
    from pyracast.platform_admin.operations_page import _forecast_updates_panel

    rp = _setup(monkeypatch, settings)
    save_at = LIVE_SLOT + timedelta(hours=1)
    start, _ = local_day_bounds(LIVE_SLOT.date(), ZONE)
    inc = rp.outage(start, None, recorded_at=save_at, effect="reduced_capacity", panels_mw=60.0)
    # Model a dirty plant before any state row exists (e.g., meter-driven or lock-contended wake).
    ForecastUpdateState.objects.filter(plant=rp.plant).delete()

    # Dirty plant before sweep shows up as oldest_due with lane=="sweep" and localized label.
    summary_dirty = forecast_update_summary(save_at + timedelta(minutes=1))
    assert summary_dirty["oldest_due"] is not None
    assert summary_dirty["oldest_due"]["lane"] == "sweep"
    with translation.override("tr"):
        panel_tr = _forecast_updates_panel(save_at + timedelta(minutes=1))
        assert panel_tr["oldest_due"]["lane_label"] == "Tarama bekliyor"

    # Sweep creates state row.
    sweep_at = save_at + timedelta(minutes=1)
    rp.at(sweep_at)
    assert reconcile_forecast_updates(sweep_at) is True
    state = ForecastUpdateState.objects.get(plant=rp.plant, call_scope="ahead")
    fp1 = state.target_call_fingerprint

    # Simulate an active RUNNING lease while an outage edit arrives -> target fingerprint updates.
    ForecastUpdateState.objects.filter(pk=state.pk).update(
        status=ForecastUpdateStatus.RUNNING,
        lease_token=uuid4(),
        lease_expires_at=sweep_at + timedelta(minutes=5),
    )
    edit_at = sweep_at + timedelta(minutes=1)
    rp.at(edit_at)
    inc.refresh_from_db()
    save_incident(
        WorkspaceMember(rp.system.member),
        rp.system.tenant.pk,
        rp.system.region.pk,
        rp.plant.pk,
        incident_id=inc.pk,
        expected_revision=inc.revision,
        kind="grid",
        title="Tighter loss",
        notes="",
        starts_at=start,
        ends_at=None,
        effect="reduced_capacity",
        stations_out=[],
        available_dc_mw=40.0,
    )
    assert reconcile_forecast_updates(edit_at + timedelta(seconds=10)) is True
    state.refresh_from_db()
    assert state.status == ForecastUpdateStatus.RUNNING
    assert state.target_call_fingerprint != fp1

    # Once lease expires, sweep reclaims it back to PENDING.
    expired_at = sweep_at + timedelta(minutes=6)
    rp.at(expired_at)
    assert reconcile_forecast_updates(expired_at) is True
    state.refresh_from_db()
    assert state.status == ForecastUpdateStatus.PENDING
    assert state.lease_token is None

    # Cancelling the outage reverts back to the issued state and sweep removes the stale state row.
    cancel_at = expired_at + timedelta(minutes=1)
    inc.refresh_from_db()
    rp.cancel(inc, cancel_at)
    rp.at(cancel_at + timedelta(seconds=10))
    assert reconcile_forecast_updates(cancel_at + timedelta(seconds=10)) is True
    assert not ForecastUpdateState.objects.filter(pk=state.pk).exists()


def test_malformed_recorded_evidence_is_isolated_at_call_boundary(
    monkeypatch: pytest.MonkeyPatch,
    settings: LazySettings,
) -> None:
    from django.test import Client

    from pyracast.method_forecasts.forecast_update_reconcile import reconcile_forecast_updates
    from pyracast.plants.models import (
        ForecastUpdateRefusalReason,
        ForecastUpdateState,
        ForecastUpdateStatus,
        MethodIssue,
        MethodIssueRefusal,
    )
    from tests.support.forecast_replay import rewrite, without

    rp1 = _setup(monkeypatch, settings)
    # Issue a second morning slot on plant 1 whose recorded manifest lacks "site" and read pins.
    second_slot = LIVE_SLOT + timedelta(days=1)
    rp1.named_runs(
        FIRST + timedelta(days=2),
        (Member.ICON_GLOBAL, Member.GFS),
        second_slot - timedelta(hours=1),
    )
    rp1.morning(second_slot)
    malformed_issues = list(
        MethodIssue.objects.filter(
            plant=rp1.plant, slot_at=second_slot, target_date__gt=second_slot.date()
        ).order_by("pk")
    )
    assert malformed_issues
    for row in malformed_issues:
        rewrite(
            row,
            inputs=without(dict(row.inputs), "site", "incident_revision_ids", "facts_sha256"),
        )
    valid_issues = list(
        MethodIssue.objects.filter(plant=rp1.plant)
        .exclude(pk__in=[row.pk for row in malformed_issues])
        .order_by("pk")
    )
    assert valid_issues

    # Second dirty plant with a valid live call that must still be reconciled.
    rp2 = replay_plant(monkeypatch, settings, label="second")
    rp2.register()
    count_stations(rp2.plant, rp2.system.admin, LIVE_SLOT - timedelta(days=5), count=10)
    for day in HISTORY_DAYS:
        rp2.meters(day, kind="realtime_generation", value="20")
    rp2.morning(LIVE_SLOT)

    # Dirty both plants with a partial outage.
    save_at = second_slot + timedelta(hours=1)
    start, _ = local_day_bounds(FIRST, ZONE)
    rp1.outage(start, None, recorded_at=save_at, effect="reduced_capacity", panels_mw=60.0)
    rp2.outage(start, None, recorded_at=save_at, effect="reduced_capacity", panels_mw=60.0)

    # Before reconciliation, customer reads on plant 1 must never 500 for either day.
    read_at = save_at + timedelta(seconds=5)
    rp1.at(read_at)
    client = Client()
    client.force_login(rp1.system.member)
    base = (
        f"/api/tenants/{rp1.system.tenant.pk}/regions/{rp1.system.region.pk}"
        f"/plants/{rp1.plant.pk}/forecast/"
    )
    valid_resp = client.get(base, {"date": FIRST.isoformat()})
    assert valid_resp.status_code == 200, valid_resp.content
    assert valid_resp.json()["forecast_update"]["state"] == "updating"

    malformed_day = (FIRST + timedelta(days=2)).isoformat()
    malformed_resp = client.get(base, {"date": malformed_day})
    assert malformed_resp.status_code == 200, malformed_resp.content

    # Reconciliation isolates only the malformed call and continues to plant 2.
    sweep_at = save_at + timedelta(minutes=1)
    rp1.at(sweep_at)
    assert reconcile_forecast_updates(sweep_at) is True

    rp1.plant.refresh_from_db()
    rp2.plant.refresh_from_db()
    assert rp1.plant.forecast_updates_dirty_since is None
    assert rp2.plant.forecast_updates_dirty_since is None

    p1_valid_states = list(ForecastUpdateState.objects.filter(plant=rp1.plant, slot_at=LIVE_SLOT))
    assert p1_valid_states
    assert all(s.status == ForecastUpdateStatus.PENDING for s in p1_valid_states)

    p1_malformed_states = list(
        ForecastUpdateState.objects.filter(plant=rp1.plant, slot_at=second_slot, call_scope="ahead")
    )
    assert len(p1_malformed_states) == 1
    assert p1_malformed_states[0].status == ForecastUpdateStatus.REFUSED
    assert p1_malformed_states[0].last_error == ForecastUpdateRefusalReason.INPUTS_MISMATCHED
    p1_second_today = ForecastUpdateState.objects.get(
        plant=rp1.plant, slot_at=second_slot, call_scope="today"
    )
    assert p1_second_today.status == ForecastUpdateStatus.PENDING

    refused_issue_ids = set(
        MethodIssueRefusal.objects.filter(
            plant=rp1.plant, reason=ForecastUpdateRefusalReason.INPUTS_MISMATCHED
        ).values_list("issue_id", flat=True)
    )
    assert refused_issue_ids == {row.pk for row in malformed_issues}

    p2_states = list(ForecastUpdateState.objects.filter(plant=rp2.plant))
    assert p2_states
    assert all(s.status == ForecastUpdateStatus.PENDING for s in p2_states)

    # After reconciliation, both customer reads still answer and the malformed day shows failed.
    assert client.get(base, {"date": FIRST.isoformat()}).status_code == 200
    after_malformed = client.get(base, {"date": malformed_day})
    assert after_malformed.status_code == 200, after_malformed.content
    assert after_malformed.json()["forecast_update"]["state"] == "failed"
