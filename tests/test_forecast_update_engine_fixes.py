from collections.abc import Iterator
from datetime import date, timedelta

import pytest
from django.conf import LazySettings
from django.db import connection
from django.test import Client

from pyracast.accounts.authorization import Member as WorkspaceMember
from pyracast.forecast_method.contract import (
    DayDiagnostics,
    DayForecast,
    HourForecast,
    Member,
    MethodInput,
    MethodOutput,
)
from pyracast.hosted_weather.models import HostedRun, HostedRunWithdrawal
from pyracast.incidents.operations import save_incident
from pyracast.local_time import local_day_bounds
from pyracast.method_forecasts.assemble import canonical_json
from pyracast.method_forecasts.calculation import Calculation
from pyracast.method_forecasts.forecast_update_reconcile import (
    forecast_update_summary,
    reconcile_forecast_updates,
)
from pyracast.method_forecasts.forecast_update_runtime import deliver_forecast_update
from pyracast.method_forecasts.inputs import Prepared
from pyracast.plants.models import (
    ForecastUpdateLane,
    ForecastUpdateRefusalReason,
    ForecastUpdateState,
    ForecastUpdateStatus,
    MethodIssue,
    MethodIssueRefusal,
    MethodIssueVersion,
)
from tests.support.concurrency import behind_open_transaction
from tests.support.forecast_replay import (
    FIRST,
    HOUR,
    SECOND,
    ReplayPlant,
    replay_plant,
    without_reconcile_time_budget,
)
from tests.support.immutable_rows import replace_rows
from tests.support.method_issues import LIVE_SLOT, VERSION, count_stations, for_days, sample_stages

HISTORY_DAYS = (date(2026, 11, 25), date(2026, 11, 26), date(2026, 11, 27))
ZONE = "Europe/Istanbul"

pytestmark = pytest.mark.django_db(transaction=True)


@pytest.fixture(autouse=True)
def _hold_reconcile_time_budget() -> Iterator[None]:
    with without_reconcile_time_budget():
        yield


def _dc_scaled_method(inputs: MethodInput) -> MethodOutput:
    """Outputs 0.5 * effective dc_mw per daylight hour 9..14 so partial losses change figures."""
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


def test_return_to_earlier_state_appends_third_version_across_forecast_and_comparison(
    monkeypatch: pytest.MonkeyPatch,
    settings: LazySettings,
) -> None:
    rp = _seed_plant(monkeypatch, settings)
    rp.morning(LIVE_SLOT)
    issue = rp.issue_on(FIRST)
    rp.meters(FIRST, kind="realtime_generation", value="25")

    start, _ = local_day_bounds(LIVE_SLOT.date(), ZONE)
    t1 = LIVE_SLOT + timedelta(hours=1)
    inc = rp.outage(start, None, recorded_at=t1, effect="reduced_capacity", panels_mw=60.0)
    rp.at(t1 + timedelta(minutes=1))
    reconcile_forecast_updates(t1 + timedelta(minutes=1))
    state = ForecastUpdateState.objects.get(plant=rp.plant, call_scope="ahead")
    deliver_forecast_update(state.pk, bypass_admission=True)

    # Version 1: 60 MW -> 30 MW * 6 hours = 180 MWh.
    assert MethodIssueVersion.objects.filter(issue=issue).count() == 1
    v1 = MethodIssueVersion.objects.get(issue=issue, version_number=1)
    assert v1.payloads["60"]["energy_mwh"] == pytest.approx(180.0)

    # Edit to 40 MW -> Version 2: 20 MW * 6 hours = 120 MWh.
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
        title="Tighter loss",
        notes="",
        starts_at=start,
        ends_at=None,
        effect="reduced_capacity",
        stations_out=[],
        available_dc_mw=40.0,
    )
    rp.at(t2 + timedelta(minutes=1))
    reconcile_forecast_updates(t2 + timedelta(minutes=1))
    state = ForecastUpdateState.objects.get(plant=rp.plant, call_scope="ahead")
    deliver_forecast_update(state.pk, bypass_admission=True)
    assert MethodIssueVersion.objects.filter(issue=issue).count() == 2
    v2 = MethodIssueVersion.objects.get(issue=issue, version_number=2)
    assert v2.payloads["60"]["energy_mwh"] == pytest.approx(120.0)

    # Return to 60 MW (same call_fingerprint as v1) -> Version 3 MUST append and become active!
    t3 = t2 + timedelta(minutes=10)
    rp.at(t3)
    inc.refresh_from_db()
    save_incident(
        WorkspaceMember(rp.system.member),
        rp.system.tenant.pk,
        rp.system.region.pk,
        rp.plant.pk,
        incident_id=inc.pk,
        expected_revision=inc.revision,
        kind="other",
        title="Restored to 60 MW",
        notes="",
        starts_at=start,
        ends_at=None,
        effect="reduced_capacity",
        stations_out=[],
        available_dc_mw=60.0,
    )
    rp.at(t3 + timedelta(minutes=1))
    reconcile_forecast_updates(t3 + timedelta(minutes=1))
    state = ForecastUpdateState.objects.get(plant=rp.plant, call_scope="ahead")
    deliver_forecast_update(state.pk, bypass_admission=True)

    versions = list(MethodIssueVersion.objects.filter(issue=issue).order_by("version_number"))
    assert [v.version_number for v in versions] == [1, 2, 3]
    assert versions[-1].call_fingerprint == versions[0].call_fingerprint
    assert versions[-1].payloads["60"]["energy_mwh"] == pytest.approx(180.0)

    # Verify both Forecast and Comparison serve version 3 (180 MWh), not version 2 (120 MWh).
    client = Client()
    client.force_login(rp.system.member)
    base = f"/api/tenants/{rp.system.tenant.pk}/regions/{rp.system.region.pk}/plants/{rp.plant.pk}"
    rp.at(t3 + timedelta(minutes=2))
    ahead = client.get(f"{base}/forecast/", {"date": FIRST.isoformat()}).json()
    assert ahead["result"]["energy_mwh"] == pytest.approx(180.0)
    assert ahead["forecast_update"]["state"] == "updated"

    rp.at(LIVE_SLOT + timedelta(days=3))
    comp = client.get(
        f"{base}/performance/",
        {"start_date": FIRST.isoformat(), "end_date": FIRST.isoformat()},
    ).json()
    assert comp["days"][0]["reason"] is None
    assert sum(
        h["forecast_energy_mwh"]
        for h in comp["days"][0]["hours"]
        if h["forecast_energy_mwh"] is not None
    ) == pytest.approx(180.0)


