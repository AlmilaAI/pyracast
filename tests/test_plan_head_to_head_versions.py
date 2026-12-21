from datetime import datetime, timedelta
from decimal import Decimal
from io import BytesIO

import pytest
from django.apps import apps
from openpyxl import load_workbook

from pyracast.accounts.authorization import Member as WorkspaceMember
from pyracast.incidents.operations import save_incident
from pyracast.irradiance import local_day_bounds
from pyracast.plants.models import MeasurementBasis
from pyracast.plants.plan_source import day_ahead_decision_cutoff
from tests.support.series_reads import (
    HOUR,
    SeriesReads,
    local_day,
    official_day,
    official_mapping,
)
from tests.support.series_reads import series_reads_fixture as series_reads_fixture

pytestmark = pytest.mark.django_db(transaction=True)


def test_plan_head_to_head_excludes_stopped_hours_and_gates_on_version_commit_cutoff(
    series_reads: SeriesReads,
) -> None:
    try:
        version_model = apps.get_model("plants", "MethodIssueVersion")
    except LookupError as error:
        raise AssertionError("MethodIssueVersion model does not exist yet") from error

    read = series_reads
    day = local_day(-1)
    start, _ = local_day_bounds(day, read.system.region.timezone)
    cutoff = day_ahead_decision_cutoff(day)
    read.meter(-1, energy_mwh=20)
    mapping = official_mapping(read, MeasurementBasis.NET_EXPORT)
    official_day(read, mapping, -1, energy={h: Decimal("25") for h in range(7, 17)})

    # Issue made well before cutoff, with a 2-hour recorded full stop (10:00-12:00).
    issue = read.issue(-1, issued_at=cutoff - timedelta(hours=4), power_mw=30)
    save_incident(
        WorkspaceMember(read.system.member),
        read.system.tenant.pk,
        read.system.region.pk,
        read.plant.pk,
        kind="grid",
        title="Stop",
        notes="",
        starts_at=start + 10 * HOUR,
        ends_at=start + 12 * HOUR,
        effect="plant_stopped",
        stations_out=[],
        available_dc_mw=None,
    )

    # 1. Before any late version: issue committed before cutoff -> head-to-head on scored hours.
    [compared] = read.compare(-1, -1, plan_mode="automatic")
    plan = compared["plan_comparison"]
    assert plan is not None
    assert plan["forecast_slot_at"] is not None
    assert plan["plan_error_mwh"] is None
    stopped_plan = [
        h
        for h in plan["hours"]
        if datetime.fromisoformat(h["start"]) >= start + 10 * HOUR
        and datetime.fromisoformat(h["end"]) <= start + 12 * HOUR
    ]
    assert len(stopped_plan) == 2
    for h in stopped_plan:
        assert h["scored"] is False
        assert h["plan_error_mwh"] is None
        assert h["forecast_error_mwh"] is None
        assert h["closer"] is None

    # 2. Version committed AFTER the D-1 cutoff -> plan column kept, no head-to-head verdict.
    version_model.objects.create(
        issue=issue,
        plant=read.plant,
        capacity=issue.capacity,
        version_number=1,
        call_fingerprint="a" * 64,
        day_fingerprint="b" * 64,
        incident_revision_ids=[],
        reason="outage_record",
        calculated_at=cutoff + timedelta(hours=2),
        committed_at=cutoff + timedelta(hours=2, minutes=1),
        inputs=issue.inputs,
        diagnostics=issue.diagnostics,
        payloads=issue.payloads,
        steps=issue.steps,
        stages=issue.stages,
    )
    [after_late_version] = read.compare(-1, -1, plan_mode="automatic")
    late_plan = after_late_version["plan_comparison"]
    assert late_plan is not None
    assert late_plan["forecast_slot_at"] is None
    assert late_plan["hourly_verdict"] is None
    assert late_plan["daily_verdict"] is None


