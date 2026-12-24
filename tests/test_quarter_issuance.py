import math
from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest
from django.conf import LazySettings
from django.contrib.auth.models import User
from django.core import mail
from django.db import connection
from django.test import Client
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from dramatiq import Message
from dramatiq.brokers.stub import StubBroker

from pyracast.accounts.authorization import Member as WorkspaceMember
from pyracast.accounts.authorization import Platform
from pyracast.accounts.models import Membership, Tenant, WorkspaceRole
from pyracast.connections.models import SiteBinding
from pyracast.forecast_method.contract import (
    DayDiagnostics,
    DayForecast,
    DayStatus,
    HourForecast,
    Member,
)
from pyracast.forecasts.models import CollectionJob
from pyracast.incidents.operations import save_incident
from pyracast.local_time import local_day_bounds
from pyracast.method_forecasts.gate import gate_run
from pyracast.method_forecasts.morning_opportunities import deliver_morning_opportunity
from pyracast.method_forecasts.retrospective import start_retrospective
from pyracast.method_forecasts.retrospective_runtime import deliver_retrospective_unit
from pyracast.method_forecasts.runtime import deliver_method_issue
from pyracast.notifications.jobs import process_notification
from pyracast.notifications.models import NotificationDelivery
from pyracast.orchestration.dispatcher import phases
from pyracast.orchestration.kinds import METHOD_ISSUE, MORNING_WEATHER, register_actors
from pyracast.plants.activation import activate_calibration
from pyracast.plants.capacity import CapacityArray, Row, record_capacity
from pyracast.plants.forecast_archive import prepare_forecast_issuances, save_forecast_issuances
from pyracast.plants.issued_forecasts import issued_days
from pyracast.plants.models import (
    ArrayPlacement,
    CapacityOrigin,
    ForecastIssuance,
    MethodIssue,
    MethodIssueOrigin,
    MountKind,
    ThermalClass,
)
from tests.support.domain import NOW
from tests.support.incident_calibration import incident
from tests.support.method_email import stable_workbook as stable_workbook
from tests.support.method_issues import (
    HISTORY_FROM,
    accept_any_record,
    capacity_of,
    enrol_capacity,
    enroll,
    fake_version,
    neutral_plant,
    recorded_access,
    sample_stages,
    weather_transport,
)
from tests.support.morning import (
    DAY,
    HOUR,
    MINUTE,
    REFERENCE,
    TICK,
    TODAY,
    TOMORROW,
    Morning,
    hold_run,
    weather,
)
from tests.support.morning import morning as morning
from tests.support.plant_operations import (
    make_provider_plant,
    publish_snapshot,
    ready_run,
    snapshot_for,
)
from tests.support.retrospective import (
    DAY as RETRO_DAY,
)
from tests.support.retrospective import (
    NOW as RETRO_NOW,
)
from tests.support.retrospective import (
    SLOT as RETRO_SLOT,
)
from tests.support.retrospective import (
    TIMES as RETRO_TIMES,
)
from tests.support.retrospective import (
    held_run,
    retrospective_plant,
)

pytestmark = pytest.mark.django_db(transaction=True)

EAST_FIXED = (
    CapacityArray(
        dc_share=Decimal("1.000000"),
        placement=ArrayPlacement.ROOF,
        mount=MountKind.FIXED,
        tilt=25.0,
        azimuth=90.0,
        gamma_pdc=-0.0038,
        thermal_class=ThermalClass.SEMI_INTEGRATED,
    ),
)
WEST_FIXED = (
    CapacityArray(
        dc_share=Decimal("1.000000"),
        placement=ArrayPlacement.ROOF,
        mount=MountKind.FIXED,
        tilt=25.0,
        azimuth=270.0,
        gamma_pdc=-0.0038,
        thermal_class=ThermalClass.SEMI_INTEGRATED,
    ),
)
SOUTH_FIXED = (
    CapacityArray(
        dc_share=Decimal("1.000000"),
        placement=ArrayPlacement.ROOF,
        mount=MountKind.FIXED,
        tilt=20.0,
        azimuth=180.0,
        gamma_pdc=-0.0038,
        thermal_class=ThermalClass.SEMI_INTEGRATED,
    ),
)


def _subcap_day(
    day: date,
    status: DayStatus,
    members: tuple[Member, ...],
    hours: tuple[HourForecast, ...],
    diagnostics: DayDiagnostics,
) -> DayForecast:
    # Sub-cap daylight hours preserve asymmetric clear-sky quarter ratios.
    shaped = tuple(
        HourForecast(hour.start, 24.0 if 8 <= index < 16 else 0.0, hour.source)
        for index, hour in enumerate(hours)
    )
    return DayForecast(day, status, members, shaped, diagnostics, stages=sample_stages(len(hours)))


