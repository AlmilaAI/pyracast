from collections.abc import Iterator
from copy import deepcopy
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import patch
from uuid import uuid4
from zoneinfo import ZoneInfo

import pytest
from django.conf import LazySettings
from django.contrib.admin.sites import AdminSite
from django.db import OperationalError, transaction
from django.test import RequestFactory
from django.utils import timezone
from dramatiq.brokers.stub import StubBroker

from pyracast.accounts.authorization import Member as WorkspaceMember
from pyracast.change_requests.operations import approve_request, submit_incident
from pyracast.change_requests.queries import request_detail
from pyracast.errors import DomainError, ErrorCode
from pyracast.forecast_method.contract import (
    DayDiagnostics,
    DayForecast,
    HourForecast,
    Member,
    MethodInput,
    MethodOutput,
)
from pyracast.hosted_weather.models import HostedRun, HostedRunWithdrawal, WeatherFeed
from pyracast.incidents.candidates import review_candidate
from pyracast.incidents.evidence import IncidentEvidence
from pyracast.incidents.models import OutageEffect, PlantIncident
from pyracast.incidents.operations import save_incident
from pyracast.local_time import local_day_bounds
from pyracast.method_forecasts import forecast_update_runtime as runtime_mod
from pyracast.method_forecasts import issue as issue_mod
from pyracast.method_forecasts.background_admission import (
    BackgroundKind,
    CycleAdmission,
    Resource,
    may_claim_background,
    ready_forecast_updates,
)
from pyracast.method_forecasts.background_candidates import (
    ranked_background_candidates,
)
from pyracast.method_forecasts.calculation import Calculation
from pyracast.method_forecasts.capacity_save import save_capacity
from pyracast.method_forecasts.forecast_update_impact import (
    incident_forecast_impact,
    incident_impact_for_write,
)
from pyracast.method_forecasts.forecast_update_reconcile import (
    _reconcile_one_plant,
    forecast_update_summary,
    reconcile_forecast_updates,
)
from pyracast.method_forecasts.forecast_update_runtime import (
    _claim_state,
    _clear_state,
    _locked_claimed_state,
    _record_refusal,
    _record_transient_failure,
    deliver_forecast_update,
)
from pyracast.method_forecasts.forecast_update_scope import (
    _capacity_introducing_time,
    _incident_introducing_time,
    _overlaps,
    _recorded_target_days,
    _series_changed_spans,
    _snapshot_forecast_fields,
    _validate_call_evidence,
    assess_plant_calls,
    assess_single_call,
    call_facts,
    call_key_for_issue,
    change_introducing_time,
    clipped_series,
    due_call_keys,
    effective_facts_series,
    eligible_call_issues,
    eligible_live_issues,
    exclusion_changed_spans,
    merge_time_spans,
)
from pyracast.method_forecasts.inputs import (
    Prepared,
    has_complete_pre_exclusion_meter_pin,
    recorded_call,
)
from pyracast.method_forecasts.runtime import deliver_method_issue
from pyracast.orchestration import background as bg_mod
from pyracast.orchestration.kinds import (
    FORECAST_UPDATE,
    FORECAST_UPDATE_FORWARD,
    register_actors,
)
from pyracast.plants.capacity import (
    CapacityStation,
    Correct,
    Row,
    capacity_rows,
    latest_capacity,
)
from pyracast.plants.comparison_figure import comparison_figure, issued_hourly_forecast
from pyracast.plants.day_reason import DayReason
from pyracast.plants.issue_choice import (
    chosen_days,
    scored_day_actuals,
)
from pyracast.plants.issued_forecasts import _version_rows, issue_options
from pyracast.plants.method_outlook import display_changed
from pyracast.plants.models import (
    ForecastUpdateLane,
    ForecastUpdateRefusalReason,
    ForecastUpdateState,
    ForecastUpdateStatus,
    IssueVersionReason,
    MeasurementBasis,
    MethodIssue,
    MethodIssueOrigin,
    MethodIssueRefusal,
    MethodIssueStatus,
    MethodIssueVersion,
    Plant,
    PlantCapacity,
)
from pyracast.plants.performance import production_comparison
from pyracast.plants.plant_days import _forecast_day
from pyracast.plants.production import NativeProductionDay, NativeSlot
from pyracast.platform_admin.operations_page import operations_context
from pyracast.platform_admin.records import MethodIssueVersionAdmin
from pyracast.regions.models import Region, RegionStatus
from tests.support.forecast_replay import (
    FIRST,
    HOUR,
    ReplayPlant,
    replay_plant,
    rewrite,
    without,
    without_reconcile_time_budget,
)
from tests.support.method_issues import (
    HISTORY_FROM,
    LIVE_SLOT,
    TRACKING_ARRAYS,
    VERSION,
    count_stations,
    pending_slot,
    sample_stages,
)
from tests.support.series_reads import SeriesReads, local_day
from tests.support.series_reads import series_reads_fixture as series_reads_fixture
from tests.support.stop_questions import RUNNING, asked_stop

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
    label: str = "edge",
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


def test_scope_series_helpers_and_ineligible_boundaries(
    monkeypatch: pytest.MonkeyPatch,
    settings: LazySettings,
) -> None:
    rp = _seed_plant(monkeypatch, settings, label="scope_edges")
    rp.morning(LIVE_SLOT)
    issue = rp.issue_on(FIRST)
    key = call_key_for_issue(issue, ZONE)

    # Pure helper boundaries.
    t0 = datetime(2026, 11, 25, 6, 0, tzinfo=UTC)
    t1 = datetime(2026, 11, 25, 8, 0, tzinfo=UTC)
    t2 = datetime(2026, 11, 25, 7, 0, tzinfo=UTC)
    t3 = datetime(2026, 11, 25, 10, 0, tzinfo=UTC)
    t4 = datetime(2026, 11, 25, 12, 0, tzinfo=UTC)
    t5 = datetime(2026, 11, 25, 14, 0, tzinfo=UTC)
    assert merge_time_spans([(t0, t1), (t2, t3), (t4, t5)]) == ((t0, t3), (t4, t5))
    assert exclusion_changed_spans([(t0, t1), (t4, t5)], [(t0, t1)], zone=ZONE) == [
        (date(2026, 11, 25), date(2026, 11, 25))
    ]
    assert clipped_series([(FIRST, 1)], FIRST - timedelta(days=1), FIRST) == []
    assert _series_changed_spans([], [], first_day=FIRST, last_day=FIRST - timedelta(days=1)) == []
    assert _snapshot_forecast_fields("not-a-dict") is None
    assert _incident_introducing_time(999_999_999, LIVE_SLOT, {}) is None

    # _overlaps with inverted range and inconsistent capacity evidence.
    bad_start = datetime(2026, 12, 2, 0, 0, tzinfo=UTC)
    bad_end = datetime(2026, 12, 6, 0, 0, tzinfo=UTC)
    bad_ev = IncidentEvidence(
        incident_id=1,
        revision_id=1,
        revision=1,
        recorded_at=LIVE_SLOT,
        kind="inverter",
        title="x",
        notes="",
        starts_at=bad_start,
        ends_at=bad_end,
        effect=OutageEffect.STATIONS_OUT,
        stations_out=(1,),
        available_dc_mw=None,
        declared_configuration_id=rp.configuration.pk,
        cancelled_at=None,
    )
    assert _overlaps(bad_ev, t1, t0) is False
    cap_bad_rows = (
        Row(1, FIRST + timedelta(days=5), 70, 92, arrays=TRACKING_ARRAYS),
        Row(2, FIRST + timedelta(days=10), 70, 92, arrays=TRACKING_ARRAYS),
        Row(3, FIRST + timedelta(days=15), 80, 100, arrays=TRACKING_ARRAYS),
    )
    with pytest.raises(ValueError, match="station count"):
        effective_facts_series(cap_bad_rows, (bad_ev,), ZONE, MeasurementBasis.NET_EXPORT)

    # _recorded_target_days fallback when target_days missing or incomplete.
    fake_issue = MethodIssue(
        inputs={"target_days": [(FIRST + timedelta(days=5)).isoformat()]},
        target_date=FIRST,
        reference_at=LIVE_SLOT,
    )
    assert _recorded_target_days([fake_issue]) == (FIRST,)
    fake_issue.inputs = {}
    assert _recorded_target_days([fake_issue]) == (FIRST,)
    with pytest.raises(ValueError, match="no rows"):
        effective_facts_series((), (), ZONE, MeasurementBasis.NET_EXPORT)
    with pytest.raises(ValueError, match="no rows"):
        call_facts((), (), ZONE, MeasurementBasis.NET_EXPORT, HISTORY_FROM, FIRST)

    # Clean plant due_call_keys returns empty set without scanning.
    rp.plant.refresh_from_db()
    assert due_call_keys(rp.plant, LIVE_SLOT) == set()

    # Empty & unmatched target_dates in assess_plant_calls.
    assert assess_plant_calls(rp.plant, LIVE_SLOT, target_dates=()).due == ()
    assert (
        assess_plant_calls(rp.plant, LIVE_SLOT, target_dates=(FIRST + timedelta(days=30),)).due
        == ()
    )

    # Missing capacity at early cutoff for assess_single_call, assess_plant_calls, and impact.
    early = HISTORY_FROM - timedelta(days=10)
    early_dt = datetime(early.year, early.month, early.day, tzinfo=UTC)
    assert assess_single_call(rp.plant, key, early_dt) is None
    assert assess_plant_calls(rp.plant, early_dt).due == ()
    dummy_inc = PlantIncident(
        plant=rp.plant,
        declared_configuration_id=rp.configuration.pk,
        kind="other",
        title="t",
        notes="",
        starts_at=t0,
        ends_at=t1,
        effect=OutageEffect.PLANT_STOPPED,
        stations_out=[],
        available_dc_mw=None,
    )
    assert incident_impact_for_write(rp.plant, dummy_inc, early_dt).changed_days == 0
    assert incident_forecast_impact(rp.plant, (), (), early_dt).changed_days == 0
    # Non-overlapping stop on target day exercises _overlay_spans_on_day end <= start skip.
    old_stop = replace(bad_ev, effect=OutageEffect.PLANT_STOPPED, stations_out=())
    assert incident_forecast_impact(rp.plant, (), (old_stop,), LIVE_SLOT).changed_days == 0

    # Ineligible plant boundaries.
    Region.objects.filter(pk=rp.system.region.pk).update(status=RegionStatus.PENDING)
    rp.plant.region.refresh_from_db()
    assert not eligible_live_issues(rp.plant, today=FIRST).exists()
    assert eligible_call_issues(rp.plant, key, today=FIRST) == []
    assert assess_single_call(rp.plant, key, LIVE_SLOT) is None
    assert incident_forecast_impact(rp.plant, (), (), LIVE_SLOT).changed_days == 0