def test_changed_version_committed_before_cutoff_wins_head_to_head_in_api_and_workbook(
    series_reads: SeriesReads,
) -> None:
    version_model = apps.get_model("plants", "MethodIssueVersion")
    read = series_reads
    zone = read.system.region.timezone
    mapping = official_mapping(read, MeasurementBasis.NET_EXPORT)

    # Seed two past days: -2 (clean) and -1 (2-hour full stop 10:00-12:00).
    # Actual = 20 MWh/h, plan = 25 MWh/h (err 5), as-issued = 40 MWh/h (err 20).
    # Pre-cutoff changed version = 21 MWh/h (error 1 MWh/h) -> flips verdict from plan to forecast!
    issues = {}
    for offset in (-2, -1):
        day = local_day(offset)
        cutoff = day_ahead_decision_cutoff(day)
        read.meter(offset, energy_mwh=0, by_hour={h: 20.0 for h in range(6, 19)})
        official_day(read, mapping, offset, energy={h: Decimal("25") for h in range(6, 19)})
        issues[offset] = read.issue(
            offset,
            issued_at=cutoff - timedelta(hours=4),
            power_mw=0.0,
            by_hour={h: 40.0 for h in range(6, 19)},
        )

    stop_day = local_day(-1)
    stop_start, _ = local_day_bounds(stop_day, zone)
    save_incident(
        WorkspaceMember(read.system.member),
        read.system.tenant.pk,
        read.system.region.pk,
        read.plant.pk,
        kind="grid",
        title="Midday stop",
        notes="",
        starts_at=stop_start + 10 * HOUR,
        ends_at=stop_start + 12 * HOUR,
        effect="plant_stopped",
        stations_out=[],
        available_dc_mw=None,
    )

    # Before the changed version, the plan beats the 40 MWh/h as-issued forecast on both days.
    before_days = read.compare(-2, -1, plan_mode="automatic")
    assert before_days[0]["plan_comparison"]["hourly_verdict"]["closer"] == "plan"
    assert before_days[0]["plan_comparison"]["daily_verdict"]["closer"] == "plan"
    assert before_days[1]["plan_comparison"]["hourly_verdict"]["closer"] == "plan"

    # Commit changed versions BEFORE each day's D-1 decision cutoff with 21 MWh/h figures.
    for offset in (-2, -1):
        day = local_day(offset)
        cutoff = day_ahead_decision_cutoff(day)
        issue = issues[offset]
        payloads, _, steps = read._payloads(
            day,
            slot_at=issue.slot_at,
            issued_at=issue.issued_at,
            damage=False,
            partial=False,
            frozen=False,
            power_mw=0.0,
            by_hour={h: 21.0 for h in range(6, 19)},
        )
        version_model.objects.create(
            issue=issue,
            plant=read.plant,
            capacity=issue.capacity,
            version_number=1,
            call_fingerprint=f"{abs(offset):064x}",
            day_fingerprint=f"{abs(offset) + 16:064x}",
            incident_revision_ids=[],
            reason="outage_record",
            calculated_at=cutoff - timedelta(minutes=30),
            committed_at=cutoff - timedelta(minutes=20),
            inputs=issue.inputs,
            diagnostics={**issue.diagnostics, "meter_days": 14},
            payloads=payloads,
            steps=steps,
            stages=issue.stages,
        )

    # 1. API: pre-cutoff changed versions qualify for head-to-head and beat the plan on both days;
    #    stopped hours on day -1 remain unscored with 0 forecast and None differences.
    after_days = read.compare(-2, -1, plan_mode="automatic")
    clean_plan = after_days[0]["plan_comparison"]
    stopped_day_plan = after_days[1]["plan_comparison"]
    assert clean_plan["forecast_slot_at"] is not None
    assert clean_plan["hourly_verdict"]["closer"] == "forecast"
    assert clean_plan["daily_verdict"]["closer"] == "forecast"
    assert clean_plan["forecast_hourly_mae_mwh"] == pytest.approx(1.0)
    assert clean_plan["plan_hourly_mae_mwh"] == pytest.approx(5.0)

    assert stopped_day_plan["forecast_slot_at"] is not None
    assert stopped_day_plan["hourly_verdict"]["closer"] == "forecast"
    assert stopped_day_plan["forecast_hourly_mae_mwh"] == pytest.approx(1.0)
    assert stopped_day_plan["plan_hourly_mae_mwh"] == pytest.approx(5.0)
    stopped_hours = [
        h
        for h in stopped_day_plan["hours"]
        if datetime.fromisoformat(h["start"]) >= stop_start + 10 * HOUR
        and datetime.fromisoformat(h["end"]) <= stop_start + 12 * HOUR
    ]
    assert len(stopped_hours) == 2
    for hour in stopped_hours:
        assert hour["scored"] is False
        assert hour["forecast_error_mwh"] is None
        assert hour["plan_error_mwh"] is None
        assert hour["closer"] is None

    # 2. Excel workbook reflects the pre-cutoff versions across Daily, Hourly, and Basis sheets.
    export = read.client.get(
        f"/api/tenants/{read.system.tenant.pk}/regions/{read.system.region.pk}"
        f"/plants/{read.plant.pk}/performance/export/",
        {
            "start_date": local_day(-2).isoformat(),
            "end_date": local_day(-1).isoformat(),
            "plan_mode": "automatic",
        },
    )
    assert export.status_code == 200
    wb = load_workbook(BytesIO(export.content))
    daily_rows = list(wb["Daily comparison"].iter_rows(min_row=2, values_only=True))
    assert len(daily_rows) == 2
    # Daily rows: Pyracast hourly MAE (1.0) < Plan hourly MAE (5.0), Forecast time populated.
    clean_headers = [str(cell.value or "") for cell in wb["Daily comparison"][1]]
    pyracast_mae_col = next(
        idx for idx, h in enumerate(clean_headers) if "Pyracast average hourly error" in h
    )
    plan_mae_col = next(
        idx for idx, h in enumerate(clean_headers) if "Plant plan average hourly error" in h
    )
    forecast_time_col = next(idx for idx, h in enumerate(clean_headers) if h == "Forecast time")
    assert daily_rows[0][pyracast_mae_col] == pytest.approx(1.0)
    assert daily_rows[0][plan_mae_col] == pytest.approx(5.0)
    assert daily_rows[0][forecast_time_col] is not None
    assert daily_rows[1][pyracast_mae_col] == pytest.approx(1.0)
    assert daily_rows[1][plan_mae_col] == pytest.approx(5.0)
    assert daily_rows[1][forecast_time_col] is not None

    hourly_sheet = wb["Hourly comparison"]
    hourly_headers = [str(cell.value or "") for cell in hourly_sheet[1]]
    pyracast_col = next(idx for idx, h in enumerate(hourly_headers) if h.startswith("Pyracast ("))
    pyracast_diff_col = next(
        idx for idx, h in enumerate(hourly_headers) if "Pyracast" in h and "actual" in h
    )
    plan_diff_col = next(
        idx for idx, h in enumerate(hourly_headers) if "Plan" in h and "actual" in h
    )
    hourly_rows = list(hourly_sheet.iter_rows(min_row=2, values_only=True))
    versioned_daylight = [row for row in hourly_rows if row[pyracast_col] == pytest.approx(21.0)]
    stopped_workbook_rows = [
        row for row in hourly_rows if row[pyracast_col] == 0 and row[2] == pytest.approx(20.0)
    ]
    assert len(versioned_daylight) >= 16
    assert all(row[pyracast_diff_col] == pytest.approx(1.0) for row in versioned_daylight)
    assert all(row[plan_diff_col] == pytest.approx(5.0) for row in versioned_daylight)
    assert len(stopped_workbook_rows) == 2
    assert all(row[pyracast_diff_col] is None for row in stopped_workbook_rows)
    assert all(row[plan_diff_col] is None for row in stopped_workbook_rows)

    basis_rows = list(wb["Forecast basis"].iter_rows(min_row=8, values_only=True))
    assert len(basis_rows) == 2
    assert all(row[3] == "Issued" for row in basis_rows)
    assert all(row[2] is not None for row in basis_rows)


