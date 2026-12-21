from datetime import datetime, time, timedelta
from decimal import Decimal
from io import BytesIO
from zoneinfo import ZoneInfo

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from openpyxl import load_workbook

from pyracast.accounts.authorization import Member as WorkspaceMember
from pyracast.incidents.operations import save_incident
from pyracast.irradiance import local_day_bounds
from pyracast.plants.day_reason import DayReason
from pyracast.plants.issue_choice import chosen_days
from pyracast.plants.models import (
    MeasurementBasis,
    MethodIssueVersion,
    Plant,
    ProductionObservation,
)
from tests.support.domain import NOW
from tests.support.series_reads import (
    HOUR,
    SeriesReads,
    local_day,
    official_day,
    official_mapping,
)
from tests.support.series_reads import series_reads_fixture as series_reads_fixture

pytestmark = pytest.mark.django_db(transaction=True)


def _save_stop(
    read: SeriesReads, start: datetime, end: datetime, *, effect: str = "plant_stopped"
) -> None:
    save_incident(
        WorkspaceMember(read.system.member),
        read.system.tenant.pk,
        read.system.region.pk,
        read.plant.pk,
        kind="grid",
        title="Outage",
        notes="",
        starts_at=start,
        ends_at=end,
        effect=effect,
        stations_out=[],
        available_dc_mw=None,
    )


def test_partly_stopped_hourly_day_excludes_stopped_hours_and_keeps_daily_in_force_error(
    series_reads: SeriesReads,
) -> None:
    read = series_reads
    day = local_day(-1)
    start, _ = local_day_bounds(day, read.system.region.timezone)
    read.meter(-1, energy_mwh=20)
    read.issue(-1, issued_at=start - timedelta(hours=15), power_mw=40)
    # Two-hour full stop during daylight (10:00-12:00 local).
    _save_stop(read, start + 10 * HOUR, start + 12 * HOUR, effect="plant_stopped")

    [compared] = read.compare(-1, -1)
    stopped = [
        h
        for h in compared["hours"]
        if datetime.fromisoformat(h["start"]) >= start + 10 * HOUR
        and datetime.fromisoformat(h["end"]) <= start + 12 * HOUR
    ]
    assert len(stopped) == 2
    for h in stopped:
        assert h["forecast_energy_mwh"] == 0.0
        assert h["outage"] is True
        assert h["scored"] is False
        assert h["forecast_error_mwh"] is None
    assert compared["compared_intervals"] == len(compared["hours"]) - 2
    assert compared["reason"] is None
    assert compared["forecast_error_total_mwh"] is not None

    # Excel workbook leaves difference cells empty on stopped hours while marking Outage status.
    export = read.client.get(
        f"/api/tenants/{read.system.tenant.pk}/regions/{read.system.region.pk}"
        f"/plants/{read.plant.pk}/performance/export/",
        {"start_date": day.isoformat(), "end_date": day.isoformat()},
        headers={"Accept-Language": "en"},
    )
    assert export.status_code == 200
    wb = load_workbook(BytesIO(export.content))
    try:
        hourly_sheet = wb["Hours"]
        headers = [str(cell.value or "") for cell in hourly_sheet[1]]
        fc_col = headers.index("Pyracast (MWh)")
        diff_col = headers.index("Pyracast \u2212 actual (MWh)")
        outage_col = headers.index("Outage")
        outage_rows = [
            row
            for row in hourly_sheet.iter_rows(min_row=2, values_only=True)
            if row[outage_col] == "Yes"
        ]
        assert len(outage_rows) == 2
        for row in outage_rows:
            assert row[fc_col] == 0
            assert row[diff_col] is None
    finally:
        wb.close()


