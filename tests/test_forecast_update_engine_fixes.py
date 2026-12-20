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