def test_licensed_automatic_plan_head_to_head_uses_plan_gate_despite_late_version_and_picker(
    series_reads: SeriesReads,
) -> None:
    from datetime import UTC, time
    from zoneinfo import ZoneInfo

    from pyracast.plants.models import LicenceKind, MethodIssueVersion, RegimeOrigin, SellerKind
    from pyracast.plants.regime import InitialRegime, declare_initial_regime

    read = series_reads
    market = ZoneInfo("Europe/Istanbul")
    declare_initial_regime(
        read.system.member,
        read.plant,
        read.system.region,
        InitialRegime(
            licence_kind=LicenceKind.LICENSED,
            seller=SellerKind.SELF,
            feeds_consumer_at_connection_point=None,
        ),
        local_day(-30),
        origin=RegimeOrigin.WORKSPACE,
    )
    day = local_day(-1)
    prev = day - timedelta(days=1)
    read.meter(-1, energy_mwh=0, by_hour=dict.fromkeys(range(7, 18), 20.0))
    mapping = official_mapping(read, MeasurementBasis.NET_EXPORT)
    official_day(read, mapping, -1, energy=dict.fromkeys(range(7, 18), Decimal("25")))

    # 08:50 issue (power 30), 14:00 plan-gate issue (power 22, beats plan 25 vs actual 20),
    # and post-15:25 version V2 committed at 18:00 (power 20.5, closest to actual 20!).
    early = read.issue(
        -1,
        slot_at=datetime.combine(prev, time(8, 50), market).astimezone(UTC),
        issued_at=datetime.combine(prev, time(8, 55), market).astimezone(UTC),
        power_mw=30,
    )
    plan_issue = read.issue(
        -1,
        slot_at=datetime.combine(prev, time(14, 0), market).astimezone(UTC),
        issued_at=datetime.combine(prev, time(14, 5), market).astimezone(UTC),
        power_mw=22,
    )
    v2_payloads, _, v2_steps = read._payloads(
        day,
        slot_at=plan_issue.slot_at,
        issued_at=plan_issue.issued_at,
        damage=False,
        partial=False,
        frozen=False,
        power_mw=20.5,
    )
    MethodIssueVersion.objects.create(
        issue=plan_issue,
        plant=read.plant,
        capacity=plan_issue.capacity,
        version_number=1,
        call_fingerprint="1" * 64,
        day_fingerprint="2" * 64,
        incident_revision_ids=[],
        reason="outage_record",
        calculated_at=datetime.combine(prev, time(17, 55), market).astimezone(UTC),
        committed_at=datetime.combine(prev, time(18, 0), market).astimezone(UTC),
        inputs=plan_issue.inputs,
        diagnostics=plan_issue.diagnostics,
        payloads=v2_payloads,
        steps=v2_steps,
        stages=plan_issue.stages,
    )
    v1_early_payloads, _, v1_early_steps = read._payloads(
        day,
        slot_at=early.slot_at,
        issued_at=early.issued_at,
        damage=False,
        partial=False,
        frozen=False,
        power_mw=30.0,
    )
    MethodIssueVersion.objects.create(
        issue=early,
        plant=read.plant,
        capacity=early.capacity,
        version_number=1,
        call_fingerprint="3" * 64,
        day_fingerprint="2" * 64,
        incident_revision_ids=[],
        reason="outage_record",
        calculated_at=datetime.combine(prev, time(17, 55), market).astimezone(UTC),
        committed_at=datetime.combine(prev, time(18, 0), market).astimezone(UTC),
        inputs=early.inputs,
        diagnostics=early.diagnostics,
        payloads=v1_early_payloads,
        steps=v1_early_steps,
        stages=early.stages,
    )

    # Ordinary closest-pick still uses V2 (20.5 MW -> 225.5 MWh), while Automatic plan head-to-head
    # keeps its verdict using the 15:25 plan-gate figure (22 MW -> 242 MWh) instead of dropping Q2d.
    [auto] = read.compare(-1, -1, plan_mode="automatic")
    assert auto["predicted_energy_mwh"] == pytest.approx(225.5)
    assert auto["error_mwh"] == pytest.approx(5.5)
    plan = auto["plan_comparison"]
    assert plan is not None
    assert datetime.fromisoformat(plan["forecast_slot_at"]) == plan_issue.slot_at
    assert plan["forecast_energy_mwh"] == pytest.approx(242.0)
    assert plan["forecast_error_mwh"] == pytest.approx(22.0)
    assert plan["plan_error_mwh"] == pytest.approx(55.0)
    assert plan["hourly_verdict"]["closer"] == "forecast"
    assert plan["daily_verdict"]["closer"] == "forecast"
    assert plan["daily_verdict"]["margin_mwh"] == pytest.approx(33.0)

    # Picking forecast_time=08:50 alters ordinary accuracy without changing gates or head-to-head.
    [picked] = read.compare(-1, -1, plan_mode="automatic", forecast_time="08:50")
    assert picked["predicted_energy_mwh"] == pytest.approx(330.0)
    assert picked["counted_forecasts"] == auto["counted_forecasts"]
    assert picked["plan_comparison"]["forecast_slot_at"] == plan["forecast_slot_at"]
    assert picked["plan_comparison"]["forecast_energy_mwh"] == pytest.approx(242.0)
    assert picked["plan_comparison"]["daily_verdict"] == plan["daily_verdict"]