def test_scope_introducing_times_and_malformed_evidence_boundaries(
    monkeypatch: pytest.MonkeyPatch,
    settings: LazySettings,
) -> None:
    rp = _seed_plant(monkeypatch, settings, label="scope_malformed")
    rp.morning(LIVE_SLOT)
    issue = rp.issue_on(FIRST)

    with pytest.raises(TypeError, match="not an object"):
        _validate_call_evidence([MethodIssue(inputs=[])])
    legacy = rp.issue_on(FIRST)
    legacy.inputs.pop("target_days", None)
    assert _validate_call_evidence([legacy])[0].target_days is None

    # Title-only outage edit keeps earlier forecast-affecting introducing time.
    start, _ = local_day_bounds(LIVE_SLOT.date(), ZONE)
    t1 = LIVE_SLOT + timedelta(minutes=30)
    inc = rp.outage(start, None, recorded_at=t1, effect="reduced_capacity", panels_mw=60.0)
    t2 = t1 + timedelta(minutes=10)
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
        title="Renamed only",
        notes="no forecast change",
        starts_at=start,
        ends_at=None,
        effect="reduced_capacity",
        stations_out=[],
        available_dc_mw=60.0,
    )
    assert _incident_introducing_time(inc.pk, t2 + timedelta(minutes=1), {}) == t1

    # Multiple capacity revisions (no-op station count then real MW change then another no-op).
    cap0 = latest_capacity(rp.plant.pk, as_of=t2)
    assert cap0 is not None
    rows0 = capacity_rows(cap0)
    t3 = t2 + timedelta(minutes=5)
    rp.at(t3)
    save_capacity(
        WorkspaceMember(rp.system.member),
        rp.system.tenant.pk,
        rp.system.region.pk,
        rp.plant.pk,
        cap0.revision,
        Correct(replace(rows0[-1], inverter_station_count=12)),
    )
    assert (
        _capacity_introducing_time(
            rp.plant.pk,
            baseline_cap_rev=cap0.revision,
            current_cap_rev=cap0.revision + 1,
            current_incidents=(),
            call_first=HISTORY_FROM,
            last_target_day=FIRST,
            zone=ZONE,
            measurement_basis=MeasurementBasis.NET_EXPORT,
            cutoff=t3 + timedelta(minutes=1),
            cap_history_cache={},
            cap_rows_cache={},
            layouts_cache={},
        )
        is None
    )
    assert (
        _capacity_introducing_time(
            rp.plant.pk,
            baseline_cap_rev=cap0.revision,
            current_cap_rev=cap0.revision + 1,
            current_incidents=(),
            call_first=HISTORY_FROM,
            last_target_day=FIRST,
            zone=ZONE,
            measurement_basis=MeasurementBasis.NET_EXPORT,
            cutoff=t1,  # cutoff before cap0+1 -> history < 2
            cap_history_cache={},
            cap_rows_cache={},
            layouts_cache={},
        )
        is None
    )
    t4 = t3 + timedelta(minutes=5)
    rp.at(t4)
    save_capacity(
        WorkspaceMember(rp.system.member),
        rp.system.tenant.pk,
        rp.system.region.pk,
        rp.plant.pk,
        cap0.revision + 1,
        Correct(replace(rows0[-1], dc_capacity_mw=88.0, inverter_station_count=12)),
    )
    t5 = t4 + timedelta(minutes=5)
    rp.at(t5)
    save_capacity(
        WorkspaceMember(rp.system.member),
        rp.system.tenant.pk,
        rp.system.region.pk,
        rp.plant.pk,
        cap0.revision + 2,
        Correct(replace(rows0[-1], dc_capacity_mw=88.0, inverter_station_count=14)),
    )
    assert (
        _capacity_introducing_time(
            rp.plant.pk,
            baseline_cap_rev=cap0.revision,
            current_cap_rev=cap0.revision + 3,
            current_incidents=(),
            call_first=HISTORY_FROM,
            last_target_day=FIRST + timedelta(days=1),
            zone=ZONE,
            measurement_basis=MeasurementBasis.NET_EXPORT,
            cutoff=t5 + timedelta(minutes=1),
            cap_history_cache={},
            cap_rows_cache={},
            layouts_cache={},
        )
        == t4
    )

    # Naive as_of / meter_known_by, D+2 Band 1 malformed refusal, and repeat refusal retention.
    d2_day = FIRST + timedelta(days=1)
    d2_slot = LIVE_SLOT + timedelta(minutes=15)
    d2_issue = MethodIssue.objects.create(
        plant=rp.plant,
        configuration=issue.configuration,
        capacity=issue.capacity,
        facts=issue.facts,
        version=issue.version,
        slot_at=d2_slot,
        reference_at=d2_slot,
        target_date=d2_day,
        cutoff_at=issue.cutoff_at + timedelta(days=1),
        issued_at=d2_slot,
        mode="paid",
        origin=issue.origin,
        status=issue.status,
        inputs={
            **issue.inputs,
            "target_days": [d2_day.isoformat()],
            "as_of": "2026-11-28T05:40:00",
        },
        diagnostics=issue.diagnostics,
        payloads=issue.payloads,
        outage_scenarios=issue.outage_scenarios,
        steps=issue.steps,
        stages=issue.stages,
    )
    first_assess = assess_plant_calls(rp.plant, t5 + timedelta(minutes=1))
    d2_key = call_key_for_issue(d2_issue, ZONE)
    d2_ref = next(r for r in first_assess.refused if r.call_key == d2_key)
    assert d2_ref.priority_band == 1
    assert d2_ref.lane == ForecastUpdateLane.FORWARD

    # Persist refusal and confirm repeat assessment returns retained_refused & single-call skips.
    MethodIssueRefusal.objects.create(
        issue=d2_issue,
        plant=rp.plant,
        call_fingerprint=d2_ref.target_call_fingerprint,
        day_fingerprint=d2_ref.day_fingerprints[d2_day],
        reason=d2_ref.reason,
        detail=d2_ref.detail,
        recorded_at=t5 + timedelta(minutes=1),
    )
    second_assess = assess_plant_calls(rp.plant, t5 + timedelta(minutes=2))
    assert second_assess.retained_refused[d2_key] == d2_ref.target_call_fingerprint
    assert assess_single_call(rp.plant, d2_key, t5 + timedelta(minutes=2)) is None

    # Naive meter_known_by on a separate issue + malformed baseline pins on version.
    MethodIssueRefusal.objects.filter(issue=d2_issue).delete()
    rewrite(
        d2_issue,
        inputs={
            **issue.inputs,
            "target_days": [d2_day.isoformat()],
            "meter_known_by": "2026-11-28T00:00:00",
        },
    )
    naive_mkb = assess_plant_calls(rp.plant, t5 + timedelta(minutes=3))
    assert any(r.call_key == d2_key for r in naive_mkb.refused)

    # Restore valid inputs on d2_issue and attach a version with a distinct intermediate capacity
    # (not rep.capacity and not current_cap) + bad pin id; assess_single_call populates cache.
    rewrite(d2_issue, inputs={**issue.inputs, "target_days": [d2_day.isoformat()]})
    mid_cap = PlantCapacity.objects.get(plant=rp.plant, revision=cap0.revision + 1)
    bad_ver = MethodIssueVersion.objects.create(
        issue=d2_issue,
        plant=rp.plant,
        capacity=mid_cap,
        version_number=1,
        call_fingerprint="1" * 64,
        day_fingerprint="2" * 64,
        incident_revision_ids=[999_999_999],
        reason=IssueVersionReason.OUTAGE_RECORD,
        calculated_at=t5,
        committed_at=t5,
        inputs=d2_issue.inputs,
        diagnostics=d2_issue.diagnostics,
        payloads=d2_issue.payloads,
        steps=d2_issue.steps,
        stages=d2_issue.stages,
    )
    assert str(bad_ver) == f"Forecast version 1 of issue {d2_issue.pk}"
    bad_pin_assess = assess_single_call(rp.plant, d2_key, t5 + timedelta(minutes=4))
    assert bad_pin_assess is None
    bad_pin_plant = assess_plant_calls(rp.plant, t5 + timedelta(minutes=4))
    assert any(r.call_key == d2_key for r in bad_pin_plant.refused)

    # _target_due_since handles _incident_introducing_time returning None without crashing.
    with patch(
        "pyracast.method_forecasts.forecast_update_scope._incident_introducing_time",
        return_value=None,
    ):
        assert (
            assess_single_call(rp.plant, call_key_for_issue(issue, ZONE), t5 + timedelta(minutes=4))
            is not None
        )

    # Unknown measurement_selection_policy and empty meter window in inputs.py.
    bad_ver.delete()
    bad_policy_issue = rewrite(
        d2_issue, inputs={**d2_issue.inputs, "measurement_selection_policy": "unknown-v99"}
    )
    with pytest.raises(ValueError, match="Unknown measurement selection policy"):
        recorded_call(bad_policy_issue)
    with patch(
        "pyracast.method_forecasts.inputs.recorded_call",
        return_value=SimpleNamespace(
            window=SimpleNamespace(start=LIVE_SLOT, end=LIVE_SLOT, cutoff=LIVE_SLOT)
        ),
    ):
        assert has_complete_pre_exclusion_meter_pin(issue) is True