def test_settled_refusal_survives_unrelated_edit_and_keys_by_day_fingerprint(
    monkeypatch: pytest.MonkeyPatch,
    settings: LazySettings,
) -> None:
    rp = _seed_plant(monkeypatch, settings)
    rp.morning(LIVE_SLOT)
    issue = rp.issue_on(FIRST)

    withdraw_at = LIVE_SLOT + timedelta(minutes=30)
    run = HostedRun.objects.get(pk=issue.inputs["weather_ids"][0])
    HostedRunWithdrawal.objects.create(
        run=run,
        withdrawn_at=withdraw_at,
        reason="Withdrawn",
        actor=rp.system.admin,
        replacement_state="repair_queued",
    )

    t1 = LIVE_SLOT + timedelta(hours=1)
    start, _ = local_day_bounds(LIVE_SLOT.date(), ZONE)
    rp.outage(start, None, recorded_at=t1, effect="reduced_capacity", panels_mw=60.0)
    rp.at(t1 + timedelta(minutes=1))
    reconcile_forecast_updates(t1 + timedelta(minutes=1))
    state = ForecastUpdateState.objects.get(plant=rp.plant, call_scope="ahead")
    deliver_forecast_update(state.pk, bypass_admission=True)
    state.refresh_from_db()
    assert state.status == ForecastUpdateStatus.REFUSED
    first_fp = state.target_call_fingerprint

    # Unrelated unknown-effect outage stamps dirty mark without changing target_call_fingerprint.
    t2 = t1 + timedelta(minutes=10)
    other_start, _ = local_day_bounds(LIVE_SLOT.date(), ZONE)
    rp.outage(other_start, other_start + timedelta(hours=1), recorded_at=t2, effect="unknown")
    rp.at(t2 + timedelta(minutes=1))
    reconcile_forecast_updates(t2 + timedelta(minutes=1))

    # Settled refusal, forward UI failed notice, and Operations refusal count MUST remain!
    state = ForecastUpdateState.objects.get(plant=rp.plant, call_scope="ahead")
    assert state.status == ForecastUpdateStatus.REFUSED
    assert state.target_call_fingerprint == first_fp
    assert forecast_update_summary(t2 + timedelta(minutes=1))["refused_count"] == 1

    client = Client()
    client.force_login(rp.system.member)
    url = (
        f"/api/tenants/{rp.system.tenant.pk}/regions/{rp.system.region.pk}"
        f"/plants/{rp.plant.pk}/forecast/"
    )
    ahead = client.get(url, {"date": FIRST.isoformat()}).json()
    assert ahead["forecast_update"]["state"] == "failed"

    # MethodIssueRefusal uniqueness allows distinct day_fingerprints for the same call_fingerprint.
    existing_ref = MethodIssueRefusal.objects.get(issue=issue, call_fingerprint=first_fp)
    other_day_fp = "f" * 64 if existing_ref.day_fingerprint != "f" * 64 else "e" * 64
    MethodIssueRefusal.objects.create(
        issue=issue,
        plant=rp.plant,
        call_fingerprint=first_fp,
        day_fingerprint=other_day_fp,
        reason=ForecastUpdateRefusalReason.WEATHER_WITHDRAWN,
        detail="second_day_fp",
        recorded_at=t2 + timedelta(minutes=2),
    )

    # A genuine partial-capacity correction changes target_call_fingerprint and re-queues PENDING.
    t3 = t2 + timedelta(minutes=5)
    rp.outage(start, None, recorded_at=t3, effect="reduced_capacity", panels_mw=40.0)
    rp.at(t3 + timedelta(minutes=1))
    reconcile_forecast_updates(t3 + timedelta(minutes=1))
    state.refresh_from_db()
    assert state.status == ForecastUpdateStatus.PENDING
    assert state.target_call_fingerprint != first_fp


def test_replayed_payloads_and_steps_equal_timely_control_canonically(
    monkeypatch: pytest.MonkeyPatch,
    settings: LazySettings,
) -> None:
    start, _ = local_day_bounds(LIVE_SLOT.date(), ZONE)

    # Timely control plant: outage recorded BEFORE morning issue at LIVE_SLOT.
    timely = _seed_plant(monkeypatch, settings, label="timely", seed_weather=True)
    timely.outage(
        start,
        None,
        recorded_at=LIVE_SLOT - timedelta(hours=1),
        effect="reduced_capacity",
        panels_mw=60.0,
    )
    timely.morning(LIVE_SLOT)

    # Late-corrected plant: morning issues without outage, then outage recorded 2 days later.
    late = _seed_plant(monkeypatch, settings, label="late", seed_weather=False)
    late.morning(LIVE_SLOT)

    late_at = LIVE_SLOT + timedelta(days=2)
    late.outage(start, None, recorded_at=late_at, effect="reduced_capacity", panels_mw=60.0)
    run_at = late_at + timedelta(minutes=5)
    late.at(run_at)
    reconcile_forecast_updates(run_at)
    state = ForecastUpdateState.objects.get(plant=late.plant, call_scope="ahead")
    deliver_forecast_update(state.pk, bypass_admission=True)

    for day in (FIRST, FIRST + timedelta(days=1)):
        timely_issue = timely.issue_on(day)
        late_issue = late.issue_on(day)
        ver = MethodIssueVersion.objects.get(issue=late_issue, version_number=1)

        # Normalize plant-specific configuration id while asserting complete canonical equality
        # of payloads (including provenance.issued_at and provenance.slot_at) and steps!
        assert ver.calculated_at > late_issue.issued_at
        assert ver.committed_at >= ver.calculated_at
        assert ver.payloads["60"]["provenance"]["issued_at"] == late_issue.issued_at.isoformat()
        assert ver.payloads["15"]["provenance"]["issued_at"] == late_issue.issued_at.isoformat()

        assert timely_issue.payloads is not None
        timely_norm = {
            k: {**v, "configuration": {**v["configuration"], "id": 0}}
            for k, v in timely_issue.payloads.items()
        }
        late_norm = {
            k: {**v, "configuration": {**v["configuration"], "id": 0}}
            for k, v in ver.payloads.items()
        }
        assert canonical_json(late_norm) == canonical_json(timely_norm)
        assert canonical_json(ver.steps) == canonical_json(timely_issue.steps)


def test_effective_state_ignores_late_return_redundant_records_and_outside_stops(
    monkeypatch: pytest.MonkeyPatch,
    settings: LazySettings,
) -> None:
    from pyracast.incidents.operations import finish_incident
    from pyracast.method_forecasts.forecast_update_scope import (
        assess_plant_calls,
        call_key_for_issue,
    )

    rp = _seed_plant(monkeypatch, settings)
    day0 = LIVE_SLOT.date()
    day0_start, _ = local_day_bounds(day0, ZONE)
    open_loss = rp.outage(
        day0_start,
        None,
        recorded_at=LIVE_SLOT - timedelta(hours=1),
        effect="reduced_capacity",
        panels_mw=60.0,
    )
    rp.morning(LIVE_SLOT)
    day1_issue = rp.issue_on(FIRST)
    day1_key = call_key_for_issue(day1_issue, ZONE)

    # 1. Close the open partial loss on FIRST + 2 days (after Day 1 call's target horizon FIRST+1).
    # Effective capacity on every day through FIRST+1 is IDENTICAL (60 MW)!
    return_day = FIRST + timedelta(days=2)
    return_at, _ = local_day_bounds(return_day, ZONE)
    close_at = return_at + timedelta(hours=1)
    rp.at(close_at)
    open_loss.refresh_from_db()
    finish_incident(
        WorkspaceMember(rp.system.member),
        rp.system.tenant.pk,
        rp.system.region.pk,
        rp.plant.pk,
        incident_id=open_loss.pk,
        expected_revision=open_loss.revision,
        ends_at=return_at,
    )
    due_after_close = assess_plant_calls(rp.plant, close_at + timedelta(seconds=10)).due
    assert day1_key not in {item.call_key for item in due_after_close}

    # 2. Add a redundant overlapping partial loss (80 MW when 60 MW already governs the same days).
    redundant_at = close_at + timedelta(minutes=5)
    rp.outage(
        day0_start,
        return_at,
        recorded_at=redundant_at,
        effect="reduced_capacity",
        panels_mw=80.0,
    )
    due_after_redundant = assess_plant_calls(rp.plant, redundant_at + timedelta(seconds=10)).due
    assert day1_key not in {item.call_key for item in due_after_redundant}

    # 3. Add a disjoint full stop AFTER Day 1 call's meter window (on FIRST + 1).
    disjoint_start, disjoint_end = local_day_bounds(FIRST + timedelta(days=1), ZONE)
    disjoint_at = disjoint_end + timedelta(hours=1)
    rp.outage(disjoint_start, disjoint_end, recorded_at=disjoint_at, effect="plant_stopped")
    due_after_disjoint = assess_plant_calls(rp.plant, disjoint_at + timedelta(seconds=10)).due
    assert day1_key not in {item.call_key for item in due_after_disjoint}

    # 4. Add a stop INSIDE Day 1 call's meter window (on HISTORY_DAYS[-1]): MUST become due!
    meter_stop_start, meter_stop_end = local_day_bounds(HISTORY_DAYS[-1], ZONE)
    inside_at = disjoint_at + timedelta(minutes=5)
    rp.outage(meter_stop_start, meter_stop_end, recorded_at=inside_at, effect="plant_stopped")
    due_after_inside = assess_plant_calls(rp.plant, inside_at + timedelta(seconds=10)).due
    assert day1_key in {item.call_key for item in due_after_inside}