def _assert_coherent_quarter_payload(
    hourly: dict[str, Any],
    quarter: dict[str, Any],
    *,
    cap_mw: float,
    expect_method_provenance: bool = True,
) -> None:
    assert quarter["resolution_minutes"] == 15
    assert quarter["complete"] is True
    assert "uniform_mean_proration" not in quarter["quality_flags"]
    assert quarter["energy_mwh"] == hourly["energy_mwh"]
    assert quarter["partial_energy_mwh"] == hourly["partial_energy_mwh"]
    if hourly["daylight"]["complete"] is True:
        assert quarter["daylight"]["complete"] is True
        assert quarter["daylight"]["energy_mwh"] == hourly["daylight"]["energy_mwh"]
        assert quarter["daylight"]["partial_energy_mwh"] == hourly["daylight"]["partial_energy_mwh"]
    if expect_method_provenance:
        assert set(quarter["provenance"]) == {"series", "slot_at", "issued_at", "members"}

    hourly_rows = hourly["intervals"]
    quarter_rows = quarter["intervals"]
    assert len(quarter_rows) == 4 * len(hourly_rows)
    cap_q = cap_mw / 4.0
    for hour_index, h_row in enumerate(hourly_rows):
        h_energy = float(h_row["energy_mwh"])
        group = quarter_rows[4 * hour_index : 4 * (hour_index + 1)]
        energies = [float(q["energy_mwh"]) for q in group]
        assert math.fsum(energies) == h_energy
        for q_row, q_energy in zip(group, energies, strict=True):
            assert q_row["complete"] is True
            assert 0.0 <= q_energy <= cap_q
            assert q_row["mean_power_mw"] == 4.0 * q_energy


def test_method_issuance_writes_coherent_quarters_across_dated_layout_change_and_partial_outage(
    morning: Morning,
) -> None:
    configuration = morning.plant.current_configuration
    assert configuration is not None

    # Dated layout transition on TOMORROW: east-facing through TODAY, west-facing from TOMORROW.
    record_capacity(
        morning.plant,
        (
            Row(1, HISTORY_FROM, 70.0, 92.0, arrays=EAST_FIXED),
            Row(2, TOMORROW, 76.0, 100.0, arrays=WEST_FIXED),
        ),
        actor=morning.system.admin,
        origin=CapacityOrigin.PLATFORM,
        recorded_at=REFERENCE - 3 * DAY,
        revision=capacity_of(morning.plant).revision + 1,
    )

    # Ongoing partial outage reduces DC in service without derating the power cap.
    morning.now = REFERENCE - HOUR
    outage_start, _ = local_day_bounds(TODAY, configuration.timezone)
    save_incident(
        WorkspaceMember(morning.system.member),
        morning.system.tenant.pk,
        morning.system.region.pk,
        morning.plant.pk,
        kind="panels",
        title="Half capacity offline",
        notes="",
        starts_at=outage_start,
        ends_at=None,
        effect="reduced_capacity",
        stations_out=[],
        available_dc_mw=50.0,
    )

    morning.hold_previous()
    fake_version(morning.monkeypatch, make_day=_subcap_day)
    morning.cycle(REFERENCE + TICK, deliver=False)
    job = morning.job()
    deliver_method_issue(job.pk)

    reloaded = list(MethodIssue.objects.filter(plant=morning.plant).order_by("target_date"))
    assert len(reloaded) == 3
    by_day = {row.target_date: row for row in reloaded}

    for day, cap in ((TODAY, 70.0), (TOMORROW, 76.0)):
        row = by_day[day]
        assert row.payloads is not None
        assert row.outage_scenarios is not None
        assert set(row.payloads) == {"15", "60"}
        assert set(row.outage_scenarios) == {"15", "60"}
        _assert_coherent_quarter_payload(row.payloads["60"], row.payloads["15"], cap_mw=cap)

    # Confirm TOMORROW used the west-facing layout effective on TOMORROW rather than TODAY's east.
    today_payloads = by_day[TODAY].payloads
    tomorrow_payloads = by_day[TOMORROW].payloads
    assert today_payloads is not None
    assert tomorrow_payloads is not None
    today_h11 = today_payloads["15"]["intervals"][4 * 11 : 4 * 12]
    tomorrow_h11 = tomorrow_payloads["15"]["intervals"][4 * 11 : 4 * 12]
    # East-facing peaks earlier (declining across hour 11); west-facing ramps upward across hour 11.
    assert today_h11[0]["energy_mwh"] > today_h11[3]["energy_mwh"]
    assert tomorrow_h11[3]["energy_mwh"] > tomorrow_h11[0]["energy_mwh"]

    # Idempotent retry preserves identical rows.
    deliver_method_issue(job.pk)
    after_retry = list(MethodIssue.objects.filter(plant=morning.plant).order_by("target_date"))
    assert [row.pk for row in after_retry] == [row.pk for row in reloaded]
    assert [row.payloads for row in after_retry] == [row.payloads for row in reloaded]

    # Tenant isolation on 15-minute reads.
    client = Client()
    client.force_login(morning.system.member)
    url = (
        f"/api/tenants/{morning.system.tenant.pk}/regions/{morning.system.region.pk}"
        f"/plants/{morning.plant.pk}/forecast/"
    )
    own_resp = client.get(url, {"date": TOMORROW.isoformat(), "resolution_minutes": "15"})
    assert own_resp.status_code == 200
    assert own_resp.json()["result"]["resolution_minutes"] == 15
    assert len(own_resp.json()["result"]["intervals"]) == 96

    foreign_tenant = Tenant.objects.create(name="Other tenant")
    outsider = User.objects.create_user("quarter-outsider")
    Membership.objects.create(user=outsider, tenant=foreign_tenant, role=WorkspaceRole.ADMIN)
    client.force_login(outsider)
    assert (
        client.get(url, {"date": TOMORROW.isoformat(), "resolution_minutes": "15"}).status_code
        == 403
    )


