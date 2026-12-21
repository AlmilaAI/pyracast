from datetime import datetime, timedelta
from io import BytesIO

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from openpyxl import load_workbook

from pyracast.accounts.authorization import Member as WorkspaceMember
from pyracast.incidents.operations import save_incident
from pyracast.irradiance import local_day_bounds
from pyracast.plants.day_reason import DayReason
from pyracast.plants.issue_choice import chosen_days
from pyracast.plants.models import MethodIssueVersion, ProductionObservation
from tests.support.domain import NOW
from tests.support.series_reads import HOUR, SeriesReads, local_day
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
        assert h["predicted_energy_mwh"] == 0.0
        assert h["scored"] is False
        assert h["error_mwh"] is None
    assert compared["matched_intervals"] == len(compared["hours"]) - 2
    assert compared["status"] == "matched"
    assert compared["error_mwh"] is not None

    # Excel workbook leaves difference cells empty on stopped hours while showing 0 forecast.
    export = read.client.get(
        f"/api/tenants/{read.system.tenant.pk}/regions/{read.system.region.pk}"
        f"/plants/{read.plant.pk}/performance/export/",
        {"start_date": day.isoformat(), "end_date": day.isoformat()},
    )
    assert export.status_code == 200
    wb = load_workbook(BytesIO(export.content))
    hourly_sheet = wb["Hourly comparison"]
    zero_rows = [row for row in hourly_sheet.iter_rows(min_row=2, values_only=True) if row[3] == 0]
    assert len(zero_rows) >= 2
    for row in zero_rows:
        # Pyracast - actual column must be empty (None) for stopped hours.
        assert row[4] is None


def test_unknown_effect_outage_day_scores_unaffected_hours_with_unknown_reason_and_no_daily_total(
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
    assert compared["reason"] == "outage_impact_unknown"
    assert compared["predicted_energy_mwh"] is None
    assert compared["error_mwh"] is None
    assert compared["status"] == "missing"
    assert compared["matched_intervals"] == len(compared["hours"]) - 2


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
    unscored = [h for h in compared["hours"] if not h.get("scored", True)]
    assert len(unscored) == 1
    assert datetime.fromisoformat(unscored[0]["start"]) == stop_start
    assert unscored[0]["predicted_energy_mwh"] == 0.0
    assert unscored[0]["error_mwh"] is None
    assert compared["matched_intervals"] == len(compared["hours"]) - 1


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

    with CaptureQueriesContext(connection) as chosen_q2:
        picked_2 = chosen_days(
            read.plant, local_day(-2), local_day(-1), now=NOW, production=lambda _d: 200.0
        )
    with CaptureQueriesContext(connection) as chosen_q6:
        picked_6 = chosen_days(
            read.plant, local_day(-6), local_day(-1), now=NOW, production=lambda _d: 200.0
        )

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
