from copy import deepcopy
from datetime import datetime, time, timedelta
from decimal import Decimal
from io import BytesIO
from zoneinfo import ZoneInfo

import pytest
from django.apps import apps
from openpyxl import load_workbook

from pyracast.accounts.authorization import Member as WorkspaceMember
from pyracast.incidents.operations import save_incident
from pyracast.local_time import local_day_bounds
from pyracast.metering.models import (
    OfficialScheduleHour,
    OfficialScheduleMapping,
    OfficialScheduleUnit,
)
from pyracast.metering.official_schedules import production_plant_code
from pyracast.plants.models import (
    LicenceKind,
    MeasurementBasis,
    ProductionObservation,
    RegimeOrigin,
    SellerKind,
)
from pyracast.plants.plan_source import plan_submission_deadline
from pyracast.plants.regime import InitialRegime, declare_initial_regime
from tests.support.domain import NOW
from tests.support.invariants import stored_again
from tests.support.official_schedule import record_link, stored_snapshot
from tests.support.series_reads import (
    HOUR,
    SeriesReads,
    local_day,
    official_day,
    official_mapping,
)
from tests.support.series_reads import series_reads_fixture as series_reads_fixture

pytestmark = pytest.mark.django_db(transaction=True)


def test_plan_head_to_head_excludes_stopped_hours_and_uses_version_before_1530(
    series_reads: SeriesReads,
) -> None:
    version_model = apps.get_model("plants", "MethodIssueVersion")
    read = series_reads
    day = local_day(-1)
    start, _ = local_day_bounds(day, read.system.region.timezone)
    deadline = plan_submission_deadline(day)
    read.meter(-1, energy_mwh=20)
    mapping = official_mapping(read, MeasurementBasis.NET_EXPORT)
    official_day(read, mapping, -1, energy={h: Decimal("25") for h in range(7, 17)})

    # Issue made well before 15:30, with a 2-hour recorded full stop (10:00-12:00).
    issue = read.issue(-1, issued_at=deadline - timedelta(hours=6), power_mw=30)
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

    # 1. Before any late version: issue committed before 15:30 -> paired on non-stopped hours.
    [compared] = read.compare(-1, -1)
    assert compared["plan_state"] == "paired"
    assert compared["forecast_slot_at"] is not None
    assert compared["plan_error_total_mwh"] is not None
    assert compared["lower_error"] == "plan"
    stopped_hours = [
        h
        for h in compared["hours"]
        if datetime.fromisoformat(h["start"]) >= start + 10 * HOUR
        and datetime.fromisoformat(h["end"]) <= start + 12 * HOUR
    ]
    assert len(stopped_hours) == 2
    for h in stopped_hours:
        assert h["outage"] is True
        assert h["scored"] is False
        assert h["plan_error_mwh"] is None
        assert h["forecast_error_mwh"] is None
        assert h["lower_error"] is None

    # 2. Version committed AFTER 15:30 -> Automatic keeps v0 (committed < 15:30), still paired.
    p_late, _, s_late = read._payloads(
        day,
        slot_at=issue.slot_at,
        issued_at=issue.issued_at,
        damage=False,
        partial=False,
        frozen=False,
        power_mw=21.0,
    )
    version_model.objects.create(
        issue=issue,
        plant=read.plant,
        capacity=issue.capacity,
        version_number=1,
        call_fingerprint="a" * 64,
        day_fingerprint="b" * 64,
        incident_revision_ids=[],
        reason="outage_record",
        calculated_at=deadline + timedelta(hours=1),
        committed_at=deadline + timedelta(hours=1, minutes=1),
        inputs=issue.inputs,
        diagnostics=issue.diagnostics,
        payloads=p_late,
        steps=s_late,
        stages=issue.stages,
    )
    [after_late_version] = read.compare(-1, -1)
    assert after_late_version["plan_state"] == "paired"
    assert after_late_version["forecast_error_average_mwh"] == pytest.approx(10.0)
    assert after_late_version["lower_error"] == "plan"