def test_reconcile_edge_transitions_lock_contention_and_summary(
    monkeypatch: pytest.MonkeyPatch,
    settings: LazySettings,
) -> None:
    rp = _seed_plant(monkeypatch, settings, label="rec_edges")
    rp.morning(LIVE_SLOT)
    issue = rp.issue_on(FIRST)
    key = call_key_for_issue(issue, ZONE)

    # Empty operations panel summary (oldest_due is None).
    rp.at(LIVE_SLOT + timedelta(minutes=5))
    empty_summary = forecast_update_summary(LIVE_SLOT + timedelta(minutes=5))
    assert empty_summary["oldest_due"] is None
    empty_ctx = operations_context()
    assert empty_ctx["forecast_updates"]["oldest_due"] is None

    # Create a pending state, cross local midnight, and re-sweep -> updates lane/band in place.
    t1 = LIVE_SLOT + timedelta(hours=1)
    start, _ = local_day_bounds(LIVE_SLOT.date(), ZONE)
    rp.outage(start, None, recorded_at=t1, effect="reduced_capacity", panels_mw=60.0)
    rp.at(t1 + timedelta(minutes=1))
    reconcile_forecast_updates(t1 + timedelta(minutes=1))
    state = ForecastUpdateState.objects.get(plant=rp.plant, call_scope="ahead")
    assert state.lane == ForecastUpdateLane.FORWARD
    assert f"Forecast update {state.pk}" in str(state)

    # Re-stamp dirty after FIRST+2 so the same call_fingerprint shifts to Band 2 BACKGROUND.
    after_horizon = LIVE_SLOT + timedelta(days=5)
    rp.plant.forecast_updates_dirty_since = after_horizon
    rp.plant.save(update_fields=("forecast_updates_dirty_since",))
    rp.at(after_horizon + timedelta(minutes=1))
    assert reconcile_forecast_updates(after_horizon + timedelta(minutes=1)) is True
    state.refresh_from_db()
    assert state.lane == ForecastUpdateLane.BACKGROUND
    assert state.priority_band == 2

    # Transition existing PENDING state -> REFUSED via malformed inputs, then re-sweep idempotently.
    ahead_issues = list(
        MethodIssue.objects.filter(plant=rp.plant, slot_at=LIVE_SLOT, target_date__gte=FIRST)
    )
    for row in ahead_issues:
        rewrite(row, inputs=without(dict(row.inputs), "site"))
    rp.plant.forecast_updates_dirty_since = after_horizon + timedelta(minutes=2)
    rp.plant.save(update_fields=("forecast_updates_dirty_since",))
    assert reconcile_forecast_updates(after_horizon + timedelta(minutes=3)) is True
    state.refresh_from_db()
    assert state.status == ForecastUpdateStatus.REFUSED
    ref_row = MethodIssueRefusal.objects.filter(issue=issue).first()
    assert ref_row is not None
    assert f"Forecast update refusal {ref_row.pk}" in str(ref_row)

    # Repeat sweep while already REFUSED with same reason (exercises get_or_create created=False
    # and existing REFUSED unchanged continue branch).
    MethodIssueRefusal.objects.filter(issue=ahead_issues[1]).delete()
    rp.plant.forecast_updates_dirty_since = after_horizon + timedelta(minutes=4)
    rp.plant.save(update_fields=("forecast_updates_dirty_since",))
    assert reconcile_forecast_updates(after_horizon + timedelta(minutes=5)) is True

    # OperationalError on nowait=True lock contention returns False without clearing dirty mark.
    rp.plant.forecast_updates_dirty_since = after_horizon + timedelta(minutes=6)
    rp.plant.save(update_fields=("forecast_updates_dirty_since",))
    with patch(
        "pyracast.method_forecasts.forecast_update_reconcile.lock_plant_for_forecast",
        side_effect=OperationalError("could not obtain lock"),
    ):
        assert _reconcile_one_plant(rp.plant, after_horizon + timedelta(minutes=7)) is False

    # Soft-deleted region returns None from lock_plant_for_forecast -> _reconcile_one_plant False.
    with patch(
        "pyracast.method_forecasts.forecast_update_reconcile.lock_plant_for_forecast",
        return_value=None,
    ):
        assert _reconcile_one_plant(rp.plant, after_horizon + timedelta(minutes=7)) is False

    # Unrelated active RUNNING state and settled FAILED state are retained when seen_dirty is None.
    rp.plant.forecast_updates_dirty_since = None
    rp.plant.save(update_fields=("forecast_updates_dirty_since",))
    ForecastUpdateState.objects.filter(plant=rp.plant).delete()
    now = after_horizon + timedelta(minutes=10)
    expired_state = ForecastUpdateState.objects.create(
        plant=rp.plant,
        reference_at=LIVE_SLOT - timedelta(days=1),
        slot_at=LIVE_SLOT - timedelta(days=1),
        call_scope="today",
        lane=ForecastUpdateLane.BACKGROUND,
        priority_band=2,
        focus_date=FIRST - timedelta(days=2),
        target_call_fingerprint="a" * 64,
        due_since=now - timedelta(minutes=20),
        status=ForecastUpdateStatus.RUNNING,
        available_at=now - timedelta(minutes=20),
        lease_token=uuid4(),
        lease_expires_at=now - timedelta(seconds=1),
        attempts=1,
    )
    active_running = ForecastUpdateState.objects.create(
        plant=rp.plant,
        reference_at=LIVE_SLOT - timedelta(days=2),
        slot_at=LIVE_SLOT - timedelta(days=2),
        call_scope="today",
        lane=ForecastUpdateLane.BACKGROUND,
        priority_band=2,
        focus_date=FIRST - timedelta(days=3),
        target_call_fingerprint="b" * 64,
        due_since=now - timedelta(minutes=5),
        status=ForecastUpdateStatus.RUNNING,
        available_at=now - timedelta(minutes=5),
        lease_token=uuid4(),
        lease_expires_at=now + timedelta(minutes=10),
        attempts=1,
    )
    settled_failed = ForecastUpdateState.objects.create(
        plant=rp.plant,
        reference_at=LIVE_SLOT - timedelta(days=3),
        slot_at=LIVE_SLOT - timedelta(days=3),
        call_scope="today",
        lane=ForecastUpdateLane.BACKGROUND,
        priority_band=2,
        focus_date=FIRST - timedelta(days=4),
        target_call_fingerprint="c" * 64,
        due_since=now - timedelta(minutes=30),
        status=ForecastUpdateStatus.FAILED,
        available_at=now - timedelta(minutes=30),
        last_error="RuntimeError",
        settled_at=now - timedelta(minutes=5),
    )
    rp.at(now)
    reconcile_forecast_updates(now)
    assert not ForecastUpdateState.objects.filter(pk=expired_state.pk).exists()
    assert ForecastUpdateState.objects.filter(pk=active_running.pk).exists()
    assert ForecastUpdateState.objects.filter(pk=settled_failed.pk).exists()
    assert key.call_scope == "ahead"