def test_one_day_historical_loss_with_over_31_unchanged_live_days_needs_no_confirmation(
    monkeypatch: pytest.MonkeyPatch,
    settings: LazySettings,
) -> None:
    from pyracast.incidents.models import OutageEffect, PlantIncident
    from pyracast.method_forecasts.forecast_update_impact import (
        LARGE_UPDATE_CONFIRMATION_THRESHOLD,
        incident_impact_for_write,
    )

    rp = _seed_plant(monkeypatch, settings)
    rp.morning(LIVE_SLOT)
    template = rp.issue_on(FIRST)

    # Clone 36 consecutive live issued days (FIRST + 2 .. FIRST + 37) so >31 live days follow FIRST.
    extras: list[MethodIssue] = []
    for offset in range(2, 38):
        day = FIRST + timedelta(days=offset)
        slot = LIVE_SLOT + timedelta(days=offset)
        extras.append(
            MethodIssue(
                plant=rp.plant,
                configuration=template.configuration,
                capacity=template.capacity,
                facts=template.facts,
                version=template.version,
                slot_at=slot,
                reference_at=slot,
                target_date=day,
                cutoff_at=template.cutoff_at + timedelta(days=offset),
                issued_at=slot,
                mode="paid",
                origin=template.origin,
                status=template.status,
                inputs={**template.inputs, "target_days": [day.isoformat()]},
                diagnostics=template.diagnostics,
                payloads=template.payloads,
                outage_scenarios=template.outage_scenarios,
                steps=template.steps,
                stages=template.stages,
            )
        )
    MethodIssue.objects.bulk_create(extras)

    # Record a 1-day partial loss on FIRST + 2 days (after the 2026-11-30 capacity row),
    # leaving 35 unchanged live days following it whose restored DatedFacts gets a new first_day!
    loss_day = FIRST + timedelta(days=2)
    loss_start, loss_end = local_day_bounds(loss_day, ZONE)
    read_at = LIVE_SLOT + timedelta(days=60)
    rp.at(read_at)
    proposed = PlantIncident(
        plant=rp.plant,
        declared_configuration_id=rp.configuration.pk,
        kind="other",
        title="One-day loss",
        notes="",
        starts_at=loss_start,
        ends_at=loss_end,
        effect=OutageEffect.REDUCED_CAPACITY,
        stations_out=[],
        available_dc_mw=60.0,
    )
    impact = incident_impact_for_write(rp.plant, proposed, read_at)
    assert impact.changed_days == 1
    assert impact.changed_days <= LARGE_UPDATE_CONFIRMATION_THRESHOLD
    assert impact.first_date == loss_day
    assert impact.last_date == loss_day

    # Public POST /outages/ without confirm_large_update must succeed (HTTP 201), not 409!
    client = Client()
    client.force_login(rp.system.member)
    url = (
        f"/api/tenants/{rp.system.tenant.pk}/regions/{rp.system.region.pk}"
        f"/plants/{rp.plant.pk}/outages/"
    )
    resp = client.post(
        url,
        {
            "kind": "other",
            "title": "One-day loss",
            "notes": "",
            "starts_at": loss_start.isoformat(),
            "ends_at": loss_end.isoformat(),
            "effect": "reduced_capacity",
            "stations_out": [],
            "available_dc_mw": 60.0,
        },
        content_type="application/json",
    )
    assert resp.status_code == 201, resp.content


def test_mounting_only_and_station_layout_capacity_changes_stamp_dirty_mark(
    monkeypatch: pytest.MonkeyPatch,
    settings: LazySettings,
) -> None:
    from dataclasses import replace

    from pyracast.method_forecasts.capacity_save import revise_plant_declaration, save_capacity
    from pyracast.plants.capacity import Correct, capacity_rows, latest_capacity
    from pyracast.plants.models import MountingType
    from pyracast.plants.parameters import PlantParameters

    rp = _seed_plant(monkeypatch, settings)
    rp.morning(LIVE_SLOT)
    rp.plant.refresh_from_db()
    assert rp.plant.forecast_updates_dirty_since is None

    # 1. Mounting-only change (tracking -> fixed) with identical MW limits must stamp dirty_since.
    t1 = LIVE_SLOT + timedelta(hours=1)
    rp.at(t1)
    config = rp.configuration
    params = PlantParameters(
        name=rp.plant.name,
        production_start=config.production_start,
        measurement_basis=config.measurement_basis,
    )
    revise_plant_declaration(
        WorkspaceMember(rp.system.member),
        rp.system.tenant.pk,
        rp.system.region.pk,
        rp.plant.pk,
        params,
        expected_revision=rp.plant.parameters_revision,
        mounting_type=MountingType.FIXED,
    )
    rp.plant.refresh_from_db()
    assert rp.plant.forecast_updates_dirty_since == t1

    # Clear dirty mark via sweep, then change only inverter_station_count (same DC/export/AC MW).
    t2 = t1 + timedelta(minutes=5)
    rp.at(t2)
    reconcile_forecast_updates(t2)
    rp.plant.refresh_from_db()
    assert rp.plant.forecast_updates_dirty_since is None

    t3 = t2 + timedelta(minutes=5)
    rp.at(t3)
    latest = latest_capacity(rp.plant.pk, as_of=t3)
    assert latest is not None
    rows = capacity_rows(latest)
    updated_row = replace(rows[-1], inverter_station_count=12)
    save_capacity(
        WorkspaceMember(rp.system.member),
        rp.system.tenant.pk,
        rp.system.region.pk,
        rp.plant.pk,
        latest.revision,
        Correct(updated_row),
    )
    rp.plant.refresh_from_db()
    assert rp.plant.forecast_updates_dirty_since == t3