def test_changed_version_committed_before_1530_wins_head_to_head_in_api_and_workbook(
    series_reads: SeriesReads,
) -> None:
    version_model = apps.get_model("plants", "MethodIssueVersion")
    read = series_reads
    zone = read.system.region.timezone
    mapping = official_mapping(read, MeasurementBasis.NET_EXPORT)

    # Seed two past days: -2 (clean) and -1 (2-hour full stop 10:00-12:00).
    # Actual = 20 MWh/h, plan = 25 MWh/h (err 5), as-issued = 40 MWh/h (err 20).
    # Pre-15:30 changed version = 21 MWh/h (err 1) -> flips lower_error from plan to forecast!
    issues = {}
    for offset in (-2, -1):
        day = local_day(offset)
        deadline = plan_submission_deadline(day)
        read.meter(offset, energy_mwh=0, by_hour={h: 20.0 for h in range(6, 19)})
        official_day(read, mapping, offset, energy={h: Decimal("25") for h in range(6, 19)})
        issues[offset] = read.issue(
            offset,
            issued_at=deadline - timedelta(hours=6),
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
    before_days = read.compare(-2, -1)
    assert before_days[0]["lower_error"] == "plan"
    assert before_days[1]["lower_error"] == "plan"

    # Commit changed versions BEFORE each day's 15:30 deadline with 21 MWh/h figures.
    for offset in (-2, -1):
        day = local_day(offset)
        deadline = plan_submission_deadline(day)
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
            calculated_at=deadline - timedelta(minutes=30),
            committed_at=deadline - timedelta(minutes=20),
            inputs=issue.inputs,
            diagnostics={**issue.diagnostics, "meter_days": 14},
            payloads=payloads,
            steps=steps,
            stages=issue.stages,
        )

    # 1. API: pre-15:30 changed versions qualify and beat KGÜP on both days;
    #    stopped hours on day -1 remain unscored with 0 forecast and None differences.
    after_days = read.compare(-2, -1)
    clean_day, stopped_day = after_days
    assert clean_day["plan_state"] == "paired"
    assert clean_day["lower_error"] == "forecast"
    assert clean_day["forecast_error_average_mwh"] == pytest.approx(1.0)
    assert clean_day["plan_error_average_mwh"] == pytest.approx(5.0)

    assert stopped_day["plan_state"] == "paired"
    assert stopped_day["lower_error"] == "forecast"
    assert stopped_day["forecast_error_average_mwh"] == pytest.approx(1.0)
    assert stopped_day["plan_error_average_mwh"] == pytest.approx(5.0)
    stopped_hours = [
        h
        for h in stopped_day["hours"]
        if datetime.fromisoformat(h["start"]) >= stop_start + 10 * HOUR
        and datetime.fromisoformat(h["end"]) <= stop_start + 12 * HOUR
    ]
    assert len(stopped_hours) == 2
    for hour in stopped_hours:
        assert hour["outage"] is True
        assert hour["scored"] is False
        assert hour["forecast_error_mwh"] is None
        assert hour["plan_error_mwh"] is None
        assert hour["lower_error"] is None

    # 2. Excel workbook has exactly 2 sheets (Days, Hours), no Forecast basis sheet,
    #    reflects pre-15:30 versions, and leaves stopped hour differences empty.
    export = read.client.get(
        read.path("performance/export"),
        {
            "start_date": local_day(-2).isoformat(),
            "end_date": local_day(-1).isoformat(),
        },
        headers={"Accept-Language": "en"},
    )
    assert export.status_code == 200
    wb = load_workbook(BytesIO(export.content))
    try:
        assert wb.sheetnames == ["Days", "Hours"]
        days_sheet = wb["Days"]
        days_rows = list(days_sheet.iter_rows(values_only=True))
        header_idx = next(idx for idx, row in enumerate(days_rows) if row and row[0] == "Date")
        day_headers = [str(cell or "") for cell in days_rows[header_idx]]
        data_rows = [row for row in days_rows[header_idx + 1 :] if row and row[0] is not None]
        assert len(data_rows) == 2
        pyracast_err_col = day_headers.index("Pyracast hourly error, total (MWh)")
        plan_err_col = day_headers.index("KGÜP hourly error, total (MWh)")
        count_col = day_headers.index("Compared hours")
        forecast_time_col = day_headers.index("Forecast time")
        for row in data_rows:
            fc_err, pl_err, count = row[pyracast_err_col], row[plan_err_col], row[count_col]
            assert isinstance(fc_err, int | float | Decimal)
            assert isinstance(pl_err, int | float | Decimal)
            assert isinstance(count, int | float)
            assert float(fc_err) / float(count) == pytest.approx(1.0)
            assert float(pl_err) / float(count) == pytest.approx(5.0)
            assert row[forecast_time_col] is not None

        hourly_sheet = wb["Hours"]
        hourly_headers = [str(cell.value or "") for cell in hourly_sheet[1]]
        pyracast_col = hourly_headers.index("Pyracast (MWh)")
        pyracast_diff_col = hourly_headers.index("Pyracast \u2212 actual (MWh)")
        plan_diff_col = hourly_headers.index("KGÜP \u2212 actual (MWh)")
        status_col = hourly_headers.index("Status")
        hourly_rows = list(hourly_sheet.iter_rows(min_row=2, values_only=True))
        versioned_daylight = [
            row for row in hourly_rows if row[pyracast_col] == pytest.approx(21.0)
        ]
        stopped_workbook_rows = [row for row in hourly_rows if row[status_col] == "Outage"]
        assert len(versioned_daylight) >= 16
        assert all(row[pyracast_diff_col] == pytest.approx(1.0) for row in versioned_daylight)
        assert all(row[plan_diff_col] == pytest.approx(5.0) for row in versioned_daylight)
        assert len(stopped_workbook_rows) == 2
        assert all(row[pyracast_diff_col] is None for row in stopped_workbook_rows)
        assert all(row[plan_diff_col] is None for row in stopped_workbook_rows)
    finally:
        wb.close()