def test_unknown_effect_outage_day_scores_unaffected_hours_and_marks_full_unknown_day(
    series_reads: SeriesReads,
) -> None:
    assert hasattr(DayReason, "OUTAGE_IMPACT_UNKNOWN"), "DayReason.OUTAGE_IMPACT_UNKNOWN missing"
    read = series_reads
    day = local_day(-1)
    start, _ = local_day_bounds(day, read.system.region.timezone)
    read.meter(-1, energy_mwh=20)
    read.issue(-1, issued_at=start - timedelta(hours=15), power_mw=40)
    _save_stop(read, start + 10 * HOUR, start + 12 * HOUR, effect="unknown")

    [compared] = read.compare(-1, -1)
    assert compared["reason"] is None
    assert compared["compared_intervals"] == len(compared["hours"]) - 2
    assert compared["forecast_error_total_mwh"] is not None
    affected = [h for h in compared["hours"] if h["outage"]]
    assert len(affected) == 2
    assert all(h["scored"] is False and h["forecast_error_mwh"] is None for h in affected)

    # Full-day unknown-effect outage leaves zero scored hours -> outage_impact_unknown.
    day_full = local_day(-2)
    start_full, end_full = local_day_bounds(day_full, read.system.region.timezone)
    read.meter(-2, energy_mwh=20)
    read.issue(-2, issued_at=start_full - timedelta(hours=15), power_mw=40)
    _save_stop(read, start_full, end_full, effect="unknown")

    [compared_full] = read.compare(-2, -2)
    assert compared_full["reason"] == "outage_impact_unknown"
    assert compared_full["compared_intervals"] == 0
    assert compared_full["forecast_error_total_mwh"] is None


def test_quarter_plant_partial_hour_stop_excludes_only_the_overlapped_quarter_and_keeps_15m_mode(
    series_reads: SeriesReads,
) -> None:
    read = series_reads
    read.plant.forecast_interval_minutes = 15
    read.plant.save(update_fields=("forecast_interval_minutes",))
    day = local_day(-1)
    start, end = local_day_bounds(day, read.system.region.timezone)
    configuration = read.plant.current_configuration
    assert configuration is not None
    # Seed 15-minute production rows.
    quarter = timedelta(minutes=15)
    cursor = start
    obs = []
    while cursor < end:
        obs.append(
            ProductionObservation(
                plant=read.plant,
                configuration=configuration,
                measurement_basis=configuration.measurement_basis,
                code_run=configuration.code_run,
                starts_at=cursor,
                ends_at=cursor + quarter,
                energy_mwh=5,
                recorded_by=read.system.member,
                source="meter",
            )
        )
        cursor += quarter
    ProductionObservation.objects.bulk_create(obs)

    issue = read.issue(-1, issued_at=start - timedelta(hours=15), power_mw=40)
    assert issue.payloads is not None
    # Add a coherent "15" payload matching the hourly payload.
    q_intervals = []
    for hour_row in issue.payloads["60"]["intervals"]:
        hs = datetime.fromisoformat(hour_row["start"])
        for q_idx in range(4):
            qs = hs + q_idx * quarter
            q_intervals.append(
                {
                    "start": qs.isoformat(),
                    "end": (qs + quarter).isoformat(),
                    "mean_power_mw": hour_row["mean_power_mw"],
                    "energy_mwh": hour_row["energy_mwh"] / 4.0,
                    "complete": True,
                }
            )

    # Build fresh issue with "15" payload (cannot update immutable MethodIssue).
    issue.delete()
    payloads = {
        **issue.payloads,
        "15": {**issue.payloads["60"], "resolution_minutes": 15, "intervals": q_intervals},
    }
    from pyracast.plants.models import MethodIssue

    MethodIssue.objects.create(
        plant=read.plant,
        capacity=issue.capacity,
        facts=issue.facts,
        configuration=configuration,
        version=issue.version,
        target_date=day,
        slot_at=issue.slot_at,
        reference_at=issue.reference_at,
        issued_at=issue.issued_at,
        cutoff_at=issue.cutoff_at,
        mode=issue.mode,
        status=issue.status,
        payloads=payloads,
        outage_scenarios={"60": None, "15": None},
        steps=issue.steps,
        inputs=issue.inputs,
        diagnostics=issue.diagnostics,
    )

    # Stop only 10:15-10:30 local (one quarter inside hour 10:00-11:00).
    stop_start = start + 10 * HOUR + quarter
    stop_end = stop_start + quarter
    _save_stop(read, stop_start, stop_end, effect="plant_stopped")

    answer = read.read("performance", start_date=day.isoformat(), end_date=day.isoformat())
    assert answer["comparison_interval_minutes"] == 15
    [compared] = answer["days"]
    unscored = [h for h in compared["hours"] if not h["scored"]]
    assert len(unscored) == 1
    assert datetime.fromisoformat(unscored[0]["start"]) == stop_start
    assert unscored[0]["outage"] is True
    assert unscored[0]["forecast_energy_mwh"] == 0.0
    assert unscored[0]["forecast_error_mwh"] is None
    assert compared["compared_intervals"] == len(compared["hours"]) - 1