def test_history_start_moves_in_both_directions_refuse_without_crashing_reconcile(
    monkeypatch: pytest.MonkeyPatch,
    settings: LazySettings,
) -> None:
    from dataclasses import replace

    from pyracast.method_forecasts.capacity_save import save_capacity
    from pyracast.plants.capacity import Add, Correct, capacity_rows, latest_capacity
    from pyracast.plants.models import MethodIssueRefusal, PlantConfiguration

    # Direction 1: Adding an earlier capacity entry moves history_start earlier than issued rows.
    rp1 = _seed_plant(monkeypatch, settings, label="r9_earlier", seed_weather=True)
    # rp1.facts.history_from is already 2025-11-01; start initial capacity at 2026-11-24.
    replace_rows(
        PlantConfiguration.objects.filter(pk=rp1.configuration.pk),
        production_start=date(2026, 11, 15),
    )
    rp1.configuration.refresh_from_db()
    cap0 = latest_capacity(rp1.plant.pk, as_of=LIVE_SLOT)
    assert cap0 is not None
    row0 = capacity_rows(cap0)[-1]
    rp1.capacity(
        (replace(row0, entry=1, first_day=date(2026, 11, 24)),), LIVE_SLOT - timedelta(days=2)
    )
    rp1.morning(LIVE_SLOT)

    # Second dirty plant that must still be reconciled cleanly alongside rp1.
    rp2 = _seed_plant(monkeypatch, settings, label="r9_other", seed_weather=False)
    rp2.morning(LIVE_SLOT)

    t1 = LIVE_SLOT + timedelta(hours=1)
    rp1.at(t1)
    cap1 = latest_capacity(rp1.plant.pk, as_of=t1)
    assert cap1 is not None
    r1_row = capacity_rows(cap1)[0]
    save_capacity(
        WorkspaceMember(rp1.system.member),
        rp1.system.tenant.pk,
        rp1.system.region.pk,
        rp1.plant.pk,
        cap1.revision,
        Add(replace(r1_row, first_day=date(2026, 11, 20), dc_capacity_mw=95.0)),
    )
    start_other, _ = local_day_bounds(LIVE_SLOT.date(), ZONE)
    rp2.outage(start_other, None, recorded_at=t1, effect="reduced_capacity", panels_mw=60.0)

    sweep1 = t1 + timedelta(minutes=1)
    rp1.at(sweep1)
    reconcile_forecast_updates(sweep1)

    state1 = ForecastUpdateState.objects.get(plant=rp1.plant, call_scope="ahead")
    assert state1.status == ForecastUpdateStatus.REFUSED
    assert state1.last_error == ForecastUpdateRefusalReason.HISTORY_START_CHANGED
    assert MethodIssueRefusal.objects.filter(
        plant=rp1.plant, reason=ForecastUpdateRefusalReason.HISTORY_START_CHANGED
    ).exists()
    assert ForecastUpdateState.objects.filter(
        plant=rp2.plant, status=ForecastUpdateStatus.PENDING
    ).exists()

    # Direction 2: Moving the first capacity entry forward PAST an existing target day (FIRST).
    rp3 = _seed_plant(monkeypatch, settings, label="r9_later", seed_weather=False)
    cap3_init = latest_capacity(rp3.plant.pk, as_of=LIVE_SLOT)
    assert cap3_init is not None
    rp3.capacity(
        (replace(capacity_rows(cap3_init)[-1], entry=1, first_day=date(2026, 11, 24)),),
        LIVE_SLOT - timedelta(days=2),
    )
    rp3.morning(LIVE_SLOT)
    t2 = LIVE_SLOT + timedelta(days=5)
    rp3.at(t2)
    replace_rows(
        PlantConfiguration.objects.filter(pk=rp3.configuration.pk),
        production_start=date(2026, 11, 15),
    )
    cap3 = latest_capacity(rp3.plant.pk, as_of=t2)
    assert cap3 is not None
    r3_row = capacity_rows(cap3)[0]
    save_capacity(
        WorkspaceMember(rp3.system.member),
        rp3.system.tenant.pk,
        rp3.system.region.pk,
        rp3.plant.pk,
        cap3.revision,
        Correct(replace(r3_row, first_day=FIRST + timedelta(days=3))),
    )
    sweep2 = t2 + timedelta(minutes=1)
    rp3.at(sweep2)
    reconcile_forecast_updates(sweep2)

    state3 = ForecastUpdateState.objects.get(plant=rp3.plant, call_scope="ahead")
    assert state3.status == ForecastUpdateStatus.REFUSED
    assert state3.last_error == ForecastUpdateRefusalReason.HISTORY_START_CHANGED


def test_eligibility_and_publication_recheck_location_and_approval(
    monkeypatch: pytest.MonkeyPatch,
    settings: LazySettings,
) -> None:
    from pyracast.incidents.models import OutageEffect, PlantIncident
    from pyracast.method_forecasts import issue as issue_mod
    from pyracast.method_forecasts.forecast_update_impact import incident_impact_for_write
    from pyracast.method_forecasts.forecast_update_scope import assess_plant_calls
    from pyracast.regions.models import Region, RegionStatus
    from tests.support.forecast_replay import rewrite

    # Part A: A round made after first light judges its past day too, so it is updated.
    rp = _seed_plant(monkeypatch, settings, label="r10_elig", seed_weather=True)
    rp.morning(LIVE_SLOT)
    first_issue = rp.issue_on(FIRST)
    rewrite(first_issue, issued_at=first_issue.cutoff_at + timedelta(minutes=1))
    later = LIVE_SLOT + timedelta(days=3)
    rp.at(later)
    start, _ = local_day_bounds(FIRST, ZONE)
    proposed = PlantIncident(
        plant=rp.plant,
        declared_configuration_id=rp.configuration.pk,
        kind="other",
        title="Check eligibility",
        notes="",
        starts_at=start,
        ends_at=None,
        effect=OutageEffect.REDUCED_CAPACITY,
        stations_out=[],
        available_dc_mw=60.0,
    )
    impact = incident_impact_for_write(rp.plant, proposed, later)
    assert impact.first_date == FIRST
    assert impact.changed_days == 2

    # Region awaiting reapproval must exclude all issues from eligibility.
    Region.objects.filter(pk=rp.system.region.pk).update(revision=rp.system.region.revision + 1)
    rp.plant.region.refresh_from_db()
    assert incident_impact_for_write(rp.plant, proposed, later).changed_days == 0
    assert assess_plant_calls(rp.plant, later).due == ()

    # Part B: Approval withdrawal DURING delivery must preserve the obligation.
    day0_start, _ = local_day_bounds(LIVE_SLOT.date(), ZONE)
    rp_app = _seed_plant(monkeypatch, settings, label="r10_approval", seed_weather=False)
    rp_app.morning(LIVE_SLOT)
    t_app = LIVE_SLOT + timedelta(hours=1)
    rp_app.outage(day0_start, None, recorded_at=t_app, effect="reduced_capacity", panels_mw=60.0)
    rp_app.at(t_app + timedelta(minutes=1))
    reconcile_forecast_updates(t_app + timedelta(minutes=1))
    state_app = ForecastUpdateState.objects.get(plant=rp_app.plant, call_scope="ahead")

    real_forecast = issue_mod.forecast

    def withdraw_approval_during_fit(
        calculation: Calculation, prepared: Prepared, asked: tuple[date, ...]
    ) -> MethodOutput:
        result = real_forecast(calculation, prepared, asked)
        Region.objects.filter(pk=rp_app.system.region.pk).update(status=RegionStatus.PENDING)
        return result

    with monkeypatch.context() as mp:
        mp.setattr(issue_mod, "forecast", withdraw_approval_during_fit)
        deliver_forecast_update(state_app.pk, bypass_admission=True)

    assert not MethodIssueVersion.objects.filter(plant=rp_app.plant).exists()
    state_app.refresh_from_db()
    assert state_app.status == ForecastUpdateStatus.PENDING
    assert state_app.attempts == 0
    assert state_app.lease_token is None
    assert not MethodIssueRefusal.objects.filter(plant=rp_app.plant).exists()

    # Part C: Location move DURING delivery must write zero versions for forward issues & clear.
    rp_loc = _seed_plant(monkeypatch, settings, label="r10_location", seed_weather=False)
    rp_loc.morning(LIVE_SLOT)
    t_loc = LIVE_SLOT + timedelta(hours=1)
    rp_loc.outage(day0_start, None, recorded_at=t_loc, effect="reduced_capacity", panels_mw=60.0)
    rp_loc.at(t_loc + timedelta(minutes=1))
    reconcile_forecast_updates(t_loc + timedelta(minutes=1))
    state_loc = ForecastUpdateState.objects.get(plant=rp_loc.plant, call_scope="ahead")

    def move_location_during_fit(
        calculation: Calculation, prepared: Prepared, asked: tuple[date, ...]
    ) -> MethodOutput:
        result = real_forecast(calculation, prepared, asked)
        Region.objects.filter(pk=rp_loc.system.region.pk).update(latitude=40.5, longitude=36.5)
        return result

    with monkeypatch.context() as mp:
        mp.setattr(issue_mod, "forecast", move_location_during_fit)
        deliver_forecast_update(state_loc.pk, bypass_admission=True)

    assert not MethodIssueVersion.objects.filter(plant=rp_loc.plant).exists()
    assert not ForecastUpdateState.objects.filter(pk=state_loc.pk).exists()
    assert MethodIssue.objects.filter(plant=rp_loc.plant).exists()