def test_plan_day_cutoff_excludes_after_1530_and_pairs_1250(
    series_reads: SeriesReads,
) -> None:
    read = series_reads
    zone = ZoneInfo(read.system.region.timezone)
    declare_initial_regime(
        read.system.member,
        read.plant,
        read.system.region,
        InitialRegime(licence_kind=LicenceKind.LICENSED, seller=SellerKind.SELF),
        local_day(-10),
        origin=RegimeOrigin.WORKSPACE,
    )
    mapping = official_mapping(read, MeasurementBasis.NET_EXPORT)
    daylight = dict.fromkeys(range(7, 18), 20.0)

    # (a) 09:50 (err 3) beats 12:50 (err 5), excludes D-2 (err 0) and excludes 17:50 (err 0.5).
    read.meter(-1, 0.0, by_hour=daylight)
    official_day(read, mapping, -1, energy={h: Decimal("25") for h in range(7, 18)})
    read.issue(
        -1,
        issued_at=datetime.combine(local_day(-3), time(9, 50), zone),
        power_mw=0.0,
        by_hour=daylight,
    )
    slot_0950 = datetime.combine(local_day(-2), time(9, 50), zone)
    issue_0950 = read.issue(
        -1, issued_at=slot_0950, power_mw=0.0, by_hour=dict.fromkeys(range(7, 18), 23.0)
    )
    read.issue(
        -1,
        issued_at=datetime.combine(local_day(-2), time(12, 50), zone),
        power_mw=0.0,
        by_hour=dict.fromkeys(range(7, 18), 25.0),
    )
    read.issue(
        -1,
        issued_at=datetime.combine(local_day(-2), time(17, 50), zone),
        power_mw=0.0,
        by_hour=dict.fromkeys(range(7, 18), 20.5),
    )
    [day_a] = read.compare(-1, -1)
    assert datetime.fromisoformat(day_a["forecast_slot_at"]) == slot_0950
    assert day_a["plan_state"] == "paired"
    assert day_a["lower_error"] == "forecast"
    assert read.forecast(-1)["selection"]["forecast_id"] == issue_0950.pk

    # (b) 12:50 (err 2) beats 09:50 (err 5) and IS paired with KGÜP (12:00 cut dropped).
    read.meter(-2, 0.0, by_hour=daylight)
    official_day(read, mapping, -2, energy={h: Decimal("25") for h in range(7, 18)})
    read.issue(
        -2,
        issued_at=datetime.combine(local_day(-3), time(9, 50), zone),
        power_mw=0.0,
        by_hour=dict.fromkeys(range(7, 18), 25.0),
    )
    slot_1250 = datetime.combine(local_day(-3), time(12, 50), zone)
    read.issue(-2, issued_at=slot_1250, power_mw=0.0, by_hour=dict.fromkeys(range(7, 18), 22.0))
    [day_b] = read.compare(-2, -2)
    assert datetime.fromisoformat(day_b["forecast_slot_at"]) == slot_1250
    assert day_b["plan_state"] == "paired"
    assert day_b["forecast_error_average_mwh"] == pytest.approx(2.0)
    assert day_b["plan_error_average_mwh"] == pytest.approx(5.0)
    assert day_b["lower_error"] == "forecast"