def test_outage_day_candidate_and_version_scoring_stays_batched_as_days_grow(
    series_reads: SeriesReads,
) -> None:
    read = series_reads
    zone = read.system.region.timezone
    winners: dict[object, int] = {}
    for offset in range(-6, 0):
        day = local_day(offset)
        start, _ = local_day_bounds(day, zone)
        read.meter(offset, energy_mwh=20)
        closer_issue = read.issue(offset, issued_at=start - timedelta(hours=16), power_mw=45)
        farther_issue = read.issue(offset, issued_at=start - timedelta(hours=15), power_mw=50)
        winners[day] = closer_issue.pk
        for idx, (issue, power) in enumerate(((closer_issue, 21.0), (farther_issue, 35.0))):
            payloads, _, steps = read._payloads(
                day,
                slot_at=issue.slot_at,
                issued_at=issue.issued_at,
                damage=False,
                partial=False,
                frozen=False,
                power_mw=power,
            )
            MethodIssueVersion.objects.create(
                issue=issue,
                plant=read.plant,
                capacity=issue.capacity,
                version_number=1,
                call_fingerprint=f"{abs(offset):02d}{idx}" * 21 + "a",
                day_fingerprint=f"{idx}{abs(offset):02d}" * 21 + "b",
                incident_revision_ids=[],
                reason="outage_record",
                calculated_at=start - timedelta(hours=2),
                committed_at=start - timedelta(hours=1),
                inputs=issue.inputs,
                diagnostics=issue.diagnostics,
                payloads=payloads,
                steps=steps,
                stages=issue.stages,
            )
        _save_stop(read, start + 10 * HOUR, start + 12 * HOUR, effect="plant_stopped")
    # Versions above represent settled outage updates; clear the dirty flag set by _save_stop
    # and warm up the test client session so api_q2/api_q6 measure PerformanceView queries only.
    Plant.objects.filter(pk=read.plant.pk).update(forecast_updates_dirty_since=None)
    read.plant.forecast_updates_dirty_since = None

    with CaptureQueriesContext(connection) as chosen_q2:
        picked_2 = chosen_days(read.plant, local_day(-2), local_day(-1), now=NOW)
    with CaptureQueriesContext(connection) as chosen_q6:
        picked_6 = chosen_days(read.plant, local_day(-6), local_day(-1), now=NOW)

    assert len(picked_2) == 2
    for offset in range(-6, 0):
        day = local_day(offset)
        picked_issue = picked_6[day].issue
        assert picked_issue is not None
        assert picked_issue.pk == winners[day]
        assert picked_6[day].version is not None
    assert len(chosen_q6) == len(chosen_q2), (
        f"chosen_days queries grew from {len(chosen_q2)} (2 outage days) "
        f"to {len(chosen_q6)} (6 outage days)"
    )

    read.client.get("/api/session/")
    with CaptureQueriesContext(connection) as api_q2:
        compared_2 = read.compare(-2, -1)
    with CaptureQueriesContext(connection) as api_q6:
        compared_6 = read.compare(-6, -1)
    assert len(compared_2) == 2
    assert len(compared_6) == 6
    assert len(api_q6) == len(api_q2), (
        f"performance API queries grew from {len(api_q2)} (2 outage days) "
        f"to {len(api_q6)} (6 outage days)"
    )