def test_runtime_claim_refusal_clear_and_commit_edge_branches(
    monkeypatch: pytest.MonkeyPatch,
    settings: LazySettings,
) -> None:
    rp = _seed_plant(monkeypatch, settings, label="rt_edges")
    rp.morning(LIVE_SLOT)
    issue = rp.issue_on(FIRST)
    start, _ = local_day_bounds(LIVE_SLOT.date(), ZONE)
    t1 = LIVE_SLOT + timedelta(hours=1)
    inc = rp.outage(start, None, recorded_at=t1, effect="reduced_capacity", panels_mw=60.0)
    rp.at(t1 + timedelta(minutes=1))
    reconcile_forecast_updates(t1 + timedelta(minutes=1))
    state = ForecastUpdateState.objects.get(plant=rp.plant, call_scope="ahead")

    # 1. Missing state id returns None.
    assert _claim_state(999_999_999) is None

    # 2. Admission blocks forward and background claims when busy / quiet.
    with patch.object(runtime_mod, "customer_work_held", return_value=True):
        assert _claim_state(state.pk) is None
    ForecastUpdateState.objects.filter(pk=state.pk).update(lane=ForecastUpdateLane.BACKGROUND)
    with patch.object(runtime_mod, "may_claim_background", return_value=False):
        assert _claim_state(state.pk) is None
    ForecastUpdateState.objects.filter(pk=state.pk).update(lane=ForecastUpdateLane.FORWARD)

    # 3. _locked_claimed_state when region deleted, state deleted, or wrong token.
    with transaction.atomic():
        with patch.object(runtime_mod, "lock_plant_for_forecast", return_value=None):
            assert (
                _locked_claimed_state(
                    rp.plant,
                    state.pk,
                    uuid4(),
                    state.target_call_fingerprint,
                )
                is None
            )
        assert (
            _locked_claimed_state(
                rp.plant,
                999_999_999,
                uuid4(),
                state.target_call_fingerprint,
            )
            is None
        )
        assert (
            _locked_claimed_state(
                rp.plant,
                state.pk,
                uuid4(),
                state.target_call_fingerprint,
            )
            is None
        )
    _clear_state(rp.plant, 999_999_999, uuid4(), state.target_call_fingerprint)
    _record_transient_failure(
        rp.plant, 999_999_999, uuid4(), state.target_call_fingerprint, RuntimeError("ignored")
    )

    # 4. Outage cancelled after sweep -> deliver_forecast_update sees due is None & deletes state.
    rp.cancel(inc, t1 + timedelta(minutes=2))
    rp.plant.forecast_updates_dirty_since = None
    rp.plant.save(update_fields=("forecast_updates_dirty_since",))
    rp.at(t1 + timedelta(minutes=3))
    deliver_forecast_update(state.pk, bypass_admission=True)
    assert not ForecastUpdateState.objects.filter(pk=state.pk).exists()

    # 5. Re-queue and test call_issues empty after claim -> deletes state.
    t2 = t1 + timedelta(minutes=5)
    rp.outage(start, None, recorded_at=t2, effect="reduced_capacity", panels_mw=60.0)
    rp.at(t2 + timedelta(minutes=1))
    reconcile_forecast_updates(t2 + timedelta(minutes=1))
    state = ForecastUpdateState.objects.get(plant=rp.plant, call_scope="ahead")
    with patch.object(runtime_mod, "eligible_call_issues", return_value=[]):
        deliver_forecast_update(state.pk, bypass_admission=True)
    assert not ForecastUpdateState.objects.filter(pk=state.pk).exists()

    # 6. Refusal paths inside deliver_forecast_update:
    #    (a) history_start_changed, (b) layout_incompatible, (c) prepare_counterfactual_call error,
    #    (d) meter_withdrawals_changed, (e) weather withdrawn during fit, (f) committed sibling.
    def _requeue(at: datetime) -> ForecastUpdateState:
        rp.plant.forecast_updates_dirty_since = at
        rp.plant.save(update_fields=("forecast_updates_dirty_since",))
        rp.at(at + timedelta(seconds=10))
        reconcile_forecast_updates(at + timedelta(seconds=10))
        return ForecastUpdateState.objects.get(plant=rp.plant, call_scope="ahead")

    # (a) history_start_changed inside worker.
    st = _requeue(t2 + timedelta(minutes=2))
    with patch.object(
        runtime_mod, "history_start", side_effect=[date(2025, 1, 1), date(2025, 2, 1)]
    ):
        deliver_forecast_update(st.pk, bypass_admission=True)
    st.refresh_from_db()
    assert st.last_error == ForecastUpdateRefusalReason.HISTORY_START_CHANGED
    MethodIssueRefusal.objects.filter(plant=rp.plant).delete()
    st.delete()

    # (b) layout_incompatible inside worker.
    st = _requeue(t2 + timedelta(minutes=3))
    with patch.object(
        runtime_mod, "layout_refusal", return_value=MethodIssueStatus.FACTS_INCOMPLETE
    ):
        deliver_forecast_update(st.pk, bypass_admission=True)
    st.refresh_from_db()
    assert st.last_error == ForecastUpdateRefusalReason.LAYOUT_INCOMPATIBLE
    MethodIssueRefusal.objects.filter(plant=rp.plant).delete()
    st.delete()

    # (c) prepare_counterfactual_evidence ValueError -> INPUTS_MISMATCHED.
    st = _requeue(t2 + timedelta(minutes=4))
    with patch.object(
        runtime_mod, "prepare_counterfactual_evidence", side_effect=ValueError("bad pin")
    ):
        deliver_forecast_update(st.pk, bypass_admission=True)
    st.refresh_from_db()
    assert st.last_error == ForecastUpdateRefusalReason.INPUTS_MISMATCHED
    MethodIssueRefusal.objects.filter(plant=rp.plant).delete()
    st.delete()

    # (d) meter_withdrawals_changed -> INPUTS_MISMATCHED.
    st = _requeue(t2 + timedelta(minutes=5))
    orig_inputs = dict(issue.inputs)
    rewrite(issue, inputs={**orig_inputs, "meter_withdrawal_ids": [999]})
    deliver_forecast_update(st.pk, bypass_admission=True)
    st.refresh_from_db()
    assert st.last_error == ForecastUpdateRefusalReason.INPUTS_MISMATCHED
    MethodIssueRefusal.objects.filter(plant=rp.plant).delete()
    rewrite(issue, inputs=orig_inputs)
    st.delete()

    # (e) _record_refusal when plant becomes ineligible or due disappears during refusal commit.
    st = _requeue(t2 + timedelta(minutes=6))
    claimed = _claim_state(st.pk, bypass_admission=True)
    assert claimed is not None
    c_row, c_tok, c_plant = claimed
    due = runtime_mod._current_due_for_key(
        c_plant, call_key_for_issue(issue, ZONE), t2 + timedelta(minutes=7)
    )
    assert due is not None
    with patch.object(runtime_mod, "plant_is_update_eligible", return_value=False):
        _record_refusal(
            c_plant,
            c_row.pk,
            c_tok,
            c_row.target_call_fingerprint,
            [issue],
            due,
            runtime_mod._PermanentRefusalError(ForecastUpdateRefusalReason.METHOD_ERROR, "x"),
        )
    st.refresh_from_db()
    assert st.status == ForecastUpdateStatus.PENDING
    assert st.attempts == 0
    assert st.lease_token is None

    st = _requeue(t2 + timedelta(minutes=7))
    claimed = _claim_state(st.pk, bypass_admission=True)
    assert claimed is not None
    c_row, c_tok, c_plant = claimed
    with patch.object(runtime_mod, "_current_due_for_key", return_value=None):
        _record_refusal(
            c_plant,
            c_row.pk,
            c_tok,
            c_row.target_call_fingerprint,
            [issue],
            due,
            runtime_mod._PermanentRefusalError(ForecastUpdateRefusalReason.METHOD_ERROR, "x"),
        )
    assert not ForecastUpdateState.objects.filter(pk=st.pk).exists()

    # (f) One sibling already committed at target fingerprint -> skipped while other sibling writes.
    st = _requeue(t2 + timedelta(minutes=8))
    live_due = runtime_mod._current_due_for_key(
        rp.plant, call_key_for_issue(issue, ZONE), t2 + timedelta(minutes=8)
    )
    assert live_due is not None
    MethodIssueVersion.objects.create(
        issue=issue,
        plant=rp.plant,
        capacity=live_due.capacity,
        version_number=1,
        call_fingerprint=live_due.target_call_fingerprint,
        day_fingerprint=live_due.day_fingerprints[FIRST],
        incident_revision_ids=list(live_due.incident_revision_ids),
        reason=IssueVersionReason.OUTAGE_RECORD,
        calculated_at=t2 + timedelta(minutes=8),
        committed_at=t2 + timedelta(minutes=8),
        inputs=issue.inputs,
        diagnostics=issue.diagnostics,
        payloads=issue.payloads,
        steps=issue.steps,
        stages=issue.stages,
    )
    deliver_forecast_update(st.pk, bypass_admission=True)
    assert MethodIssueVersion.objects.filter(issue=issue).count() == 1
    assert (
        MethodIssueVersion.objects.filter(issue=rp.issue_on(FIRST + timedelta(days=1))).count() == 1
    )

    # (g) _clear_state while plant is dirty releases state without deleting; _record_refusal
    #     with lost token returns cleanly; lost lease during fit aborts commit cleanly.
    t_dirty = t2 + timedelta(minutes=9)
    rp.outage(start, None, recorded_at=t_dirty, effect="reduced_capacity", panels_mw=48.0)
    st_dirty = _requeue(t_dirty)
    claimed_dirty = _claim_state(st_dirty.pk, bypass_admission=True)
    assert claimed_dirty is not None
    dirty_row, dirty_token, _ = claimed_dirty
    Plant.objects.filter(pk=rp.plant.pk).update(forecast_updates_dirty_since=t_dirty)
    _clear_state(rp.plant, st_dirty.pk, dirty_token, dirty_row.target_call_fingerprint)
    st_dirty.refresh_from_db()
    assert st_dirty.status == ForecastUpdateStatus.PENDING
    Plant.objects.filter(pk=rp.plant.pk).update(forecast_updates_dirty_since=None)

    claimed_lost = _claim_state(st_dirty.pk, bypass_admission=True)
    assert claimed_lost is not None
    lost_row, _, _ = claimed_lost
    due_dirty = runtime_mod._current_due_for_key(rp.plant, call_key_for_issue(issue, ZONE), t_dirty)
    assert due_dirty is not None
    _record_refusal(
        rp.plant,
        st_dirty.pk,
        uuid4(),
        lost_row.target_call_fingerprint,
        [issue],
        due_dirty,
        runtime_mod._PermanentRefusalError(
            ForecastUpdateRefusalReason.METHOD_ERROR, "lost_lease_test"
        ),
    )
    st_dirty.refresh_from_db()
    assert st_dirty.status == ForecastUpdateStatus.RUNNING
    ForecastUpdateState.objects.filter(pk=st_dirty.pk).update(
        status=ForecastUpdateStatus.PENDING, lease_token=None, lease_expires_at=None
    )

    real_forecast = issue_mod.forecast

    def steal_lease_during_fit(
        calculation: Calculation, prepared: Prepared, asked: tuple[date, ...]
    ) -> MethodOutput:
        out = real_forecast(calculation, prepared, asked)
        ForecastUpdateState.objects.filter(pk=st_dirty.pk).update(lease_token=uuid4())
        return out

    with monkeypatch.context() as mp:
        mp.setattr(issue_mod, "forecast", steal_lease_during_fit)
        deliver_forecast_update(st_dirty.pk, bypass_admission=True)
    assert MethodIssueVersion.objects.filter(issue=issue).count() == 1
    ForecastUpdateState.objects.filter(pk=st_dirty.pk).update(
        status=ForecastUpdateStatus.PENDING, lease_token=None, lease_expires_at=None
    )

    # (h) Weather withdrawn DURING fit -> _write_refusal_locked under commit lock.
    t3 = t2 + timedelta(minutes=10)
    rp.outage(start, None, recorded_at=t3, effect="reduced_capacity", panels_mw=45.0)
    st = _requeue(t3)
    run = HostedRun.objects.get(pk=issue.inputs["weather_ids"][0])

    def withdraw_during_fit(
        calculation: Calculation, prepared: Prepared, asked: tuple[date, ...]
    ) -> MethodOutput:
        out = real_forecast(calculation, prepared, asked)
        HostedRunWithdrawal.objects.create(
            run=run,
            withdrawn_at=t3 + timedelta(seconds=10),
            reason="Late withdrawal",
            actor=rp.system.admin,
            replacement_state="repair_queued",
        )
        return out

    with monkeypatch.context() as mp:
        mp.setattr(issue_mod, "forecast", withdraw_during_fit)
        deliver_forecast_update(st.pk, bypass_admission=True)
    st.refresh_from_db()
    assert st.status == ForecastUpdateStatus.REFUSED
    assert st.last_error == ForecastUpdateRefusalReason.WEATHER_WITHDRAWN

    # (i) Empty weather_ids list skips weather withdrawal/missing check cleanly.
    t4 = t3 + timedelta(minutes=5)
    MethodIssueVersion.objects.filter(plant=rp.plant).delete()
    MethodIssueRefusal.objects.filter(plant=rp.plant).delete()
    for row in list(MethodIssue.objects.filter(plant=rp.plant, slot_at=issue.slot_at)):
        if row.target_date >= FIRST:
            rewrite(row, inputs={**row.inputs, "weather_ids": []})
    rp.outage(start, None, recorded_at=t4, effect="reduced_capacity", panels_mw=42.0)
    st_no_weather = _requeue(t4)
    deliver_forecast_update(st_no_weather.pk, bypass_admission=True)
    st_no_weather.refresh_from_db()
    assert st_no_weather.status == ForecastUpdateStatus.REFUSED
    assert st_no_weather.last_error == ForecastUpdateRefusalReason.INPUTS_MISMATCHED