def test_plan_day_partial_kgup_ranks_common_hours_over_day_total(
    series_reads: SeriesReads,
) -> None:
    read = series_reads
    zone = ZoneInfo(read.system.region.timezone)
    declare_initial_regime(
        read.system.member,
        read.plant,
        read.system.region,
        InitialRegime(licence_kind=LicenceKind.LICENSED, seller=SellerKind.SELF),
        local_day(-10),
        origin=RegimeOrigin.WORKSPACE,
    )
    mapping = official_mapping(read, MeasurementBasis.NET_EXPORT)
    daylight = dict.fromkeys(range(7, 18), 20.0)

    # Partial KGÜP day: all daylight hours metered at 20 (night=0), KGÜP covers only 10:00.
    # Older B (09:50) has [24, 17] on 10:00/11:00 (common-hour err 4, day-total diff +1);
    # Newer A (12:50) has [21, 30] (common-hour err 1, day-total diff +11) -> A wins (1 < 4).
    read.meter(-3, 0.0, by_hour=daylight)
    day_c = local_day(-3)
    start_c, _ = local_day_bounds(day_c, read.system.region.timezone)
    snap_c = stored_snapshot(mapping, day_c, NOW - HOUR, digest="c" * 64)
    OfficialScheduleHour.objects.create(
        snapshot=snap_c, interval_start=start_c + 10 * HOUR, planned_mwh=Decimal("25")
    )
    read.issue(
        -3,
        issued_at=datetime.combine(local_day(-4), time(9, 50), zone),
        power_mw=0.0,
        by_hour=daylight | {10: 24.0, 11: 17.0},
    )
    slot_a_c = datetime.combine(local_day(-4), time(12, 50), zone)
    issue_a_c = read.issue(
        -3,
        issued_at=slot_a_c,
        power_mw=0.0,
        by_hour=daylight | {10: 21.0, 11: 30.0},
    )
    [day_c_out] = read.compare(-3, -3)
    assert datetime.fromisoformat(day_c_out["forecast_slot_at"]) == slot_a_c
    assert day_c_out["plan_state"] == "paired"
    assert day_c_out["compared_intervals"] == 1
    assert day_c_out["forecast_error_total_mwh"] == pytest.approx(1.0)
    assert day_c_out["plan_error_total_mwh"] == pytest.approx(5.0)
    assert read.forecast(-3)["selection"]["forecast_id"] == issue_a_c.pk