def test_shadow_and_retrospective_issuance_write_coherent_quarters_and_keep_shadow_isolated(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    # 1. Shadow issuance writes coherent "15" alongside "60" while staying hidden from customers.
    morning_ref = datetime(2026, 12, 20, 5, 40, tzinfo=UTC)
    shadow_slot = datetime(2026, 12, 20, 10, 15, tzinfo=UTC)
    run_00z = datetime(2026, 12, 20, 0, 0, tzinfo=UTC)
    system, plant = neutral_plant(monkeypatch)
    enroll(system, plant, monkeypatch, at=morning_ref - 4 * DAY)
    recorded_access(monkeypatch, settings)
    now = morning_ref
    monkeypatch.setattr(timezone, "now", lambda: now)
    accept_any_record(monkeypatch)
    fake_version(monkeypatch, make_day=_subcap_day)
    for member in Member:
        for offset in (1, 2, 3):
            slot = morning_ref - offset * DAY
            hold_run(member, gate_run(member, slot), slot)
    weather_transport(monkeypatch, weather)

    def run_method(at: datetime) -> None:
        nonlocal now
        now = at
        broker = StubBroker()
        actors = register_actors(broker)
        try:
            outcome = dict(phases(actors, at))["method"]()
            assert not outcome.error
            deliveries: dict[str, Callable[[int], object]] = {
                METHOD_ISSUE.actor: deliver_method_issue,
                MORNING_WEATHER.actor: deliver_morning_opportunity,
            }
            queue = broker.queues[METHOD_ISSUE.queue]
            for _ in range(queue.qsize()):
                msg = Message.decode(queue.get_nowait())
                deliveries[msg.actor_name](msg.args[0])
        finally:
            broker.close()

    run_method(morning_ref)
    hold_run(Member.AIFS025, run_00z, shadow_slot - 5 * MINUTE)
    hold_run(Member.IFS025, run_00z, shadow_slot - 5 * MINUTE)
    run_method(shadow_slot)

    shadow_rows = list(
        MethodIssue.objects.filter(plant=plant, origin=MethodIssueOrigin.SHADOW).order_by(
            "target_date"
        )
    )
    assert len(shadow_rows) == 3
    for row in shadow_rows:
        assert row.payloads is not None
        assert row.outage_scenarios is not None
        assert set(row.payloads) == {"15", "60"}
        assert set(row.outage_scenarios) == {"15", "60"}
        _assert_coherent_quarter_payload(row.payloads["60"], row.payloads["15"], cap_mw=76.0)
    visible = issued_days(plant.pk, date(2026, 12, 20), date(2026, 12, 22), known_by=shadow_slot)
    assert all(entry.issue.origin == MethodIssueOrigin.LIVE for entry in visible.values())


def test_retrospective_issuance_writes_coherent_quarters(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    from pyracast.method_forecasts.models import RetrospectiveRequest
    from pyracast.orchestration.reconcile import reconcile

    retro_system, retro_plant, facts = retrospective_plant(monkeypatch)
    CollectionJob.objects.update(status="succeeded")
    recorded_access(monkeypatch, settings)
    weather_transport(monkeypatch, weather)
    monkeypatch.setattr(timezone, "now", lambda: RETRO_NOW)
    fake_version(monkeypatch, make_day=_subcap_day)
    for member in Member:
        held_run(gate_run(member, RETRO_SLOT), fetched_at=RETRO_SLOT, member=member)
    request = start_retrospective(
        retro_system.admin,
        retro_system.region.pk,
        RETRO_DAY,
        RETRO_DAY,
        RETRO_TIMES,
        expected_facts=facts.pk,
        expected_capacity=capacity_of(retro_plant).pk,
        now=RETRO_NOW,
    )
    unit = request.units.get()
    deliver_retrospective_unit(unit.pk)
    unit.refresh_from_db()
    assert (unit.outcome, unit.reason) == ("computed", "")
    retro_issue = MethodIssue.objects.get(
        plant=retro_plant, target_date=RETRO_DAY, origin=MethodIssueOrigin.RETROSPECTIVE
    )
    assert retro_issue.payloads is not None
    assert retro_issue.outage_scenarios is not None
    assert set(retro_issue.payloads) == {"15", "60"}
    assert set(retro_issue.outage_scenarios) == {"15", "60"}
    _assert_coherent_quarter_payload(
        retro_issue.payloads["60"], retro_issue.payloads["15"], cap_mw=70.0
    )

    # Atomic replacement after a layout change writes a fresh coherent "15" payload.
    later = RETRO_NOW + timedelta(hours=1)
    monkeypatch.setattr(timezone, "now", lambda: later)
    record_capacity(
        retro_plant,
        (Row(1, HISTORY_FROM, 70.0, 92.0, arrays=WEST_FIXED),),
        actor=retro_system.admin,
        origin=CapacityOrigin.PLATFORM,
        recorded_at=later,
        revision=capacity_of(retro_plant).revision + 1,
    )
    reconcile(later)
    replacement_request = RetrospectiveRequest.objects.latest("pk")
    assert replacement_request.pk != request.pk
    replacement_unit = replacement_request.units.get()
    deliver_retrospective_unit(replacement_unit.pk)
    replacement_unit.refresh_from_db()
    assert (replacement_unit.outcome, replacement_unit.reason) == ("replaced", "")
    replaced = MethodIssue.objects.get(
        plant=retro_plant, target_date=RETRO_DAY, origin=MethodIssueOrigin.RETROSPECTIVE
    )
    assert replaced.pk != retro_issue.pk
    assert replaced.payloads is not None
    assert replaced.outage_scenarios is not None
    assert set(replaced.payloads) == {"15", "60"}
    assert set(replaced.outage_scenarios) == {"15", "60"}
    _assert_coherent_quarter_payload(replaced.payloads["60"], replaced.payloads["15"], cap_mw=70.0)
    assert replaced.payloads["15"] != retro_issue.payloads["15"]


def test_legacy_archive_writes_quarters_for_computable_layouts_and_omits_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pyracast.plants import tracking

    day = date(2026, 11, 10)

    # 1. Computable single-axis tracker with calibration factor=0.5 and ongoing stop at publish.
    system_t, plant_t = make_provider_plant(monkeypatch, mounting_type="tracking", label="trk")
    SiteBinding.objects.filter(pk=system_t.binding.pk).update(dc_capacity_kw=1)
    cal = ready_run(system_t, plant_t)
    cal.result["transfer_model"] = tracking.DEFAULT_MODEL
    cal.save(update_fields=("result",))
    activate_calibration(
        Platform(system_t.admin), system_t.tenant.pk, system_t.region.pk, plant_t.pk, cal.pk
    )
    start_t, end_t = local_day_bounds(day, system_t.region.timezone)
    monkeypatch.setattr(timezone, "now", lambda: NOW - timedelta(minutes=1))
    ongoing = incident(system_t, plant_t, NOW - timedelta(hours=1), None)
    monkeypatch.setattr(timezone, "now", lambda: NOW)
    snap_t = publish_snapshot(snapshot_for(system_t, day, collected_at=NOW))

    issuance_t = ForecastIssuance.objects.get(plant=plant_t, target_date=day)
    assert set(issuance_t.payloads) == {"15", "60"}
    assert set(issuance_t.outage_scenarios) == {"15", "60"}
    _assert_coherent_quarter_payload(
        issuance_t.payloads["60"],
        issuance_t.payloads["15"],
        cap_mw=100.0,
        expect_method_provenance=False,
    )
    assert issuance_t.payloads["15"]["provenance"]["quarter_shape_altitude_m"] == 0.0
    assert issuance_t.payloads["15"]["factor"] == 0.5
    scenario_15 = issuance_t.outage_scenarios["15"]
    assert scenario_15 is not None
    assert scenario_15["result"]["resolution_minutes"] == 15
    assert scenario_15["result"]["factor"] == 0.5
    assert scenario_15["result"]["energy_mwh"] == 0.0
    assert "uniform_mean_proration" not in scenario_15["result"]["quality_flags"]
    # Multi-resolution save_forecast_issuances serialized incident timestamps cleanly.
    assert isinstance(scenario_15["incidents"][0]["starts_at"], str)
    assert isinstance(issuance_t.outage_scenarios["60"]["incidents"][0]["starts_at"], str)

    # Verify quarter_archive_scenario applies mid-quarter stop to asymmetric quarter power without
    # reloading ForecastSnapshot or double-applying calibration factor.
    from pyracast.incidents.operations import finish_incident
    from pyracast.plants.capacity import capacity_rows, covering
    from pyracast.plants.forecasting import forecast_daylight
    from pyracast.plants.incident_forecasts import (
        incident_scenario,
        issue_power_intervals,
        quarter_archive_scenario,
        scenario_records,
    )

    stop_end = start_t + timedelta(hours=11, minutes=35)
    monkeypatch.setattr(timezone, "now", lambda: end_t)
    finish_incident(
        WorkspaceMember(system_t.member),
        system_t.tenant.pk,
        system_t.region.pk,
        plant_t.pk,
        incident_id=ongoing.pk,
        expected_revision=ongoing.revision,
        ends_at=stop_end,
    )
    configuration_t = plant_t.current_configuration
    assert configuration_t is not None
    cap_row_t = covering(capacity_rows(capacity_of(plant_t)), day)
    daylight_t, windows_t = forecast_daylight(configuration_t, day, snap_t.normalized_intervals)
    incidents_t = scenario_records(plant_t.pk, start_t, end_t, end_t)
    quarter_steps_t = issue_power_intervals(issuance_t.payloads["15"], 15, allow_incomplete=True)
    hourly_mid = incident_scenario(
        {
            "plant_id": plant_t.pk,
            "configuration_id": configuration_t.pk,
            "calibration_id": cal.pk,
            "result": issuance_t.payloads["60"],
        },
        day,
        60,
        end_t,
        evidence_changed=False,
        configuration=configuration_t,
        incidents=incidents_t,
    ).scenario
    assert hourly_mid is not None
    with CaptureQueriesContext(connection) as archive_queries:
        mid_quarter = quarter_archive_scenario(
            issuance_t.payloads["15"],
            configuration_t,
            cap_row_t,
            quarter_steps_t,
            incidents_t,
            (start_t, end_t),
            daylight_t,
            windows_t,
            end_t,
            evidence_changed=False,
            hourly_scenario=hourly_mid,
        )
    assert not any("forecastsnapshot" in q["sql"].lower() for q in archive_queries)
    assert mid_quarter is not None
    mid_result = mid_quarter["result"]
    assert isinstance(mid_result, dict)
    assert mid_result["resolution_minutes"] == 15
    assert mid_result["factor"] == 0.5
    assert "uniform_mean_proration" not in mid_result["quality_flags"]
    q3_normal_energy = float(issuance_t.payloads["15"]["intervals"][46]["energy_mwh"])
    q3_scenario_energy = float(mid_result["intervals"][46]["energy_mwh"])
    assert q3_normal_energy > 0.0
    assert q3_scenario_energy == pytest.approx((10.0 / 15.0) * q3_normal_energy, rel=0, abs=1e-12)
    assert float(mid_result["intervals"][47]["energy_mwh"]) == float(
        issuance_t.payloads["15"]["intervals"][47]["energy_mwh"]
    )
    # Mid-quarter stop resolves finer than the hour, so day totals are not forced to hourly_mid.
    hourly_mid_result = hourly_mid["result"]
    assert isinstance(hourly_mid_result, dict)
    assert mid_result["energy_mwh"] != hourly_mid_result["energy_mwh"]
    assert mid_result["daylight"]["energy_mwh"] != hourly_mid_result["daylight"]["energy_mwh"]

    # An hour-aligned archive stop takes its day-level totals from the hourly scenario.
    from dataclasses import replace

    whole_hour_incidents = (
        replace(
            incidents_t[0],
            starts_at=start_t + timedelta(hours=12),
            ends_at=start_t + timedelta(hours=13),
        ),
    )
    hourly_whole = incident_scenario(
        {
            "plant_id": plant_t.pk,
            "configuration_id": configuration_t.pk,
            "calibration_id": cal.pk,
            "result": issuance_t.payloads["60"],
        },
        day,
        60,
        end_t,
        evidence_changed=False,
        configuration=configuration_t,
        incidents=whole_hour_incidents,
    ).scenario
    assert hourly_whole is not None
    hourly_whole_result = hourly_whole["result"]
    assert isinstance(hourly_whole_result, dict)
    quarter_whole = quarter_archive_scenario(
        issuance_t.payloads["15"],
        configuration_t,
        cap_row_t,
        quarter_steps_t,
        whole_hour_incidents,
        (start_t, end_t),
        daylight_t,
        windows_t,
        end_t,
        evidence_changed=False,
        hourly_scenario=hourly_whole,
    )
    assert quarter_whole is not None
    whole_result = quarter_whole["result"]
    assert isinstance(whole_result, dict)
    assert whole_result["energy_mwh"] == hourly_whole_result["energy_mwh"]
    assert whole_result["partial_energy_mwh"] == hourly_whole_result["partial_energy_mwh"]
    assert whole_result["daylight"]["energy_mwh"] == hourly_whole_result["daylight"]["energy_mwh"]
    assert (
        whole_result["daylight"]["partial_energy_mwh"]
        == hourly_whole_result["daylight"]["partial_energy_mwh"]
    )

    # 2. Declared-azimuth fixed plant with partial snapshot (incomplete hours -> missing quarters).
    system_f, plant_f = make_provider_plant(monkeypatch, mounting_type="fixed", label="dec")
    enrol_capacity(
        plant_f,
        system_f.admin,
        NOW - timedelta(days=10),
        (Row(1, date(2025, 10, 23), 100.0, 130.0, arrays=SOUTH_FIXED),),
    )
    start_f, _ = local_day_bounds(day, system_f.region.timezone)
    partial_rows = [
        {
            "start": (start_f + timedelta(minutes=30 * i)).isoformat(),
            "end": (start_f + timedelta(minutes=30 * (i + 1))).isoformat(),
            "power_kw": 0.4,
        }
        for i in range(24)  # first 12 hours only -> hours 12..23 incomplete
    ]
    publish_snapshot(
        snapshot_for(system_f, day, collected_at=NOW, normalized_intervals=partial_rows)
    )
    issuance_f = ForecastIssuance.objects.get(plant=plant_f, target_date=day)
    assert set(issuance_f.payloads) == {"15", "60"}
    q_payload = issuance_f.payloads["15"]
    assert q_payload["complete"] is False
    assert q_payload["energy_mwh"] is None
    assert "incomplete" in q_payload["quality_flags"]
    assert q_payload["provenance"]["quarter_shape_altitude_m"] == 0.0
    # First 48 quarters complete and conserve their 12 complete hours; last 48 quarters missing.
    for h_idx in range(12):
        group = q_payload["intervals"][4 * h_idx : 4 * (h_idx + 1)]
        assert math.fsum(float(q["energy_mwh"]) for q in group) == float(
            issuance_f.payloads["60"]["intervals"][h_idx]["energy_mwh"]
        )
    for q_row in q_payload["intervals"][48:]:
        assert q_row["complete"] is False
        assert q_row["energy_mwh"] is None
        assert q_row["mean_power_mw"] is None

    # 3. Fixed plant with assumed azimuth -> refused by layout_refusal, zero PlantMethodFacts.
    system_r, plant_r = make_provider_plant(monkeypatch, mounting_type="fixed", label="ref")
    snap_r = snapshot_for(system_r, day, collected_at=NOW)
    with CaptureQueriesContext(connection) as queries:
        prepared_r = prepare_forecast_issuances(snap_r)
        save_forecast_issuances(prepared_r, snap_r, NOW, plant=plant_r)
    assert not any("plantmethodfacts" in q["sql"].lower() for q in queries)
    issuance_r = ForecastIssuance.objects.get(plant=plant_r, target_date=day)
    assert set(issuance_r.payloads) == {"60"}
    assert set(issuance_r.outage_scenarios) == {"60"}


@pytest.mark.parametrize("failure_stage", ["disaggregate", "scenario"])
def test_method_quarter_failure_is_isolated_and_preserves_hourly_issue_and_email(
    settings: LazySettings,
    failure_stage: str,
    caplog: pytest.LogCaptureFixture,
    stable_workbook: None,
) -> None:
    from copy import deepcopy

    from django.core.mail import EmailMultiAlternatives
    from django.core.management import call_command

    from pyracast.forecast_method import quarters as quarters_mod
    from pyracast.method_forecasts import payloads as payloads_mod
    from pyracast.plants.incident_forecasts import incident_scenario as original_scenario
    from tests.support.morning import build_morning
    from tests.support.weather_accounts import seed_services

    def _normalize_hourly(row: MethodIssue) -> tuple[date, dict[str, Any], dict[str, Any], Any]:
        assert row.payloads is not None
        assert row.outage_scenarios is not None
        payload = deepcopy(row.payloads["60"])
        assert payload["configuration"]["id"] == row.configuration_id
        payload["configuration"]["id"] = 1
        scenario = deepcopy(row.outage_scenarios["60"])
        assert scenario is not None
        scenario["incident_revision_ids"] = list(
            range(1, len(scenario["incident_revision_ids"]) + 1)
        )
        for idx, inc in enumerate(scenario["incidents"], 1):
            assert inc["declared_configuration_id"] == row.configuration_id
            inc["id"] = idx
            inc["incident_id"] = idx
            inc["revision_id"] = idx
            inc["declared_configuration_id"] = 1
        assert scenario["result"]["configuration"]["id"] == row.configuration_id
        scenario["result"]["configuration"]["id"] = 1
        scenario["result"]["provenance"]["incident_revision_ids"] = list(
            scenario["incident_revision_ids"]
        )
        return row.target_date, payload, scenario, row.steps

    def _run_morning(
        fault: str | None,
    ) -> tuple[
        list[tuple[date, dict[str, Any], dict[str, Any], Any]],
        tuple[str, str, str, bytes],
        list[str],
        int,
        int,
    ]:
        call_command("flush", verbosity=0, interactive=False)
        seed_services()
        mail.outbox.clear()
        with pytest.MonkeyPatch.context() as patch:
            scene = build_morning(patch, settings)
            # Ongoing stop ensures outage_scenarios["60"] is non-null in both clean and fault runs.
            scene.now = REFERENCE - HOUR
            save_incident(
                WorkspaceMember(scene.system.member),
                scene.system.tenant.pk,
                scene.system.region.pk,
                scene.plant.pk,
                kind="grid",
                title="Ongoing grid stop",
                notes="",
                starts_at=REFERENCE - HOUR,
                ends_at=None,
                effect="plant_stopped",
                stations_out=[],
                available_dc_mw=None,
            )
            scene.hold_previous()
            fake_version(patch)
            scene.cycle(REFERENCE + TICK, deliver=False)

            if fault == "disaggregate":

                def boom_disaggregate(*args: object, **kwargs: object) -> object:
                    raise RuntimeError("quarter math fault")

                patch.setattr(quarters_mod, "quarter_energies", boom_disaggregate)
            elif fault == "scenario":

                def boom_scenario(*args: Any, **kwargs: Any) -> Any:
                    if args[2] == 15:
                        raise RuntimeError("quarter scenario fault")
                    return original_scenario(*args, **kwargs)

                patch.setattr(payloads_mod, "incident_scenario", boom_scenario)

            caplog.clear()
            deliver_method_issue(scene.job().pk)
            rows = list(scene.rows())
            assert len(rows) == 3
            expected_keys = {"60"} if fault else {"15", "60"}
            configuration = scene.plant.current_configuration
            assert configuration is not None
            from pyracast.forecast_method.contract import PlantFacts, Site
            from pyracast.method_forecasts.payloads import power_payload
            from pyracast.plants.capacity import capacity_rows, covering
            from pyracast.plants.forecasting import configuration_payload
            from pyracast.plants.numerics import PowerInterval

            cap_rows = capacity_rows(capacity_of(scene.plant))
            plant_site = PlantFacts(
                Site(
                    float(scene.facts.latitude),
                    float(scene.facts.longitude),
                    float(scene.facts.altitude_m),
                ),
                configuration.timezone,
                (),
                (),
            )
            for row in rows:
                assert row.status == "issued"
                assert row.payloads is not None
                assert row.outage_scenarios is not None
                assert row.steps is not None
                assert set(row.payloads) == expected_keys
                assert set(row.outage_scenarios) == expected_keys
                if fault:
                    assert "15" not in row.payloads
                    assert "15" not in row.outage_scenarios
                    row_steps = tuple(
                        PowerInterval(
                            datetime.fromisoformat(step["start"]),
                            datetime.fromisoformat(step["end"]),
                            step["power_mw"],
                        )
                        for step in row.steps
                    )
                    row_cap = covering(cap_rows, row.target_date)
                    pure_60 = power_payload(
                        row_steps,
                        row.target_date,
                        plant_site,
                        row_cap,
                        60,
                        configuration.measurement_basis,
                    )
                    pure_60["model_version"] = row.version
                    pure_60["configuration"] = configuration_payload(configuration, row_cap)
                    pure_60["provenance"] = {
                        "series": row.version,
                        "slot_at": row.slot_at.isoformat(),
                        "issued_at": row.issued_at.isoformat(),
                        "members": list(row.diagnostics["members"]),
                    }
                    pure_flags = pure_60["quality_flags"]
                    assert isinstance(pure_flags, list)
                    pure_60["quality_flags"] = [
                        flag for flag in pure_flags if flag != "unvalidated_plant_proxy"
                    ]
                    assert row.payloads["60"] == pure_60

            logged = [
                record.getMessage()
                for record in caplog.records
                if "method_quarter_payload_failed" in record.getMessage()
            ]
            when = REFERENCE + 50 * MINUTE
            scene.cycle(when)
            delivery = NotificationDelivery.objects.get(
                schedule__region_id=scene.system.region.pk, scheduled_for=when
            )
            assert process_notification(delivery.pk, when)
            assert len(mail.outbox) == 1
            message = mail.outbox[0]
            assert isinstance(message, EmailMultiAlternatives)
            ((html, mimetype),) = message.alternatives
            assert mimetype == "text/html"
            assert isinstance(html, str)
            ((_, workbook_bytes, _),) = message.attachments
            assert isinstance(workbook_bytes, bytes)
            link = f"/app/w/{scene.system.tenant.pk}/plants/{scene.system.region.pk}/"
            email_bundle = (
                str(message.subject),
                message.body.replace(link, "/app/w/1/plants/1/"),
                html.replace(link, "/app/w/1/plants/1/"),
                workbook_bytes,
            )

            client = Client()
            client.force_login(scene.system.member)
            resp = client.get(
                f"/api/tenants/{scene.system.tenant.pk}/regions/{scene.system.region.pk}"
                f"/plants/{scene.plant.pk}/forecast/",
                {"date": TOMORROW.isoformat(), "resolution_minutes": "15"},
            )
            assert resp.status_code == 200
            served_minutes = int(resp.json()["result"]["resolution_minutes"])
            return (
                [_normalize_hourly(row) for row in rows],
                email_bundle,
                logged,
                scene.plant.pk,
                served_minutes,
            )

    clean_hourly, clean_email, clean_logs, _, clean_served = _run_morning(None)
    assert clean_logs == []
    assert clean_served == 15

    faulted_hourly, faulted_email, faulted_logs, faulted_plant_id, faulted_served = _run_morning(
        failure_stage
    )
    assert faulted_hourly == clean_hourly
    assert faulted_email == clean_email
    assert len(faulted_logs) == 3
    assert all(f"plant_id={faulted_plant_id}" in message for message in faulted_logs)
    assert faulted_served == 60


@pytest.mark.parametrize("failure_stage", ["disaggregate", "scenario"])
def test_archive_quarter_failure_is_isolated_and_preserves_hourly_issuance(
    monkeypatch: pytest.MonkeyPatch,
    failure_stage: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    from django.db import transaction

    from pyracast.forecast_method import quarters as quarters_mod
    from pyracast.plants import forecast_archive as archive_mod

    day = date(2026, 11, 10)
    system, plant = make_provider_plant(
        monkeypatch, mounting_type="tracking", label=f"fail-{failure_stage}"
    )
    SiteBinding.objects.filter(pk=system.binding.pk).update(dc_capacity_kw=1)
    monkeypatch.setattr(timezone, "now", lambda: NOW - timedelta(minutes=1))
    incident(system, plant, NOW - timedelta(hours=1), None)
    monkeypatch.setattr(timezone, "now", lambda: NOW)
    snap = snapshot_for(system, day, collected_at=NOW)

    with transaction.atomic():
        clean_prepared = prepare_forecast_issuances(snap)
        save_forecast_issuances(clean_prepared, snap, NOW, plant=plant)
        clean_issuance = ForecastIssuance.objects.get(plant=plant, target_date=day)
        assert set(clean_issuance.payloads) == {"15", "60"}
        assert set(clean_issuance.outage_scenarios) == {"15", "60"}
        assert clean_issuance.outage_scenarios["60"] is not None
        clean_payload_60 = clean_issuance.payloads["60"]
        clean_scenario_60 = clean_issuance.outage_scenarios["60"]
        transaction.set_rollback(True)

    if failure_stage == "disaggregate":

        def boom_disaggregate(*args: object, **kwargs: object) -> object:
            raise RuntimeError("archive quarter math fault")

        monkeypatch.setattr(quarters_mod, "quarter_energies", boom_disaggregate)
    else:

        def boom_scenario(*args: object, **kwargs: object) -> object:
            raise RuntimeError("archive quarter scenario fault")

        monkeypatch.setattr(archive_mod, "quarter_archive_scenario", boom_scenario)

    caplog.clear()
    prepared = prepare_forecast_issuances(snap)
    save_forecast_issuances(prepared, snap, NOW, plant=plant)

    issuance = ForecastIssuance.objects.get(plant=plant, target_date=day)
    assert set(issuance.payloads) == {"60"}
    assert set(issuance.outage_scenarios) == {"60"}
    assert issuance.payloads["60"]["complete"] is True
    assert issuance.payloads["60"] == clean_payload_60
    assert issuance.outage_scenarios["60"] == clean_scenario_60

    from pyracast.plants.capacity import capacity_rows
    from pyracast.plants.forecast_archive import ARCHIVE_SELECTION_POLICY
    from pyracast.plants.forecasting import forecast_payload
    from pyracast.plants.transfer import transfer_model
    from pyracast.solar import forecast_cutoff

    configuration = plant.current_configuration
    assert configuration is not None
    cap_rows = capacity_rows(capacity_of(plant))
    model = transfer_model(configuration, None, cap_rows)
    pure_60 = forecast_payload(
        configuration, snap, None, day, 60, model_version=model, rows=cap_rows
    )
    pure_provenance = pure_60["provenance"]
    assert isinstance(pure_provenance, dict)
    pure_provenance.update(
        selection_policy=ARCHIVE_SELECTION_POLICY,
        collected_at=snap.collected_at.isoformat(),
        published_at=NOW.isoformat(),
        selection_cutoff=forecast_cutoff(day, configuration).isoformat(),
        calibration_id=None,
        model_version=model,
        factor=1.0,
    )
    assert issuance.payloads["60"] == pure_60
    logged = [
        record.getMessage()
        for record in caplog.records
        if "archive_quarter_payload_failed" in record.getMessage()
    ]
    assert len(logged) == 1
    assert f"plant_id={plant.pk}" in logged[0]
    assert f"day={day.isoformat()}" in logged[0]


@pytest.mark.parametrize("defect", ["missing_dated_facts", "mismatched_cap"])
def test_figures_isolates_missing_dated_facts_and_mismatched_cap(
    monkeypatch: pytest.MonkeyPatch,
    defect: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    from pyracast.forecast_method.contract import DatedFacts, DatedLayout, PlantFacts, Site
    from pyracast.forecast_method.method import OPEN_BLEND_V2_TRACKER
    from pyracast.method_forecasts.payloads import figures
    from tests.support.method_issues import VERSION

    system, plant = neutral_plant(monkeypatch)
    enroll(system, plant, monkeypatch)
    plant.refresh_from_db()
    configuration = plant.current_configuration
    assert configuration is not None
    day = date(2026, 11, 29)
    start, _ = local_day_bounds(day, configuration.timezone)
    day_forecast = DayForecast(
        day=day,
        status="issued",
        members_used=(Member.ICON_GLOBAL, Member.GFS),
        hours=tuple(
            HourForecast(start + timedelta(hours=h), 20.0 if 9 <= h < 15 else 0.0, "blend")
            for h in range(24)
        ),
        diagnostics=DayDiagnostics({}, {}, 120.0, 400, 30),
        stages=None,
    )
    if defect == "missing_dated_facts":
        plant_facts = PlantFacts(
            Site(configuration.latitude, configuration.longitude, 1000.0),
            configuration.timezone,
            (),
            (),
        )
    else:
        plant_facts = PlantFacts(
            Site(configuration.latitude, configuration.longitude, 1000.0),
            configuration.timezone,
            (DatedFacts(HISTORY_FROM, 92.0, 55.0),),
            (DatedLayout(HISTORY_FROM, (OPEN_BLEND_V2_TRACKER,)),),
        )

    caplog.clear()
    built = figures(
        day_forecast,
        plant_facts,
        Row(1, HISTORY_FROM, 70.0, 92.0),
        configuration,
        VERSION,
        start,
        start,
        label=start,
    )
    payloads = built["payloads"]
    outage_scenarios = built["outage_scenarios"]
    assert isinstance(payloads, dict)
    assert isinstance(outage_scenarios, dict)
    assert set(payloads) == {"60"}
    assert set(outage_scenarios) == {"60"}
    assert any("method_quarter_payload_failed" in r.getMessage() for r in caplog.records)


def test_quarters_keep_to_the_inverter_ac_that_an_outage_leaves(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pyracast.forecast_method.contract import DatedFacts, DatedLayout, PlantFacts, Site
    from pyracast.forecast_method.method import OPEN_BLEND_V2_TRACKER
    from pyracast.method_forecasts.payloads import figures
    from pyracast.shared_correction.base_record import InverterAcInService

    _, plant = neutral_plant(monkeypatch)
    configuration = plant.current_configuration
    assert configuration is not None
    day = date(2026, 12, 11)
    start, _ = local_day_bounds(day, configuration.timezone)
    noon = start + timedelta(hours=12)
    forecast_day = DayForecast(
        day=day,
        status="issued",
        members_used=(Member.ICON_GLOBAL, Member.GFS),
        hours=tuple(
            HourForecast(start + timedelta(hours=h), 5.0 if 8 <= h < 17 else 0.0, "blend")
            for h in range(24)
        ),
        diagnostics=DayDiagnostics({}, {}, 45.0, 400, 30),
        stages=None,
    )
    plant_facts = PlantFacts(
        Site(configuration.latitude, configuration.longitude, 1000.0),
        configuration.timezone,
        (DatedFacts(HISTORY_FROM, 92.0, 55.0),),
        (DatedLayout(HISTORY_FROM, (OPEN_BLEND_V2_TRACKER,)),),
    )

    def quarter_powers(*inverter_ac: InverterAcInService) -> list[float]:
        payloads: Any = figures(
            forecast_day,
            plant_facts,
            Row(1, HISTORY_FROM, 55.0, 92.0),
            configuration,
            "open-blend-v5",
            start,
            start,
            label=start,
            inverter_ac=inverter_ac,
        )["payloads"]
        energies = [item["energy_mwh"] for item in payloads["15"]["intervals"]]
        for hour, item in enumerate(payloads["60"]["intervals"]):
            assert sum(energies[4 * hour : 4 * hour + 4]) == pytest.approx(item["energy_mwh"])
        return [4 * energy for energy in energies]

    whole = quarter_powers()
    assert max(whole[:48]) > 5.0
    assert max(whole[48:]) > 5.0
    until_noon = quarter_powers(InverterAcInService(start, 5.0), InverterAcInService(noon, None))
    assert max(until_noon[:48]) <= 5.0
    assert until_noon[48:] == whole[48:]
