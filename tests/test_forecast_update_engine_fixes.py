from datetime import date, timedelta

import pytest
from django.conf import LazySettings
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
from pyracast.irradiance import local_day_bounds
from pyracast.method_forecasts.assemble import canonical_json
from pyracast.method_forecasts.forecast_update_reconcile import (
    forecast_update_summary,
    reconcile_forecast_updates,
)
from pyracast.method_forecasts.forecast_update_runtime import deliver_forecast_update
from pyracast.plants.models import (
    ForecastUpdateRefusalReason,
    ForecastUpdateState,
    ForecastUpdateStatus,
    MethodIssueRefusal,
    MethodIssueVersion,
)
from tests.support.forecast_replay import FIRST, HOUR, ReplayPlant, replay_plant
from tests.support.method_issues import LIVE_SLOT, VERSION, count_stations, sample_stages

HISTORY_DAYS = (date(2026, 11, 25), date(2026, 11, 26), date(2026, 11, 27))
ZONE = "Europe/Istanbul"

pytestmark = pytest.mark.django_db(transaction=True)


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


def test_r1_return_to_earlier_state_appends_third_version_across_forecast_and_comparison(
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
    assert comp["days"][0]["predicted_energy_mwh"] == pytest.approx(180.0)


def test_r13_settled_refusal_survives_unrelated_edit_and_keys_by_day_fingerprint(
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


def test_r16_replayed_payloads_and_steps_equal_timely_control_canonically(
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


def test_r4_effective_state_ignores_late_return_redundant_records_and_outside_stops(
    monkeypatch: pytest.MonkeyPatch,
    settings: LazySettings,
) -> None:
    from pyracast.incidents.operations import finish_incident
    from pyracast.method_forecasts.forecast_update_scope import (
        assess_plant_due_calls,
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
    due_after_close = assess_plant_due_calls(rp.plant, close_at + timedelta(seconds=10))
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
    due_after_redundant = assess_plant_due_calls(rp.plant, redundant_at + timedelta(seconds=10))
    assert day1_key not in {item.call_key for item in due_after_redundant}

    # 3. Add a disjoint full stop AFTER Day 1 call's meter window (on FIRST + 1).
    disjoint_start, disjoint_end = local_day_bounds(FIRST + timedelta(days=1), ZONE)
    disjoint_at = disjoint_end + timedelta(hours=1)
    rp.outage(disjoint_start, disjoint_end, recorded_at=disjoint_at, effect="plant_stopped")
    due_after_disjoint = assess_plant_due_calls(rp.plant, disjoint_at + timedelta(seconds=10))
    assert day1_key not in {item.call_key for item in due_after_disjoint}

    # 4. Add a stop INSIDE Day 1 call's meter window (on HISTORY_DAYS[-1]): MUST become due!
    meter_stop_start, meter_stop_end = local_day_bounds(HISTORY_DAYS[-1], ZONE)
    inside_at = disjoint_at + timedelta(minutes=5)
    rp.outage(meter_stop_start, meter_stop_end, recorded_at=inside_at, effect="plant_stopped")
    due_after_inside = assess_plant_due_calls(rp.plant, inside_at + timedelta(seconds=10))
    assert day1_key in {item.call_key for item in due_after_inside}


def test_r5_one_day_historical_loss_with_over_31_unchanged_live_days_needs_no_confirmation(
    monkeypatch: pytest.MonkeyPatch,
    settings: LazySettings,
) -> None:
    from pyracast.incidents.models import OutageEffect, PlantIncident
    from pyracast.method_forecasts.forecast_update_impact import (
        LARGE_UPDATE_CONFIRMATION_THRESHOLD,
        incident_impact_for_write,
    )
    from pyracast.plants.models import MethodIssue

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


def test_r6_mounting_only_and_station_layout_capacity_changes_stamp_dirty_mark(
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


def test_r9_history_start_moves_in_both_directions_refuse_without_crashing_reconcile(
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
    PlantConfiguration.objects.filter(pk=rp1.configuration.pk).update(
        production_start=date(2026, 11, 15)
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
    PlantConfiguration.objects.filter(pk=rp3.configuration.pk).update(
        production_start=date(2026, 11, 15)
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


def test_r10_eligibility_and_publication_recheck_location_approval_and_cutoff(
    monkeypatch: pytest.MonkeyPatch,
    settings: LazySettings,
) -> None:
    from pyracast.incidents.models import OutageEffect, PlantIncident
    from pyracast.method_forecasts import issue as issue_mod
    from pyracast.method_forecasts.forecast_update_impact import incident_impact_for_write
    from pyracast.method_forecasts.forecast_update_scope import assess_plant_due_calls
    from pyracast.plants.models import MethodIssue
    from pyracast.regions.models import Region, RegionStatus
    from tests.support.forecast_replay import rewrite

    # Part A: Late past issue (issued_at >= cutoff_at) & moved-location forward issue excluded.
    rp = _seed_plant(monkeypatch, settings, label="r10_elig", seed_weather=True)
    rp.morning(LIVE_SLOT)
    first_issue = rp.issue_on(FIRST)
    rewrite(first_issue, issued_at=first_issue.cutoff_at + timedelta(minutes=1))
    # Advance to after FIRST so FIRST is a past day with issued_at >= cutoff_at.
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
    # FIRST is excluded (past & issued_at >= cutoff_at); only FIRST + 1 (still valid) counts!
    assert impact.first_date == FIRST + timedelta(days=1)
    assert impact.changed_days == 1

    # Region awaiting reapproval must exclude all issues from eligibility.
    Region.objects.filter(pk=rp.system.region.pk).update(revision=rp.system.region.revision + 1)
    rp.plant.region.refresh_from_db()
    assert incident_impact_for_write(rp.plant, proposed, later).changed_days == 0
    assert assess_plant_due_calls(rp.plant, later) == []

    # Part B: Approval withdrawal DURING delivery must write zero versions and clear state.
    day0_start, _ = local_day_bounds(LIVE_SLOT.date(), ZONE)
    rp_app = _seed_plant(monkeypatch, settings, label="r10_approval", seed_weather=False)
    rp_app.morning(LIVE_SLOT)
    t_app = LIVE_SLOT + timedelta(hours=1)
    rp_app.outage(day0_start, None, recorded_at=t_app, effect="reduced_capacity", panels_mw=60.0)
    rp_app.at(t_app + timedelta(minutes=1))
    reconcile_forecast_updates(t_app + timedelta(minutes=1))
    state_app = ForecastUpdateState.objects.get(plant=rp_app.plant, call_scope="ahead")

    real_forecast = issue_mod.forecast

    def withdraw_approval_during_fit(version: str, inputs: MethodInput) -> MethodOutput:
        result = real_forecast(version, inputs)
        Region.objects.filter(pk=rp_app.system.region.pk).update(status=RegionStatus.PENDING)
        return result

    with monkeypatch.context() as mp:
        mp.setattr(issue_mod, "forecast", withdraw_approval_during_fit)
        deliver_forecast_update(state_app.pk, bypass_admission=True)

    assert not MethodIssueVersion.objects.filter(plant=rp_app.plant).exists()
    assert not ForecastUpdateState.objects.filter(pk=state_app.pk).exists()

    # Part C: Location move DURING delivery must write zero versions for forward issues & clear.
    rp_loc = _seed_plant(monkeypatch, settings, label="r10_location", seed_weather=False)
    rp_loc.morning(LIVE_SLOT)
    t_loc = LIVE_SLOT + timedelta(hours=1)
    rp_loc.outage(day0_start, None, recorded_at=t_loc, effect="reduced_capacity", panels_mw=60.0)
    rp_loc.at(t_loc + timedelta(minutes=1))
    reconcile_forecast_updates(t_loc + timedelta(minutes=1))
    state_loc = ForecastUpdateState.objects.get(plant=rp_loc.plant, call_scope="ahead")

    def move_location_during_fit(version: str, inputs: MethodInput) -> MethodOutput:
        result = real_forecast(version, inputs)
        Region.objects.filter(pk=rp_loc.system.region.pk).update(latitude=40.5, longitude=36.5)
        return result

    with monkeypatch.context() as mp:
        mp.setattr(issue_mod, "forecast", move_location_during_fit)
        deliver_forecast_update(state_loc.pk, bypass_admission=True)

    assert not MethodIssueVersion.objects.filter(plant=rp_loc.plant).exists()
    assert not ForecastUpdateState.objects.filter(pk=state_loc.pk).exists()
    assert MethodIssue.objects.filter(plant=rp_loc.plant).exists()