def test_plan_day_strict_1530_boundary_on_versions_delayed_issue_and_exact_cutoff(
    series_reads: SeriesReads,
) -> None:
    version_model = apps.get_model("plants", "MethodIssueVersion")
    read = series_reads
    zone = ZoneInfo(read.system.region.timezone)
    declare_initial_regime(
        read.system.member,
        read.plant,
        read.system.region,
        InitialRegime(licence_kind=LicenceKind.LICENSED, seller=SellerKind.SELF),
        local_day(-10),
        origin=RegimeOrigin.WORKSPACE,
    )

    # (a) 09:50 has v0 (25, err 5) and v1 committed at exact 15:30:00 (21, err 1);
    # 12:50 has 23 (err 3) -> 12:50 wins; and when 09:50 is alone with v1 at 16:00,
    # Forecast online serves v0 (25), not v1 (21).
    daylight_20 = dict.fromkeys(range(7, 18), 20.0)
    read.meter(-1, 0.0, by_hour=daylight_20)
    day1 = local_day(-1)
    limit1 = datetime.combine(local_day(-2), time(15, 30), zone)
    issue_0950 = read.issue(
        -1,
        issued_at=datetime.combine(local_day(-2), time(9, 50), zone),
        power_mw=0.0,
        by_hour=dict.fromkeys(range(7, 18), 25.0),
    )
    slot_1250 = datetime.combine(local_day(-2), time(12, 50), zone)
    read.issue(
        -1,
        issued_at=slot_1250,
        power_mw=0.0,
        by_hour=dict.fromkeys(range(7, 18), 23.0),
    )
    p1, _, s1 = read._payloads(
        day1,
        slot_at=issue_0950.slot_at,
        issued_at=issue_0950.issued_at,
        damage=False,
        partial=False,
        frozen=False,
        power_mw=0.0,
        by_hour=dict.fromkeys(range(7, 18), 21.0),
    )
    version_model.objects.create(
        issue=issue_0950,
        plant=read.plant,
        capacity=issue_0950.capacity,
        version_number=1,
        call_fingerprint="1" * 64,
        day_fingerprint="2" * 64,
        incident_revision_ids=[],
        reason="outage_record",
        calculated_at=limit1,
        committed_at=limit1,
        inputs=issue_0950.inputs,
        diagnostics=issue_0950.diagnostics,
        payloads=p1,
        steps=s1,
        stages=issue_0950.stages,
    )
    [comp1] = read.compare(-1, -1)
    assert datetime.fromisoformat(comp1["forecast_slot_at"]) == slot_1250

    read.meter(-2, 0.0, by_hour=daylight_20)
    day2 = local_day(-2)
    limit2 = datetime.combine(local_day(-3), time(15, 30), zone)
    solo = read.issue(
        -2,
        issued_at=datetime.combine(local_day(-3), time(9, 50), zone),
        power_mw=0.0,
        by_hour=dict.fromkeys(range(7, 18), 25.0),
    )
    p2, _, s2 = read._payloads(
        day2,
        slot_at=solo.slot_at,
        issued_at=solo.issued_at,
        damage=False,
        partial=False,
        frozen=False,
        power_mw=0.0,
        by_hour=dict.fromkeys(range(7, 18), 21.0),
    )
    version_model.objects.create(
        issue=solo,
        plant=read.plant,
        capacity=solo.capacity,
        version_number=1,
        call_fingerprint="3" * 64,
        day_fingerprint="4" * 64,
        incident_revision_ids=[],
        reason="outage_record",
        calculated_at=limit2 + timedelta(minutes=25),
        committed_at=limit2 + timedelta(minutes=30),
        inputs=solo.inputs,
        diagnostics=solo.diagnostics,
        payloads=p2,
        steps=s2,
        stages=solo.stages,
    )
    online2 = read.forecast(-2)
    daylight_energy = [
        row["energy_mwh"]
        for row in online2["result"]["intervals"]
        if row["energy_mwh"] and row["energy_mwh"] > 0
    ]
    assert daylight_energy[0] == pytest.approx(25.0)

    # (b) 14:50 first published at 15:34 drops out beside 09:50.
    read.meter(-3, 0.0, by_hour=daylight_20)
    slot_3_0950 = datetime.combine(local_day(-4), time(9, 50), zone)
    read.issue(
        -3,
        issued_at=slot_3_0950,
        power_mw=0.0,
        by_hour=dict.fromkeys(range(7, 18), 23.0),
    )
    read.issue(
        -3,
        slot_at=datetime.combine(local_day(-4), time(14, 50), zone),
        issued_at=datetime.combine(local_day(-4), time(15, 34), zone),
        power_mw=0.0,
        by_hour=dict.fromkeys(range(7, 18), 20.5),
    )
    [comp3] = read.compare(-3, -3)
    assert datetime.fromisoformat(comp3["forecast_slot_at"]) == slot_3_0950

    # (c) Exact 15:30:00 slot_at and issued_at drops out beside 09:50.
    read.meter(-4, 0.0, by_hour=daylight_20)
    slot_4_0950 = datetime.combine(local_day(-5), time(9, 50), zone)
    read.issue(
        -4,
        issued_at=slot_4_0950,
        power_mw=0.0,
        by_hour=dict.fromkeys(range(7, 18), 23.0),
    )
    read.issue(
        -4,
        slot_at=datetime.combine(local_day(-5), time(15, 30), zone),
        issued_at=datetime.combine(local_day(-5), time(15, 30), zone),
        power_mw=0.0,
        by_hour=dict.fromkeys(range(7, 18), 20.5),
    )
    [comp4] = read.compare(-4, -4)
    assert datetime.fromisoformat(comp4["forecast_slot_at"]) == slot_4_0950