def test_outage_hour_and_missing_value_day_agreement_and_full_outage_reason(
    series_reads: SeriesReads,
) -> None:
    read = series_reads
    zone = ZoneInfo(read.system.region.timezone)
    mapping = official_mapping(read, MeasurementBasis.NET_EXPORT)

    # Seed complete yesterday (-1) so day -2 is not treated as pending production_not_in_yet.
    read.meter(-1, 20.0)
    read.issue(-1, issued_at=datetime.combine(local_day(-2), time(9, 50), zone), power_mw=20.0)
    official_day(read, mapping, -1, energy={h: Decimal("20") for h in range(7, 18)})

    # Day -2: 10:00 (20/21/18 -> err +1/-2), 11:00 (20/18/23 -> err -2/+3),
    # 12:00 plant_stopped outage, 13:00 missing actual.
    day1 = local_day(-2)
    start1, _ = local_day_bounds(day1, read.system.region.timezone)
    read.meter(-2, 20.0)
    ProductionObservation.objects.filter(
        plant=read.plant, starts_at__gte=start1, starts_at__lt=start1 + 24 * HOUR
    ).exclude(starts_at__in=[start1 + 10 * HOUR, start1 + 11 * HOUR, start1 + 12 * HOUR]).delete()
    read.issue(
        -2,
        issued_at=datetime.combine(local_day(-3), time(9, 50), zone),
        power_mw=0.0,
        by_hour={10: 21.0, 11: 18.0, 12: 20.0, 13: 19.0},
    )
    official_day(
        read,
        mapping,
        -2,
        energy={10: Decimal("18"), 11: Decimal("23"), 12: Decimal("20"), 13: Decimal("22")},
    )
    _save_stop(read, start1 + 12 * HOUR, start1 + 13 * HOUR, effect="plant_stopped")

    [comp1] = read.compare(-2, -2)
    assert comp1["reason"] is None
    assert comp1["plan_state"] == "paired"
    assert comp1["compared_intervals"] == 2
    assert comp1["forecast_error_total_mwh"] == pytest.approx(3.0)
    assert comp1["forecast_error_average_mwh"] == pytest.approx(1.5)
    assert comp1["plan_error_total_mwh"] == pytest.approx(5.0)
    assert comp1["plan_error_average_mwh"] == pytest.approx(2.5)
    assert comp1["lower_error"] == "forecast"
    by_hour = {datetime.fromisoformat(h["start"]).astimezone(zone).hour: h for h in comp1["hours"]}
    assert by_hour[12]["outage"] is True
    assert by_hour[12]["scored"] is False
    assert by_hour[13]["actual_energy_mwh"] is None
    assert by_hour[13]["scored"] is False

    # Day -3: 3-hour precision day (actual 10.000, fc 10.004 -> exact total 0.012, shown 0.01)
    day2 = local_day(-3)
    start2, _ = local_day_bounds(day2, read.system.region.timezone)
    read.meter(-3, 10.0)
    ProductionObservation.objects.filter(
        plant=read.plant, starts_at__gte=start2, starts_at__lt=start2 + 24 * HOUR
    ).exclude(starts_at__in=[start2 + 10 * HOUR, start2 + 11 * HOUR, start2 + 12 * HOUR]).delete()
    read.issue(
        -3,
        issued_at=datetime.combine(local_day(-4), time(9, 50), zone),
        power_mw=0.0,
        by_hour={10: 10.004, 11: 10.004, 12: 10.004},
    )
    official_day(
        read,
        mapping,
        -3,
        energy={10: Decimal("10"), 11: Decimal("10"), 12: Decimal("10")},
    )

    export = read.client.get(
        read.path("performance/export"),
        {"start_date": day2.isoformat(), "end_date": day1.isoformat()},
        headers={"Accept-Language": "en"},
    )
    assert export.status_code == 200
    wb = load_workbook(BytesIO(export.content))
    try:
        assert wb.sheetnames == ["Days", "Hours"]
        hours_sheet = wb["Hours"]
        headers = [str(cell.value or "") for cell in hours_sheet[1]]
        start_col = headers.index("Start")
        fc_diff_col = headers.index("Pyracast \u2212 actual (MWh)")
        day2_diffs = [
            abs(Decimal(str(row[fc_diff_col])))
            for row in hours_sheet.iter_rows(min_row=2, values_only=True)
            if isinstance(start_cell := row[start_col], datetime)
            and start_cell.date() == day2
            and row[fc_diff_col] is not None
        ]
        assert sum(day2_diffs, Decimal(0)) == Decimal("0.012")
        assert all(
            cell.comment is None
            for sheet in wb.worksheets
            for row in sheet.iter_rows()
            for cell in row
        )
    finally:
        wb.close()

    # Day -4: full-day plant_stopped outage -> reason == "full_outage"
    day3 = local_day(-4)
    start3, end3 = local_day_bounds(day3, read.system.region.timezone)
    read.meter(-4, 0.0)
    read.issue(-4, issued_at=datetime.combine(local_day(-5), time(9, 50), zone), power_mw=20.0)
    _save_stop(read, start3, end3, effect="plant_stopped")
    [comp3] = read.compare(-4, -4)
    assert comp3["reason"] == "full_outage"
    assert comp3["compared_intervals"] == 0