def test_a_brief_table_lock_does_not_empty_a_single_test_cycle(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    rp = _seed_plant(monkeypatch, settings)
    rp.morning()
    start, _ = local_day_bounds(LIVE_SLOT.date(), ZONE)
    now = LIVE_SLOT + HOUR
    rp.outage(start, None, recorded_at=now, effect="reduced_capacity", panels_mw=60)

    def lock_issues_as_vacuum_does() -> None:
        with connection.cursor() as cursor:
            cursor.execute(f"LOCK TABLE {MethodIssue._meta.db_table} IN ACCESS EXCLUSIVE MODE")

    _, wrote = behind_open_transaction(
        lock_issues_as_vacuum_does,
        lambda: reconcile_forecast_updates(now),
        expect_waiter="blocks",
    )

    assert wrote
    assert ForecastUpdateState.objects.filter(plant=rp.plant, call_scope="ahead").exists()


def test_location_review_suspends_the_original_obligation_until_approval(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    from pyracast.method_forecasts.forecast_update_reconcile import (
        overdue_forecast_update_region_ids,
    )
    from pyracast.plants.approval import ReviewSnapshot, mark_location_error
    from tests.support.approvals import approve_region

    rp = _seed_plant(monkeypatch, settings)
    rp.morning()
    region = rp.system.region
    region.refresh_from_db()
    start, _ = local_day_bounds(LIVE_SLOT.date(), ZONE)
    now = LIVE_SLOT + HOUR
    rp.outage(start, None, recorded_at=now, effect="reduced_capacity", panels_mw=60)
    rp.plant.refresh_from_db()
    original = rp.plant.forecast_updates_dirty_since
    assert original is not None
    mark_location_error(
        rp.system.admin,
        region.pk,
        reason="Check location",
        seen=ReviewSnapshot(region.status, region.revision),
    )
    later = now + HOUR
    rp.at(later)
    reconcile_forecast_updates(later)
    rp.plant.refresh_from_db()
    assert rp.plant.forecast_updates_dirty_since == original
    assert region.pk not in overdue_forecast_update_region_ids(later)
    assert forecast_update_summary(later)["dirty_plants_count"] == 0
    client = Client()
    client.force_login(rp.system.member)
    path = f"/api/tenants/{region.tenant_id}/regions/{region.pk}/plants/{rp.plant.pk}/forecast/"
    assert (
        client.get(path, {"date": FIRST.isoformat()}).json()["forecast_update"]["state"] == "failed"
    )
    approve_region(rp.system.admin, region.pk, later, verified_market_code=False)
    rp.plant.refresh_from_db()
    assert rp.plant.forecast_updates_dirty_since == original
    reconcile_forecast_updates(later)
    state = ForecastUpdateState.objects.get(plant=rp.plant, call_scope="ahead")
    deliver_forecast_update(state.pk, bypass_admission=True)
    assert MethodIssueVersion.objects.get(issue=rp.issue_on(FIRST)).payloads["60"][
        "energy_mwh"
    ] == pytest.approx(180)


def test_reactivating_a_basis_rediscovers_history_only_in_its_own_workspace(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    from dataclasses import replace

    from django.db import transaction

    from pyracast.plants.models import MeasurementBasis
    from pyracast.plants.operations import activate_configuration
    from pyracast.plants.parameters import PlantParameters

    rp = _seed_plant(monkeypatch, settings, label="reactivate")
    other = _seed_plant(monkeypatch, settings, label="neighbour", seed_weather=False)
    rp.morning()
    other.morning()
    start, _ = local_day_bounds(LIVE_SLOT.date(), ZONE)
    now = LIVE_SLOT + HOUR
    rp.outage(start, None, recorded_at=now, effect="reduced_capacity", panels_mw=60)
    params = PlantParameters.of(rp.plant.name, rp.configuration)
    with transaction.atomic():
        activate_configuration(
            rp.system.admin,
            rp.plant,
            rp.system.region,
            replace(params, measurement_basis=MeasurementBasis.AC_GENERATION),
        )
    reconcile_forecast_updates(now)
    rp.plant.refresh_from_db()
    assert rp.plant.forecast_updates_dirty_since is None
    with transaction.atomic():
        activate_configuration(rp.system.admin, rp.plant, rp.system.region, params)
    rp.plant.refresh_from_db()
    assert rp.plant.forecast_updates_dirty_since == now
    other.plant.refresh_from_db()
    assert other.plant.forecast_updates_dirty_since is None
    reconcile_forecast_updates(now)
    assert ForecastUpdateState.objects.filter(plant=rp.plant, call_scope="ahead").exists()
    assert not ForecastUpdateState.objects.filter(plant=other.plant).exists()


def test_later_invalid_station_does_not_change_an_earlier_call_target(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    from pyracast.incidents.models import IncidentRevision
    from pyracast.method_forecasts.forecast_update_scope import (
        assess_plant_calls,
        assess_single_call,
        call_key_for_issue,
        due_call_keys,
    )

    rp = _seed_plant(monkeypatch, settings)
    rp.morning()
    slot = LIVE_SLOT + timedelta(days=2)
    rp.named_runs(FIRST + timedelta(days=2), (Member.ICON_GLOBAL, Member.GFS), slot - HOUR)
    rp.named_runs(FIRST + timedelta(days=3), (Member.ICON_GLOBAL, Member.GFS), slot - HOUR)
    rp.morning(slot)
    now = slot + timedelta(days=1)
    start, _ = local_day_bounds(LIVE_SLOT.date(), ZONE)
    rp.outage(start, None, recorded_at=now, effect="reduced_capacity", panels_mw=60)
    later, _ = local_day_bounds(FIRST + timedelta(days=2), ZONE)
    loss = rp.outage(later, None, recorded_at=now, effect="reduced_capacity", panels_mw=50)
    rev = IncidentRevision.objects.get(incident=loss)
    replace_rows(
        IncidentRevision.objects.filter(pk=rev.pk),
        snapshot={**rev.snapshot, "effect": "stations_out", "stations_out": [11]},
    )
    ForecastUpdateState.objects.filter(plant=rp.plant).delete()
    rp.plant.refresh_from_db()
    key = call_key_for_issue(rp.issue_on(FIRST), ZONE)
    early = assess_single_call(rp.plant, key, now)
    assert early is not None
    result = assess_plant_calls(rp.plant, now)
    assert early in result.due
    assert (key.reference_at, key.slot_at, key.call_scope) in due_call_keys(rp.plant, now)
    reconcile_forecast_updates(now)
    rp.plant.refresh_from_db()
    assert rp.plant.forecast_updates_dirty_since is not None
    assert not ForecastUpdateState.objects.filter(
        plant=rp.plant, slot_at=slot, call_scope="ahead"
    ).exists()
    state = ForecastUpdateState.objects.get(plant=rp.plant, slot_at=LIVE_SLOT, call_scope="ahead")
    deliver_forecast_update(state.pk, bypass_admission=True)
    assert (
        MethodIssueVersion.objects.get(issue=rp.issue_on(FIRST)).call_fingerprint
        == early.target_call_fingerprint
    )
    rp.cancel(loss, now + HOUR)
    reconcile_forecast_updates(now + HOUR)
    rp.plant.refresh_from_db()
    assert type(rp.plant).objects.get(pk=rp.plant.pk).forecast_updates_dirty_since is None
    assert ForecastUpdateState.objects.filter(
        plant=rp.plant, slot_at=slot, call_scope="ahead"
    ).exists()


def test_retry_is_dated_and_only_a_new_sibling_target_reopens_failure(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    from unittest.mock import patch

    rp = _seed_plant(monkeypatch, settings)
    rp.morning()
    start, _ = local_day_bounds(LIVE_SLOT.date(), ZONE)
    now = LIVE_SLOT + timedelta(hours=1)
    rp.outage(start, None, recorded_at=now, effect="reduced_capacity", panels_mw=60)
    reconcile_forecast_updates(now)
    state = ForecastUpdateState.objects.get(plant=rp.plant, call_scope="ahead")
    original = state.target_issues
    fp = state.target_call_fingerprint
    client = Client()
    client.force_login(rp.system.member)
    url = (
        f"/api/tenants/{rp.system.tenant.pk}/regions/{rp.system.region.pk}"
        f"/plants/{rp.plant.pk}/forecast/"
    )
    with patch("pyracast.method_forecasts.issue.forecast", side_effect=TimeoutError):
        for attempt in range(5):
            rp.at(now)
            deliver_forecast_update(state.pk, bypass_admission=True)
            state.refresh_from_db()
            response = client.get(url, {"date": FIRST.isoformat()})
            update = response.json()["forecast_update"]
            assert update["state"] == "failed"
            assert update["updated_at"] == rp.issue_on(FIRST).issued_at.isoformat().replace(
                "+00:00", "Z"
            )
            if attempt < 4:
                assert response["Retry-After"] == str(60 * 2**attempt)
                now = state.available_at
            else:
                assert not response.has_header("Retry-After")
    now += timedelta(minutes=1)
    rp.outage(start, start + timedelta(hours=1), recorded_at=now, effect="unknown")
    reconcile_forecast_updates(now)
    state.refresh_from_db()
    assert state.status == ForecastUpdateStatus.FAILED
    assert state.last_error == "TimeoutError"
    assert state.attempts == 5
    assert forecast_update_summary(now)["failed_count"] == 1
    now += timedelta(minutes=1)
    rp.outage(start + 2 * HOUR, start + 3 * HOUR, recorded_at=now, effect="unknown")
    sibling, _ = local_day_bounds(FIRST, ZONE)
    now = sibling + timedelta(hours=4)
    rp.outage(sibling, sibling + timedelta(hours=2), recorded_at=now)
    reconcile_forecast_updates(now)
    state.refresh_from_db()
    assert state.target_call_fingerprint == fp
    assert state.target_issues != original
    assert state.status == ForecastUpdateStatus.PENDING
    assert state.attempts == 0
    assert state.due_since == now
    assert forecast_update_summary(now)["failed_count"] == 0


@pytest.mark.parametrize(
    "change", ["approval", "basis", "weather", "lease", "lease_during_probe", "sibling"]
)
def test_final_guard_discards_changes_after_assessment(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings, change: str
) -> None:
    from dataclasses import replace
    from datetime import datetime

    from django.db import transaction

    from pyracast.method_forecasts import forecast_update_runtime as runtime
    from pyracast.method_forecasts.forecast_update_observation import Observation, observe
    from pyracast.method_forecasts.forecast_update_scope import CallKey, DueCall, assess_single_call
    from pyracast.plants.approval import ReviewSnapshot, mark_location_error
    from pyracast.plants.models import MeasurementBasis, Plant
    from pyracast.plants.operations import activate_configuration
    from pyracast.plants.parameters import PlantParameters
    from tests.support.approvals import approve_region
    from tests.support.forecast_replay import hourly_method

    rp = _seed_plant(monkeypatch, settings)
    rp.morning()
    start, _ = local_day_bounds(LIVE_SLOT.date(), ZONE)
    sibling, _ = local_day_bounds(FIRST, ZONE)
    now = sibling + 4 * HOUR
    rp.outage(start, None, recorded_at=now, effect="reduced_capacity", panels_mw=60)
    reconcile_forecast_updates(now)
    state = ForecastUpdateState.objects.get(plant=rp.plant, call_scope="ahead")
    if change == "approval":
        rp.issue_with(hourly_method(VERSION, None, status_on={FIRST: "short_meter_history"}))
    calls = 0

    def moved(plant: Plant, key: CallKey, at: datetime) -> DueCall | None:
        nonlocal calls
        calls += 1
        result = assess_single_call(plant, key, at)
        if calls == 2:
            if change == "approval":
                region = rp.system.region
                region.refresh_from_db()
                mark_location_error(
                    rp.system.admin,
                    region.pk,
                    reason="Review location",
                    seen=ReviewSnapshot(region.status, region.revision),
                )
            elif change == "basis":
                params = PlantParameters.of(rp.plant.name, rp.configuration)
                with transaction.atomic():
                    activate_configuration(
                        rp.system.admin,
                        rp.plant,
                        rp.system.region,
                        replace(params, measurement_basis=MeasurementBasis.AC_GENERATION),
                    )
            elif change == "weather":
                HostedRunWithdrawal.objects.create(
                    run_id=rp.issue_on(FIRST).inputs["weather_ids"][0],
                    withdrawn_at=at,
                    actor=rp.system.admin,
                    reason="Withdrawn",
                    replacement_state="repair_queued",
                )
            elif change == "lease":
                state.refresh_from_db()
                assert state.lease_expires_at is not None
                rp.at(state.lease_expires_at)
            elif change == "sibling":
                rp.outage(sibling, sibling + HOUR, recorded_at=now)
        return result

    def expire_during_probe(plant: Plant, at: datetime) -> Observation:
        checked = observe(plant, at)
        if calls == 2:
            state.refresh_from_db()
            assert state.lease_expires_at is not None
            rp.at(state.lease_expires_at)
        return checked

    with monkeypatch.context() as mp:
        if change == "lease_during_probe":
            mp.setattr(runtime, "observe", expire_during_probe)
        mp.setattr(runtime, "assess_single_call", moved)
        deliver_forecast_update(state.pk, bypass_admission=True)
    assert calls == 2
    assert not MethodIssueVersion.objects.filter(plant=rp.plant).exists()
    assert not MethodIssueRefusal.objects.filter(plant=rp.plant).exists()
    state.refresh_from_db()
    if change in ("lease", "lease_during_probe"):
        assert state.status == ForecastUpdateStatus.RUNNING
        assert state.lease_token is not None
        assert state.lease_expires_at is not None
        reconcile_forecast_updates(state.lease_expires_at)
        state.refresh_from_db()
    else:
        assert state.attempts == 0
    assert state.status == ForecastUpdateStatus.PENDING
    assert state.lease_token is None
    if change == "weather":
        deliver_forecast_update(state.pk, bypass_admission=True)
        state.refresh_from_db()
        assert state.last_error == "weather_withdrawn"
        return
    if change == "basis":
        reconcile_forecast_updates(now)
        assert not ForecastUpdateState.objects.filter(pk=state.pk).exists()
        return
    if change == "approval":
        region = rp.system.region
        approve_region(rp.system.admin, region.pk, now, verified_market_code=False)
        rp.issue_with(_dc_scaled_method)
    reconcile_forecast_updates(now)
    deliver_forecast_update(state.pk, bypass_admission=True)
    assert MethodIssueVersion.objects.filter(plant=rp.plant).count() == 2
    assert not ForecastUpdateState.objects.filter(pk=state.pk).exists()


def test_a_forecast_deleted_during_its_update_ends_the_round_without_a_failure(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    from datetime import datetime

    from pyracast.method_forecasts import forecast_update_runtime as runtime
    from pyracast.method_forecasts.forecast_update_scope import CallKey, DueCall, assess_single_call
    from pyracast.plants.models import Plant
    from tests.support.forecast_deletion import remove_live

    rp = _seed_plant(monkeypatch, settings)
    rp.morning()
    start, _ = local_day_bounds(LIVE_SLOT.date(), ZONE)
    now = local_day_bounds(SECOND, ZONE)[0] + 4 * HOUR
    rp.outage(start, None, recorded_at=now, effect="reduced_capacity", panels_mw=60)
    reconcile_forecast_updates(now)
    state = ForecastUpdateState.objects.get(plant=rp.plant, call_scope="ahead")
    gone, stays = rp.issue_on(FIRST), rp.issue_on(SECOND)
    assert [pk for pk, _day in state.target_issues] == [gone.pk, stays.pk]
    # Something else had already asked for a new look at the plant.
    Plant.objects.filter(pk=rp.plant.pk).update(forecast_updates_dirty_since=now)
    looks = 0

    def deleted_after_the_last_look(plant: Plant, key: CallKey, at: datetime) -> DueCall | None:
        nonlocal looks
        looks += 1
        result = assess_single_call(plant, key, at)
        if looks == 2:
            remove_live(rp.plant, FIRST, FIRST, by=rp.system.admin, now=now)
        return result

    with monkeypatch.context() as mp:
        mp.setattr(runtime, "assess_single_call", deleted_after_the_last_look)
        deliver_forecast_update(state.pk, bypass_admission=True)
    assert looks == 2
    assert not MethodIssue.objects.filter(pk=gone.pk).exists()
    assert not MethodIssueVersion.objects.exists()
    state.refresh_from_db()
    assert (state.status, state.attempts, state.last_error) == ("pending", 0, "")
    reconcile_forecast_updates(now)
    deliver_forecast_update(state.pk, bypass_admission=True)
    assert list(MethodIssueVersion.objects.values_list("issue", flat=True)) == [stays.pk]
    assert not ForecastUpdateState.objects.filter(pk=state.pk).exists()


def test_restore_wakes_history_and_resumes_its_lease_without_changing_age(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    from pyracast.method_forecasts.background_admission import ready_forecast_updates
    from pyracast.trash import restore_region, trash_region

    rp = _seed_plant(monkeypatch, settings)
    rp.morning()
    start, _ = local_day_bounds(LIVE_SLOT.date(), ZONE)
    now = LIVE_SLOT + HOUR
    rp.outage(start, None, recorded_at=now, effect="reduced_capacity", panels_mw=60)
    reconcile_forecast_updates(now)
    row = ForecastUpdateState.objects.get(plant=rp.plant, call_scope="ahead")
    scope = WorkspaceMember(rp.system.member), rp.system.tenant.pk, rp.system.region.pk
    trash_region(*scope)
    later = now + HOUR
    rp.at(later)
    assert not ready_forecast_updates(later, ForecastUpdateLane.FORWARD).exists()
    deliver_forecast_update(row.pk, bypass_admission=True)
    row.refresh_from_db()
    assert row.attempts == 0
    assert forecast_update_summary(later)["due_count"] == 0
    restore_region(*scope)
    rp.plant.refresh_from_db()
    assert rp.plant.forecast_updates_dirty_since == later
    reconcile_forecast_updates(later)
    row.refresh_from_db()
    assert row.due_since == now
    assert ready_forecast_updates(later, ForecastUpdateLane.FORWARD).filter(pk=row.pk).exists()
    deliver_forecast_update(row.pk, bypass_admission=True)
    assert MethodIssueVersion.objects.filter(plant=rp.plant).count() == 2


def test_reverting_a_change_during_delivery_leaves_no_pending_figure(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    from unittest.mock import patch

    from pyracast.method_forecasts import issue

    rp = _seed_plant(monkeypatch, settings)
    rp.morning()
    start, _ = local_day_bounds(LIVE_SLOT.date(), ZONE)
    now = LIVE_SLOT + HOUR
    loss = rp.outage(start, None, recorded_at=now, effect="reduced_capacity", panels_mw=60)
    reconcile_forecast_updates(now)
    row = ForecastUpdateState.objects.get(plant=rp.plant, call_scope="ahead")
    client = Client()
    client.force_login(rp.system.member)
    url = (
        f"/api/tenants/{rp.system.tenant.pk}/regions/{rp.system.region.pk}"
        f"/plants/{rp.plant.pk}/forecast/"
    )
    query = {"date": FIRST.isoformat()}
    assert client.get(url, query).json()["forecast_update"]["state"] == "updating"

    during_fit: list[str] = []

    def revert(
        calculation: Calculation, prepared: Prepared, asked: tuple[date, ...]
    ) -> MethodOutput:
        inputs = for_days(prepared, asked)
        rp.cancel(loss, now + timedelta(seconds=1))
        reconcile_forecast_updates(now + timedelta(seconds=1))
        row.refresh_from_db()
        during_fit.append(row.status)
        return _dc_scaled_method(inputs)

    with patch.object(issue, "forecast", revert):
        deliver_forecast_update(row.pk, bypass_admission=True)
    assert during_fit == [ForecastUpdateStatus.RUNNING]
    assert client.get(url, query).json()["forecast_update"]["state"] == "none"
    reconcile_forecast_updates(now + timedelta(seconds=2))
    assert not ForecastUpdateState.objects.filter(plant=rp.plant).exists()
    assert not MethodIssueVersion.objects.filter(plant=rp.plant).exists()


def test_worker_refunds_an_obsolete_target_before_fitting_and_survives_a_write_failure(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    from unittest.mock import patch

    from django.db import OperationalError

    rp = _seed_plant(monkeypatch, settings)
    rp.morning()
    start, _ = local_day_bounds(LIVE_SLOT.date(), ZONE)
    now = LIVE_SLOT + HOUR
    rp.outage(start, None, recorded_at=now, effect="reduced_capacity", panels_mw=60)
    reconcile_forecast_updates(now)
    row = ForecastUpdateState.objects.get(plant=rp.plant, call_scope="ahead")
    changed = now + timedelta(seconds=1)
    with patch("pyracast.orchestration.background.wake_forward_forecast_updates"):
        rp.outage(start, None, recorded_at=changed, effect="reduced_capacity", panels_mw=45)
    with patch("pyracast.method_forecasts.issue.forecast") as fit:
        deliver_forecast_update(row.pk, bypass_admission=True)
        fit.assert_not_called()
    row.refresh_from_db()
    assert row.due_since == changed
    assert row.attempts == 0
    assert row.status == ForecastUpdateStatus.PENDING
    reconcile_forecast_updates(changed)
    with patch.object(MethodIssueVersion.objects, "create", side_effect=OperationalError):
        deliver_forecast_update(row.pk, bypass_admission=True)
    row.refresh_from_db()
    assert row.status == ForecastUpdateStatus.RETRY
    assert row.last_error == "OperationalError"
    assert not MethodIssueVersion.objects.exists()
    rp.at(row.available_at)
    deliver_forecast_update(row.pk, bypass_admission=True)
    assert MethodIssueVersion.objects.get(issue=rp.issue_on(FIRST)).payloads["60"][
        "energy_mwh"
    ] == pytest.approx(135)


def test_trash_during_fit_releases_only_the_lease(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    from unittest.mock import patch

    from pyracast.trash import trash_region

    rp = _seed_plant(monkeypatch, settings)
    rp.morning()
    start, _ = local_day_bounds(LIVE_SLOT.date(), ZONE)
    now = LIVE_SLOT + HOUR
    rp.outage(start, None, recorded_at=now, effect="reduced_capacity", panels_mw=60)
    reconcile_forecast_updates(now)
    row = ForecastUpdateState.objects.get(plant=rp.plant, call_scope="ahead")

    def suspend(
        calculation: Calculation, prepared: Prepared, asked: tuple[date, ...]
    ) -> MethodOutput:
        inputs = for_days(prepared, asked)
        trash_region(WorkspaceMember(rp.system.member), rp.system.tenant.pk, rp.system.region.pk)
        return _dc_scaled_method(inputs)

    with patch("pyracast.method_forecasts.issue.forecast", suspend):
        deliver_forecast_update(row.pk, bypass_admission=True)
    row.refresh_from_db()
    assert row.attempts == 0
    assert row.lease_token is None
    assert row.status == ForecastUpdateStatus.PENDING
    assert not MethodIssueVersion.objects.exists()
    assert not MethodIssueRefusal.objects.exists()


def test_unreadable_current_capacity_preserves_the_claim_and_other_plant_progress(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    from pyracast.plants.models import PlantCapacity

    rp = _seed_plant(monkeypatch, settings, label="broken")
    other = _seed_plant(monkeypatch, settings, label="healthy", seed_weather=False)
    rp.morning()
    other.morning()
    start, _ = local_day_bounds(LIVE_SLOT.date(), ZONE)
    now = LIVE_SLOT + HOUR
    rp.outage(start, None, recorded_at=now, effect="reduced_capacity", panels_mw=60)
    reconcile_forecast_updates(now)
    row = ForecastUpdateState.objects.get(plant=rp.plant, call_scope="ahead")
    cap = rp.issue_on(FIRST).capacity
    PlantCapacity.objects.create(
        plant=rp.plant,
        revision=cap.revision + 1,
        origin=cap.origin,
        actor=rp.system.admin,
        recorded_at=now,
    )
    other.outage(start, None, recorded_at=now, effect="reduced_capacity", panels_mw=55)
    deliver_forecast_update(row.pk, bypass_admission=True)
    reconcile_forecast_updates(now)
    rp.plant.refresh_from_db()
    row.refresh_from_db()
    assert rp.plant.forecast_updates_dirty_since == now
    assert row.status == ForecastUpdateStatus.PENDING
    assert row.attempts == 0
    assert row.lease_token is None
    assert not MethodIssueVersion.objects.filter(plant=rp.plant).exists()
    assert not MethodIssueRefusal.objects.filter(plant=rp.plant).exists()
    other.plant.refresh_from_db()
    assert other.plant.forecast_updates_dirty_since is None
    assert ForecastUpdateState.objects.filter(plant=other.plant, call_scope="ahead").exists()


def test_location_change_hiding_later_sibling_keeps_recorded_horizon_in_fingerprint_and_incidents(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    from pyracast.incidents.models import IncidentRevision
    from pyracast.method_forecasts.forecast_update_scope import (
        assess_single_call,
        call_key_for_issue,
    )
    from pyracast.regions.models import Region

    rp = _seed_plant(monkeypatch, settings)
    rp.morning()
    second = FIRST + timedelta(days=1)
    now = LIVE_SLOT + timedelta(days=2) + HOUR
    day1_start, day1_end = local_day_bounds(FIRST, ZONE)
    day2_start, _ = local_day_bounds(second, ZONE)
    rp.outage(day1_start, day1_end, recorded_at=now, effect="reduced_capacity", panels_mw=60)
    day2_loss = rp.outage(
        day2_start, None, recorded_at=now, effect="reduced_capacity", panels_mw=55
    )
    day2_rev_id = IncidentRevision.objects.get(incident=day2_loss).pk
    Region.objects.filter(pk=rp.system.region.pk).update(latitude=rp.system.region.latitude + 0.5)
    rp.plant.refresh_from_db()

    key = call_key_for_issue(rp.issue_on(FIRST), ZONE)
    when_second_hidden = assess_single_call(rp.plant, key, now)
    when_both_past = assess_single_call(rp.plant, key, now + timedelta(days=1))
    assert when_second_hidden is not None
    assert when_both_past is not None
    assert day2_rev_id in when_second_hidden.incident_revision_ids
    assert when_second_hidden.incident_revision_ids == when_both_past.incident_revision_ids
    assert when_second_hidden.target_call_fingerprint == when_both_past.target_call_fingerprint


def test_revert_during_fit_while_plant_is_dirty_refunds_claim_for_sweep_cleanup(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    from pyracast.method_forecasts import issue as issue_mod

    rp = _seed_plant(monkeypatch, settings)
    rp.morning()
    day0_start, _ = local_day_bounds(LIVE_SLOT.date(), ZONE)
    t1 = LIVE_SLOT + HOUR
    loss = rp.outage(day0_start, None, recorded_at=t1, effect="reduced_capacity", panels_mw=60)
    reconcile_forecast_updates(t1)
    state = ForecastUpdateState.objects.get(plant=rp.plant, call_scope="ahead")

    t2 = t1 + timedelta(minutes=1)
    real_forecast = issue_mod.forecast

    def cancel_during_fit(
        calculation: Calculation, prepared: Prepared, asked: tuple[date, ...]
    ) -> MethodOutput:
        result = real_forecast(calculation, prepared, asked)
        rp.cancel(loss, t2)
        return result

    with monkeypatch.context() as mp:
        mp.setattr(issue_mod, "forecast", cancel_during_fit)
        deliver_forecast_update(state.pk, bypass_admission=True)

    assert not MethodIssueVersion.objects.filter(plant=rp.plant).exists()
    state.refresh_from_db()
    assert state.status == ForecastUpdateStatus.PENDING
    assert state.attempts == 0
    assert state.lease_token is None
    rp.plant.refresh_from_db()
    assert rp.plant.forecast_updates_dirty_since == t2

    reconcile_forecast_updates(t2)
    assert not ForecastUpdateState.objects.filter(pk=state.pk).exists()
    rp.plant.refresh_from_db()
    assert type(rp.plant).objects.get(pk=rp.plant.pk).forecast_updates_dirty_since is None