def test_official_kgup_link_span_and_licensed_15m_plan_day_hourly_rule(
    series_reads: SeriesReads,
) -> None:
    read = series_reads
    zone = ZoneInfo(read.system.region.timezone)
    read.plant.forecast_interval_minutes = 15
    read.plant.save(update_fields=("forecast_interval_minutes",))
    config = read.plant.current_configuration
    assert config is not None

    def seed_quarter_day(offset: int, *, p0950: float, p1750: float) -> tuple[datetime, datetime]:
        d = local_day(offset)
        start, _ = local_day_bounds(d, config.timezone)
        quarter = timedelta(minutes=15)
        rows = []
        for idx in range(96):
            val = Decimal("5.000000") if 7 <= (idx // 4) < 18 else Decimal("0.000000")
            rows.append(
                ProductionObservation(
                    plant=read.plant,
                    configuration=config,
                    measurement_basis=config.measurement_basis,
                    code_run=config.code_run,
                    starts_at=start + idx * quarter,
                    ends_at=start + (idx + 1) * quarter,
                    energy_mwh=val,
                    quality="valid",
                    source="meter",
                    recorded_by=read.system.member,
                )
            )
        ProductionObservation.objects.bulk_create(rows)
        slots = []
        for clock, power in ((time(9, 50), p0950), (time(17, 50), p1750)):
            slot = datetime.combine(local_day(offset - 1), clock, zone)
            issue = read.issue(
                offset, issued_at=slot, power_mw=0.0, by_hour=dict.fromkeys(range(7, 18), power)
            )
            assert issue.payloads is not None
            hourly = deepcopy(issue.payloads["60"])
            q_payload = deepcopy(hourly)
            q_payload["resolution_minutes"] = 15
            q_payload["intervals"] = [
                {
                    "start": (start + idx * quarter).isoformat(),
                    "end": (start + (idx + 1) * quarter).isoformat(),
                    "mean_power_mw": power if 7 <= (idx // 4) < 18 else 0.0,
                    "energy_mwh": (power / 4.0) if 7 <= (idx // 4) < 18 else 0.0,
                    "partial_energy_mwh": (power / 4.0) if 7 <= (idx // 4) < 18 else 0.0,
                    "coverage_fraction": 1.0,
                    "complete": True,
                    "quality_flags": [],
                }
                for idx in range(96)
            ]
            stored_again(
                issue,
                payloads={"15": q_payload, "60": hourly},
                outage_scenarios={"15": None, "60": None},
            )
            slots.append(slot)
        return slots[0], slots[1]

    # Official link with starts_on = D-3, ends_before = D-1 (no PlantRegime row).
    mapping = OfficialScheduleMapping.objects.create(
        plant=read.plant,
        starts_on=local_day(-3),
        ends_before=local_day(-1),
        measurement_basis=MeasurementBasis.NET_EXPORT,
        plant_eic=production_plant_code(read.plant.pk),
    )
    OfficialScheduleUnit.objects.create(
        mapping=mapping,
        organization_id=17,
        uevcb_id=29,
        uevcb_eic="40W0123456789ABC",
    )
    record_link(mapping)

    slot_m2_0950, _ = seed_quarter_day(-2, p0950=23.0, p1750=20.5)
    _, slot_m1_1750 = seed_quarter_day(-1, p0950=23.0, p1750=20.5)

    in_force_ans = read.read(
        "performance",
        start_date=local_day(-2).isoformat(),
        end_date=local_day(-2).isoformat(),
    )
    assert datetime.fromisoformat(in_force_ans["days"][0]["forecast_slot_at"]) == slot_m2_0950
    assert in_force_ans["comparison_interval_minutes"] == 60
    assert in_force_ans["plan_state"] == "missing"

    expired_ans = read.read(
        "performance",
        start_date=local_day(-1).isoformat(),
        end_date=local_day(-1).isoformat(),
    )
    assert datetime.fromisoformat(expired_ans["days"][0]["forecast_slot_at"]) == slot_m1_1750
    assert expired_ans["comparison_interval_minutes"] == 15
    assert expired_ans["plan_state"] == "none"

    # Licensed 15-minute plant without an official KGÜP link on day -1 uses hourly + pre-15:30.
    declare_initial_regime(
        read.system.member,
        read.plant,
        read.system.region,
        InitialRegime(licence_kind=LicenceKind.LICENSED, seller=SellerKind.SELF),
        local_day(-1),
        origin=RegimeOrigin.WORKSPACE,
    )
    licensed_no_link = read.read(
        "performance",
        start_date=local_day(-1).isoformat(),
        end_date=local_day(-1).isoformat(),
    )
    assert licensed_no_link["comparison_interval_minutes"] == 60
    assert licensed_no_link["plan_state"] == "none"
    assert datetime.fromisoformat(licensed_no_link["days"][0]["forecast_slot_at"]).astimezone(
        zone
    ).time() == time(9, 50)


def test_fixed_forecast_time_before_and_after_1530_in_api_and_workbook(
    series_reads: SeriesReads,
) -> None:
    version_model = apps.get_model("plants", "MethodIssueVersion")
    read = series_reads
    zone = ZoneInfo(read.system.region.timezone)
    declare_initial_regime(
        read.system.member,
        read.plant,
        read.system.region,
        InitialRegime(licence_kind=LicenceKind.LICENSED, seller=SellerKind.SELF),
        local_day(-10),
        origin=RegimeOrigin.WORKSPACE,
    )
    mapping = official_mapping(read, MeasurementBasis.NET_EXPORT)
    day = local_day(-1)
    read.meter(-1, 20.0)
    official_day(read, mapping, -1, energy={h: Decimal("24") for h in range(7, 18)})
    issue_0950 = read.issue(
        -1, issued_at=datetime.combine(local_day(-2), time(9, 50), zone), power_mw=25.0
    )
    p1, _, s1 = read._payloads(
        day,
        slot_at=issue_0950.slot_at,
        issued_at=issue_0950.issued_at,
        damage=False,
        partial=False,
        frozen=False,
        power_mw=21.0,
    )
    version_model.objects.create(
        issue=issue_0950,
        plant=read.plant,
        capacity=issue_0950.capacity,
        version_number=1,
        call_fingerprint="7" * 64,
        day_fingerprint="8" * 64,
        incident_revision_ids=[],
        reason="outage_record",
        calculated_at=datetime.combine(local_day(-2), time(15, 55), zone),
        committed_at=datetime.combine(local_day(-2), time(16, 0), zone),
        inputs=issue_0950.inputs,
        diagnostics=issue_0950.diagnostics,
        payloads=p1,
        steps=s1,
        stages=issue_0950.stages,
    )
    read.issue(-1, issued_at=datetime.combine(local_day(-2), time(17, 50), zone), power_mw=20.5)

    # (a) forecast_times includes both 17:50 and 09:50
    auto = read.read("performance", start_date=day.isoformat(), end_date=day.isoformat())
    assert auto["forecast_times"] == ["17:50", "09:50"]

    # (b) fixed 09:50 serves v0 (25.0), not post-15:30 v1 (21.0), and stays paired
    fixed_0950 = read.read(
        "performance", start_date=day.isoformat(), end_date=day.isoformat(), forecast_time="09:50"
    )
    assert fixed_0950["plan_state"] == "paired"
    assert fixed_0950["days"][0]["hours"][0]["forecast_energy_mwh"] == pytest.approx(25.0)

    # (c) fixed 17:50 returns plan_state="late", omits KGÜP values, and workbook shows "After 15:30"
    fixed_1750 = read.read(
        "performance", start_date=day.isoformat(), end_date=day.isoformat(), forecast_time="17:50"
    )
    assert fixed_1750["plan_state"] == "late"
    assert fixed_1750["days"][0]["plan_state"] == "late"
    assert fixed_1750["plan_error_total_mwh"] is None
    assert all(h["planned_energy_mwh"] is None for h in fixed_1750["days"][0]["hours"])

    export = read.client.get(
        read.path("performance/export"),
        {"start_date": day.isoformat(), "end_date": day.isoformat(), "forecast_time": "17:50"},
        headers={"Accept-Language": "en"},
    )
    assert export.status_code == 200
    wb = load_workbook(BytesIO(export.content))
    try:
        assert wb.sheetnames == ["Days", "Hours"]
        days_values = [
            cell
            for row in wb["Days"].iter_rows(values_only=True)
            for cell in row
            if cell is not None
        ]
        assert "After 15:30" in days_values
        hours_values = [
            cell
            for row in wb["Hours"].iter_rows(values_only=True)
            for cell in row
            if cell is not None
        ]
        assert 24 not in hours_values
        assert 24.0 not in hours_values
    finally:
        wb.close()
# Run once beside this change.