def test_background_dispatch_admission_and_internal_rotation_edges(
    monkeypatch: pytest.MonkeyPatch,
    settings: LazySettings,
) -> None:
    rp = _seed_plant(monkeypatch, settings, label="bg_edges")
    rp.morning(LIVE_SLOT)
    start, _ = local_day_bounds(LIVE_SLOT.date(), ZONE)
    t1 = LIVE_SLOT + timedelta(hours=1)
    rp.outage(start, None, recorded_at=t1, effect="reduced_capacity", panels_mw=60.0)
    rp.at(t1 + timedelta(minutes=1))
    reconcile_forecast_updates(t1 + timedelta(minutes=1))

    broker = StubBroker()
    actors = register_actors(broker)
    fwd_actor = actors[FORECAST_UPDATE_FORWARD.actor]
    bg_actors = {BackgroundKind.FORECAST_UPDATE: actors[FORECAST_UPDATE.actor]}
    now = LIVE_SLOT + timedelta(hours=6, minutes=20)
    WeatherFeed.objects.all().delete()

    # Reconcile with CycleAdmission: forward detected, dirty resets hint, idle caches False.
    admission_has_fwd = CycleAdmission(now)
    assert reconcile_forecast_updates(now, admission=admission_has_fwd) is False
    assert admission_has_fwd.ready_forward_updates is True
    Plant.objects.filter(pk=rp.plant.pk).update(forecast_updates_dirty_since=now)
    admission_dirty = CycleAdmission(now)
    assert reconcile_forecast_updates(now, admission=admission_dirty) is True
    assert admission_dirty.ready_forward_updates is None

    # Forward dispatch guards: no ready, lock contended, held, vanished, in_flight.
    with patch.object(bg_mod, "try_forward_update_lock", return_value=False):
        assert bg_mod.dispatch_forward_forecast_updates(fwd_actor, now=now) == 0
    with patch.object(bg_mod, "customer_work_held", return_value=True):
        assert bg_mod.dispatch_forward_forecast_updates(fwd_actor, now=now) == 0
    # A forecast of the same rank that waits keeps the update unreserved.
    waiting = pending_slot(rp.plant, now)
    assert bg_mod.dispatch_forward_forecast_updates(fwd_actor, now=now) == 0
    assert not ForecastUpdateState.objects.filter(dispatched_at__isnull=False).exists()
    waiting.delete()
    with patch.object(
        bg_mod,
        "ready_forecast_updates",
        side_effect=[
            ready_forecast_updates(now, ForecastUpdateLane.FORWARD),
            ForecastUpdateState.objects.none(),
        ],
    ):
        assert bg_mod.dispatch_forward_forecast_updates(fwd_actor, now=now) == 0

    state = ForecastUpdateState.objects.get(plant=rp.plant, call_scope="ahead")
    ForecastUpdateState.objects.filter(pk=state.pk).update(dispatched_at=now - timedelta(seconds=5))
    assert bg_mod.dispatch_forward_forecast_updates(fwd_actor, now=now) == 0

    # Background admission & internal plant ranking.
    ForecastUpdateState.objects.filter(plant=rp.plant).update(
        lane=ForecastUpdateLane.BACKGROUND, priority_band=2, dispatched_at=None
    )
    assert bg_mod.dispatch_forward_forecast_updates(fwd_actor, now=now) == 0
    assert may_claim_background(now, BackgroundKind.FORECAST_UPDATE, state.pk) is True
    rp.system.tenant.is_internal = True
    rp.system.tenant.save(update_fields=("is_internal",))
    assert may_claim_background(now, BackgroundKind.FORECAST_UPDATE, state.pk) is True
    candidates = list(ranked_background_candidates(now, Resource.COMPUTATION))
    assert any(
        c.kind == BackgroundKind.FORECAST_UPDATE and c.job_id == state.pk for c in candidates
    )

    with patch.object(bg_mod, "try_admission_lock", return_value=False):
        assert bg_mod.dispatch_background(bg_actors, now=now) == 0
    with patch.object(bg_mod, "reserve_background_candidate", return_value=False):
        assert bg_mod.dispatch_background(bg_actors, now=now) == 0
    ForecastUpdateState.objects.filter(plant=rp.plant).delete()
    admission_idle = CycleAdmission(now)
    assert reconcile_forecast_updates(now, admission=admission_idle) is False
    assert admission_idle.ready_forward_updates is False
    assert bg_mod.dispatch_background(bg_actors, now=now) == 0
    assert list(ranked_background_candidates(now, Resource.COMPUTATION)) == []


def test_display_changed_comparison_figure_issue_choice_and_admin_edges(
    series_reads: SeriesReads,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    read = series_reads
    day = local_day(-1)
    start, _ = local_day_bounds(day, read.system.region.timezone)
    read.meter(-1, energy_mwh=20)
    issue1 = read.issue(-1, issued_at=start - timedelta(hours=14), power_mw=30)
    issue1.refresh_from_db()
    issue2 = read.issue(-1, issued_at=start - timedelta(hours=12), power_mw=20)
    issue2.refresh_from_db()
    assert issue1.payloads is not None

    # 1. display_changed: equal totals with different intervals, start/end, hourly, unchanged,
    #    served resolution mismatch, and damaged payload exception.
    def _ver(payloads: dict[str, object]) -> MethodIssueVersion:
        return MethodIssueVersion(
            issue=issue1,
            plant=read.plant,
            capacity=issue1.capacity,
            version_number=1,
            call_fingerprint="a" * 64,
            day_fingerprint="b" * 64,
            reason=IssueVersionReason.OUTAGE_RECORD,
            calculated_at=start,
            committed_at=start,
            payloads=payloads,
            steps=[],
        )

    assert display_changed(read.plant, _ver(deepcopy(issue1.payloads)), issue1) is False

    # Same total, fewer intervals.
    shorter = deepcopy(issue1.payloads)
    shorter["60"]["intervals"] = shorter["60"]["intervals"][:-1]
    assert display_changed(read.plant, _ver(shorter), issue1) is True

    # Same total and count, shifted interval start.
    shifted = deepcopy(issue1.payloads)
    shifted["60"]["intervals"][0]["start"] = (start + timedelta(minutes=5)).isoformat()
    assert display_changed(read.plant, _ver(shifted), issue1) is True

    # Same total and timestamps, different hourly split.
    redistributed = deepcopy(issue1.payloads)
    redistributed["60"]["intervals"][10]["energy_mwh"] = (
        float(redistributed["60"]["intervals"][10]["energy_mwh"]) + 1.0
    )
    redistributed["60"]["intervals"][11]["energy_mwh"] = max(
        0.0, float(redistributed["60"]["intervals"][11]["energy_mwh"]) - 1.0
    )
    assert display_changed(read.plant, _ver(redistributed), issue1) is True

    # Damaged payload triggers exception -> True.
    assert display_changed(read.plant, _ver({"60": "bad"}), issue1) is True

    # Served resolution mismatch (version has "15", issue has only "60").
    q_payload = deepcopy(issue1.payloads["60"])
    q_payload["resolution_minutes"] = 15
    assert (
        display_changed(
            read.plant,
            _ver({"15": q_payload, "60": deepcopy(issue1.payloads["60"])}),
            issue1,
            resolution_minutes=15,
        )
        is True
    )

    # 2. comparison_figure negative energy & issued_hourly_forecast error path.
    neg_payload = deepcopy(issue1.payloads)
    neg_payload["60"]["energy_mwh"] = -5.0
    neg_payload["60"]["daylight"]["energy_mwh"] = -5.0
    bad_issue = MethodIssue.objects.create(
        plant=read.plant,
        configuration=issue1.configuration,
        capacity=issue1.capacity,
        facts=issue1.facts,
        version=issue1.version,
        slot_at=issue1.slot_at - timedelta(hours=2),
        reference_at=issue1.reference_at - timedelta(hours=2),
        target_date=day,
        cutoff_at=issue1.cutoff_at,
        issued_at=issue1.issued_at - timedelta(hours=2),
        mode="paid",
        origin=MethodIssueOrigin.LIVE,
        status=MethodIssueStatus.ISSUED,
        inputs=issue1.inputs,
        diagnostics=issue1.diagnostics,
        payloads=neg_payload,
        outage_scenarios={"60": None},
        steps=issue1.steps,
        stages=issue1.stages,
    )
    assert (
        comparison_figure(bad_issue, context="performance").reason
        == DayReason.INVALID_FORECAST_DATA
    )
    neg_scenario = {"status": "estimated", "result": neg_payload["60"]}
    with patch(
        "pyracast.plants.comparison_figure.overlay_method_figure",
        return_value=(issue1.payloads["60"], None, neg_scenario),
    ):
        assert (
            comparison_figure(
                issue1,
                context="performance",
                plant=read.plant,
                now=timezone.now(),
                overlays=(
                    IncidentEvidence(
                        incident_id=1,
                        revision_id=1,
                        revision=1,
                        recorded_at=start,
                        kind="grid",
                        title="x",
                        notes="",
                        starts_at=start,
                        ends_at=start + HOUR,
                        effect=OutageEffect.PLANT_STOPPED,
                        stations_out=(),
                        available_dc_mw=None,
                        declared_configuration_id=issue1.configuration_id or 0,
                        cancelled_at=None,
                    ),
                ),
            ).reason
            == DayReason.INVALID_FORECAST_DATA
        )
    with patch(
        "pyracast.plants.comparison_figure.usable_hourly_figure", side_effect=ValueError("bad")
    ):
        assert issued_hourly_forecast(issue1, context="performance") == {}

    # 3. Multi-candidate past outage day scoring in chosen_days, comparison & issue_choice.
    stop_inc = save_incident(
        WorkspaceMember(read.system.member),
        read.system.tenant.pk,
        read.system.region.pk,
        read.plant.pk,
        kind="grid",
        title="2h stop",
        notes="",
        starts_at=start + 10 * HOUR,
        ends_at=start + 12 * HOUR,
        effect="plant_stopped",
        stations_out=[],
        available_dc_mw=None,
    )
    # Multi-day comparison with outage on day (-1) and clean day (-2) with two candidates.
    day_clean = local_day(-2)
    clean_start, _ = local_day_bounds(day_clean, read.system.region.timezone)
    read.meter(-2, energy_mwh=20)
    read.issue(-2, issued_at=clean_start - timedelta(hours=14), power_mw=25)
    read.issue(-2, issued_at=clean_start - timedelta(hours=12), power_mw=20)
    picked = chosen_days(
        read.plant,
        day_clean,
        day,
        now=timezone.now(),
    )
    chosen_issue = picked[day].issue
    assert chosen_issue is not None
    assert chosen_issue.pk == issue2.pk
    comp = production_comparison(
        read.plant,
        start_date=day_clean,
        end_date=day,
    )
    assert comp.days[1].forecast_slot_at == issue2.slot_at

    # Direct scored_day_actuals edge branches.
    empty_prod = NativeProductionDay(day, (), None, False, ())
    assert (
        scored_day_actuals(
            empty_prod, (), zone_name=read.system.region.timezone, resolution_minutes=60
        )
        == {}
    )

    invalid_slot = NativeSlot(
        start + 9 * HOUR,
        start + 10 * HOUR,
        {"energy_mwh": None, "quality": "invalid", "source": "meter"},
    )
    all_bad_prod = NativeProductionDay(
        day,
        ((start + 8 * HOUR, start + 9 * HOUR), (start + 9 * HOUR, start + 10 * HOUR)),
        None,
        False,
        (invalid_slot,),
    )
    assert (
        scored_day_actuals(
            all_bad_prod, (), zone_name=read.system.region.timezone, resolution_minutes=60
        )
        == {}
    )

    valid_slot = NativeSlot(
        start + 9 * HOUR,
        start + 10 * HOUR,
        {"energy_mwh": 20.0, "quality": "valid", "source": "meter"},
    )
    good_prod = NativeProductionDay(
        day, ((start + 9 * HOUR, start + 10 * HOUR),), 20.0, False, (valid_slot,)
    )
    zone_name = read.system.region.timezone
    k9 = ((start + 9 * HOUR).astimezone(UTC), (start + 10 * HOUR).astimezone(UTC))
    assert scored_day_actuals(good_prod, (), zone_name=zone_name, resolution_minutes=60) == {
        k9: Decimal("20.0")
    }
    assert (
        scored_day_actuals(
            good_prod,
            ((start + 9 * HOUR, start + 10 * HOUR),),
            zone_name=zone_name,
            resolution_minutes=60,
        )
        == {}
    )
    assert scored_day_actuals(
        good_prod,
        (),
        zone_name=zone_name,
        resolution_minutes=60,
        compatible_plan_intervals={k9},
    ) == {k9: Decimal("20.0")}
    # Non-overlapping compatible_plan_intervals falls back to all valid non-outage actuals.
    k12 = ((start + 12 * HOUR).astimezone(UTC), (start + 13 * HOUR).astimezone(UTC))
    assert scored_day_actuals(
        good_prod,
        (),
        zone_name=zone_name,
        resolution_minutes=60,
        compatible_plan_intervals={k12},
    ) == {k9: Decimal("20.0")}

    # 4. _version_rows empty ids, MethodIssueVersionAdmin.get_queryset, and _forecast_day.
    assert _version_rows(read.plant.pk, [], timezone.now()) == {}

    # Retrospective issue alongside live version on past day exercises _resolve_past_day_versions.
    read.retrospective(-1, timezone.now().time().replace(hour=6, minute=0, second=0, microsecond=0))
    MethodIssueVersion.objects.create(
        issue=issue1,
        plant=read.plant,
        capacity=issue1.capacity,
        version_number=1,
        call_fingerprint="e" * 64,
        day_fingerprint="f" * 64,
        incident_revision_ids=[],
        reason=IssueVersionReason.OUTAGE_RECORD,
        calculated_at=start,
        committed_at=start,
        inputs=issue1.inputs,
        diagnostics=issue1.diagnostics,
        payloads=issue1.payloads,
        steps=issue1.steps,
        stages=issue1.stages,
    )
    opts_with_retro = issue_options(
        read.plant.pk,
        [day],
        known_by=timezone.now(),
        today=local_day(0),
        include_retrospective=True,
    ).by_day
    assert opts_with_retro[day]

    # MethodIssueVersionAdmin.get_queryset defers blobs.
    admin_inst = MethodIssueVersionAdmin(MethodIssueVersion, AdminSite())
    req = RequestFactory().get("/")
    req.user = read.system.admin
    qs = admin_inst.get_queryset(req)
    assert qs.filter(pk__gt=0).exists()

    # _forecast_day sets updated_at on today/ahead day when version changes displayed precision.
    today = local_day(0)
    today_issue = read.issue(0, power_mw=30)
    today_issue.refresh_from_db()
    today_ver_payloads = deepcopy(today_issue.payloads)
    assert today_ver_payloads is not None
    today_ver_payloads["60"]["energy_mwh"] = 18.0
    today_ver_payloads["60"]["daylight"]["energy_mwh"] = 18.0
    today_ver = MethodIssueVersion.objects.create(
        issue=today_issue,
        plant=read.plant,
        capacity=today_issue.capacity,
        version_number=1,
        call_fingerprint="a" * 64,
        day_fingerprint="b" * 64,
        incident_revision_ids=[],
        reason=IssueVersionReason.OUTAGE_RECORD,
        calculated_at=timezone.now() - timedelta(minutes=5),
        committed_at=timezone.now() - timedelta(minutes=2),
        inputs=today_issue.inputs,
        diagnostics=today_issue.diagnostics,
        payloads=today_ver_payloads,
        steps=today_issue.steps,
        stages=today_issue.stages,
    )
    chosen_today = chosen_days(read.plant, today, today, now=timezone.now())[today]
    today_day_row = _forecast_day(
        read.plant, today, today, timezone.now(), chosen_today, None, None
    )
    assert today_day_row.updated_at == today_ver.committed_at

    # GET /outages/ omits forecast_update from list output.
    list_resp = read.client.get(
        f"/api/tenants/{read.system.tenant.pk}/regions/{read.system.region.pk}"
        f"/plants/{read.plant.pk}/outages/"
    )
    assert list_resp.status_code == 200
    assert list_resp.json()["results"]
    assert all("forecast_update" not in item for item in list_resp.json()["results"])

    # _forecast_day re-raises non-CALCULATION_OUT_OF_RANGE DomainError.
    with (
        patch(
            "pyracast.plants.plant_days.day_outlook",
            side_effect=DomainError(ErrorCode.DATE_OUT_OF_RANGE),
        ),
        pytest.raises(DomainError),
    ):
        _forecast_day(
            read.plant,
            day,
            local_day(0),
            timezone.now(),
            picked[day],
            None,
            None,
        )

    # 5. Change-request approval receipt via HTTP API, approve without callback, and stale detail.
    from django.contrib.auth.models import User

    from pyracast.accounts.models import Membership, WorkspaceRole

    viewer = User.objects.create_user(username="cr_edge_viewer", email="crv@example.com")
    Membership.objects.create(user=viewer, tenant=read.system.tenant, role=WorkspaceRole.VIEWER)
    # Create a pending resolve proposal against stop_inc, then edit stop_inc to make detail stale.
    pending_stale = submit_incident(
        WorkspaceMember(viewer),
        read.system.tenant.pk,
        read.system.region.pk,
        read.plant.pk,
        action="cancel",
        idempotency_key=uuid4(),
        incident_id=stop_inc.pk,
        expected_revision=stop_inc.revision,
        reason="Cancel stop",
    )
    save_incident(
        WorkspaceMember(read.system.member),
        read.system.tenant.pk,
        read.system.region.pk,
        read.plant.pk,
        incident_id=stop_inc.pk,
        expected_revision=stop_inc.revision,
        kind="grid",
        title="Edited stop",
        notes="",
        starts_at=start + 10 * HOUR,
        ends_at=start + 12 * HOUR,
        effect="plant_stopped",
        stations_out=[],
        available_dc_mw=None,
    )
    stale_detail = request_detail(
        WorkspaceMember(read.system.member), read.system.tenant.pk, pending_stale.pk
    )
    assert stale_detail["forecast_update_impact"] is None

    # Propose a partial loss covering live issue1 -> HTTP approve returns forecast_update receipt.
    cr_create = submit_incident(
        WorkspaceMember(viewer),
        read.system.tenant.pk,
        read.system.region.pk,
        read.plant.pk,
        action="create",
        idempotency_key=uuid4(),
        values={
            "kind": "panels",
            "title": "Partial proposal",
            "notes": "",
            "starts_at": start,
            "ends_at": None,
            "effect": "reduced_capacity",
            "stations_out": [],
            "available_dc_mw": 60.0,
        },
        reason="Panel derate",
    )
    detail_before = request_detail(
        WorkspaceMember(read.system.member), read.system.tenant.pk, cr_create.pk
    )
    approve_resp = read.client.post(
        f"/api/tenants/{read.system.tenant.pk}/change-requests/{cr_create.pk}/approve/",
        {"review_fingerprint": detail_before["review_fingerprint"]},
        content_type="application/json",
    )
    assert approve_resp.status_code == 200, approve_resp.content
    assert approve_resp.json()["forecast_update"] is not None

    # Direct approve_request with on_forecast_update=None.
    cr_create2 = submit_incident(
        WorkspaceMember(viewer),
        read.system.tenant.pk,
        read.system.region.pk,
        read.plant.pk,
        action="create",
        idempotency_key=uuid4(),
        values={
            "kind": "panels",
            "title": "Second partial proposal",
            "notes": "",
            "starts_at": start,
            "ends_at": None,
            "effect": "reduced_capacity",
            "stations_out": [],
            "available_dc_mw": 55.0,
        },
        reason="Second derate",
    )
    detail2 = request_detail(
        WorkspaceMember(read.system.member), read.system.tenant.pk, cr_create2.pk
    )
    approved2 = approve_request(
        WorkspaceMember(read.system.member),
        read.system.tenant.pk,
        cr_create2.pk,
        review_fingerprint=detail2["review_fingerprint"],
    )
    assert approved2.status == "approved"


def test_morning_issue_publishing_behind_capacity_revision_wakes_reconciliation(
    monkeypatch: pytest.MonkeyPatch,
    settings: LazySettings,
) -> None:
    rp = _seed_plant(monkeypatch, settings, label="morning_cap_wake")
    slot = LIVE_SLOT
    job = pending_slot(rp.plant, slot)
    rp.at(slot + timedelta(seconds=10))
    real_forecast = issue_mod.forecast
    cap_before = latest_capacity(rp.plant.pk, as_of=slot)
    assert cap_before is not None

    def save_cap_during_fit(
        calculation: Calculation, prepared: Prepared, asked: tuple[date, ...]
    ) -> MethodOutput:
        out = real_forecast(calculation, prepared, asked)
        rows = capacity_rows(cap_before)
        save_capacity(
            WorkspaceMember(rp.system.member),
            rp.system.tenant.pk,
            rp.system.region.pk,
            rp.plant.pk,
            cap_before.revision,
            Correct(replace(rows[-1], dc_capacity_mw=85.0)),
        )
        # Clear dirty mark to prove morning publication re-wakes reconciliation on stale capacity!
        rp.plant.forecast_updates_dirty_since = None
        rp.plant.save(update_fields=("forecast_updates_dirty_since",))
        return out

    with monkeypatch.context() as mp:
        mp.setattr(issue_mod, "forecast", save_cap_during_fit)
        deliver_method_issue(job.pk)

    rp.plant.refresh_from_db()
    assert rp.plant.forecast_updates_dirty_since is not None

    # Non-live (refused) rows never wake forecast-update reconciliation.
    rp.plant.forecast_updates_dirty_since = None
    rp.plant.save(update_fields=("forecast_updates_dirty_since",))
    from pyracast.method_forecasts.runtime import _wake_forecast_updates_if_behind

    _wake_forecast_updates_if_behind(
        job,
        cast(Any, SimpleNamespace(job=job, claimed_incident_revision_id=0)),
        cast(
            Any,
            [
                SimpleNamespace(
                    origin=MethodIssueOrigin.SHADOW, status=MethodIssueStatus.ISSUED, mode="paid"
                )
            ],
        ),
        slot,
    )
    rp.plant.refresh_from_db()
    assert rp.plant.forecast_updates_dirty_since is None


def test_morning_issue_published_behind_an_answer_about_a_stop_wakes_reconciliation(
    monkeypatch: pytest.MonkeyPatch,
    settings: LazySettings,
) -> None:
    rp = _seed_plant(monkeypatch, settings, label="morning_answer_wake")
    slot = LIVE_SLOT
    rp.at(slot)
    day_start, _ = local_day_bounds(FIRST - timedelta(days=3), ZONE)
    card = asked_stop(rp.plant, day_start + timedelta(hours=9), day_start + timedelta(hours=16))
    job = pending_slot(rp.plant, slot)
    rp.at(slot + timedelta(seconds=10))
    review_candidate(
        WorkspaceMember(rp.system.member),
        rp.system.tenant.pk,
        rp.system.region.pk,
        rp.plant.pk,
        candidate_id=card.pk,
        expected_revision=card.revision,
        decision=RUNNING,
    )
    # A reconciliation before the issue is stored finds nothing behind and clears the mark.
    Plant.objects.filter(pk=rp.plant.pk).update(forecast_updates_dirty_since=None)
    rp.at(slot + timedelta(minutes=5))
    deliver_method_issue(job.pk)

    rp.plant.refresh_from_db()
    assert rp.plant.forecast_updates_dirty_since is not None


def test_change_introducing_time_ignores_incident_revisions_after_version_commit_or_cutoff(
    monkeypatch: pytest.MonkeyPatch,
    settings: LazySettings,
) -> None:
    rp = _seed_plant(monkeypatch, settings, label="intro_cutoff")
    rp.morning(LIVE_SLOT)
    issue = rp.issue_on(FIRST)
    day_start, _ = local_day_bounds(FIRST - timedelta(days=1), ZONE)

    t1 = LIVE_SLOT + timedelta(minutes=10)
    rp.at(t1)
    incident = save_incident(
        WorkspaceMember(rp.system.member),
        rp.system.tenant.pk,
        rp.system.region.pk,
        rp.plant.pk,
        kind="grid",
        title="Derate",
        notes="",
        starts_at=day_start,
        ends_at=None,
        effect=OutageEffect.REDUCED_CAPACITY,
        stations_out=[],
        available_dc_mw=60.0,
    )

    t_mid = LIVE_SLOT + timedelta(minutes=15)
    rp.at(t_mid)
    incident = save_incident(
        WorkspaceMember(rp.system.member),
        rp.system.tenant.pk,
        rp.system.region.pk,
        rp.plant.pk,
        kind="grid",
        title="Derate adjusted",
        notes="",
        starts_at=day_start,
        ends_at=None,
        effect=OutageEffect.REDUCED_CAPACITY,
        stations_out=[],
        available_dc_mw=55.0,
        incident_id=incident.pk,
        expected_revision=incident.revision,
    )

    t_commit = LIVE_SLOT + timedelta(minutes=20)
    rp.at(t_commit)
    reconcile_forecast_updates(t_commit)
    for state in ForecastUpdateState.objects.filter(plant=rp.plant):
        deliver_forecast_update(state.pk, bypass_admission=True)
    version = MethodIssueVersion.objects.filter(issue=issue).order_by("-version_number").first()
    assert version is not None

    # A later edit without a new version must not move change_introducing_time forward past commit.
    t2 = LIVE_SLOT + timedelta(minutes=30)
    rp.at(t2)
    save_incident(
        WorkspaceMember(rp.system.member),
        rp.system.tenant.pk,
        rp.system.region.pk,
        rp.plant.pk,
        kind="grid",
        title="Later derate",
        notes="",
        starts_at=day_start,
        ends_at=None,
        effect=OutageEffect.REDUCED_CAPACITY,
        stations_out=[],
        available_dc_mw=50.0,
        incident_id=incident.pk,
        expected_revision=incident.revision,
    )

    assert (
        change_introducing_time(issue, None, version, cutoff=LIVE_SLOT + timedelta(minutes=40))
        == t_mid
    )
    assert (
        change_introducing_time(issue, None, version, cutoff=LIVE_SLOT + timedelta(minutes=12))
        == t1
    )


def _report_station_out(rp: ReplayPlant, number: int) -> None:
    save_incident(
        WorkspaceMember(rp.system.member),
        rp.system.tenant.pk,
        rp.system.region.pk,
        rp.plant.pk,
        kind="inverter",
        title="Transformer",
        notes="",
        starts_at=local_day_bounds(FIRST - timedelta(days=1), ZONE)[0],
        ends_at=None,
        effect=OutageEffect.STATIONS_OUT,
        stations_out=[number],
        available_dc_mw=None,
    )


def _record_station_powers(rp: ReplayPlant, at: datetime, powers: tuple[float, ...]) -> None:
    capacity = latest_capacity(rp.plant.pk, as_of=at)
    assert capacity is not None
    for revision, row in enumerate(capacity_rows(capacity), start=capacity.revision):
        save_capacity(
            WorkspaceMember(rp.system.member),
            rp.system.tenant.pk,
            rp.system.region.pk,
            rp.plant.pk,
            revision,
            Correct(
                replace(
                    row,
                    inverter_station_count=len(powers),
                    stations=tuple(
                        CapacityStation(number, ac_capacity_mw=power)
                        for number, power in enumerate(powers, start=1)
                    ),
                )
            ),
        )


def test_station_powers_entered_during_an_outage_date_the_change(
    monkeypatch: pytest.MonkeyPatch,
    settings: LazySettings,
) -> None:
    rp = _seed_plant(monkeypatch, settings, label="intro_powers")
    rp.morning(LIVE_SLOT)
    issue = rp.issue_on(FIRST)
    out_at, powers_at, renewed_at = (LIVE_SLOT + timedelta(minutes=late) for late in (10, 20, 30))
    rp.at(out_at)
    _report_station_out(rp, 1)
    rp.at(powers_at)
    _record_station_powers(rp, powers_at, (5.0, *[1.0] * 9))
    rp.at(renewed_at)
    call = call_key_for_issue(issue, ZONE)
    (due,) = assess_plant_calls(rp.plant, renewed_at, call_keys=(call,)).due
    assert due.due_since == powers_at

    reconcile_forecast_updates(renewed_at)
    for state in ForecastUpdateState.objects.filter(plant=rp.plant):
        deliver_forecast_update(state.pk, bypass_admission=True)
    version = MethodIssueVersion.objects.filter(issue=issue).latest("version_number")
    assert change_introducing_time(issue, None, version, cutoff=renewed_at) == powers_at


def test_an_outage_of_a_station_added_since_the_issue_dates_the_change(
    monkeypatch: pytest.MonkeyPatch,
    settings: LazySettings,
) -> None:
    rp = _seed_plant(monkeypatch, settings, label="intro_added")
    rp.morning(LIVE_SLOT)
    issue = rp.issue_on(FIRST)
    added_at, out_at = (LIVE_SLOT + timedelta(minutes=late) for late in (10, 20))
    rp.at(added_at)
    _record_station_powers(rp, added_at, (1.0,) * 11)
    rp.at(out_at)
    _report_station_out(rp, 11)
    call = call_key_for_issue(issue, ZONE)
    (due,) = assess_plant_calls(rp.plant, out_at, call_keys=(call,)).due
    assert due.due_since == out_at


def test_stations_out_under_a_panel_total_that_already_holds_them_change_the_facts() -> None:
    """The panels in service stay the same, the power that the stations can pass on does not."""
    row = Row(1, HISTORY_FROM, 70, 92, 28, arrays=TRACKING_ARRAYS)
    panels = _loss_on(FIRST, OutageEffect.REDUCED_CAPACITY, available_dc_mw=78.0)
    stations = _loss_on(FIRST, OutageEffect.STATIONS_OUT, stations_out=(1, 2, 3, 4))

    def series(*losses: IncidentEvidence) -> dict[date, object]:
        return dict(effective_facts_series((row,), losses, ZONE, MeasurementBasis.NET_EXPORT))

    assert series(panels)[FIRST] != series(panels, stations)[FIRST]
    assert series()[HISTORY_FROM] == series(panels, stations)[HISTORY_FROM]


def _loss_on(day: date, effect: OutageEffect, **values: Any) -> IncidentEvidence:
    known: dict[str, Any] = {"stations_out": (), "available_dc_mw": None} | values
    return IncidentEvidence(
        incident_id=1,
        revision_id=1,
        revision=1,
        recorded_at=LIVE_SLOT,
        kind="inverter",
        title="x",
        notes="",
        starts_at=datetime(day.year, day.month, day.day, tzinfo=ZoneInfo(ZONE)),
        ends_at=None,
        effect=effect,
        declared_configuration_id=1,
        cancelled_at=None,
        **known,
    )


def test_an_edit_under_a_lower_grid_limit_still_changes_the_target() -> None:
    row = Row(1, HISTORY_FROM, 70, 92, 28, arrays=TRACKING_ARRAYS)

    def series(high: float) -> dict[date, object]:
        limits = [_loss_on(FIRST, OutageEffect.GRID_LIMIT, grid_limit_mw=mw) for mw in (0, high)]
        return dict(effective_facts_series((row,), limits, ZONE, MeasurementBasis.NET_EXPORT))

    assert series(20)[FIRST] != series(25)[FIRST]


def test_gross_generation_ignores_export_limits_in_update_scope() -> None:
    from pyracast.method_forecasts.forecast_update_impact import _partial_change_span

    rows = (Row(1, HISTORY_FROM, 70, 92, 28, inverter_capacity_mw=70, arrays=TRACKING_ARRAYS),)
    grid = _loss_on(FIRST, OutageEffect.GRID_LIMIT, grid_limit_mw=0)
    gross = MeasurementBasis.AC_GENERATION
    assert effective_facts_series(rows, (grid,), ZONE, gross) == effective_facts_series(
        rows, (), ZONE, gross
    )
    assert (
        _partial_change_span(
            rows,
            rows,
            (),
            (grid,),
            ZONE,
            gross,
            grid.starts_at,
            grid.starts_at + timedelta(hours=3),
        )
        is None
    )
