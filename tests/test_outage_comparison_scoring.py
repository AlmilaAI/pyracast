from collections.abc import Callable
from datetime import datetime, time, timedelta
from decimal import Decimal
from io import BytesIO
from zoneinfo import ZoneInfo

import pytest
from django.conf import LazySettings
from django.db import connection
from django.test.utils import CaptureQueriesContext
from openpyxl import load_workbook

from pyracast.accounts.authorization import Member as WorkspaceMember
from pyracast.incidents.operations import save_incident
from pyracast.local_time import local_day_bounds
from pyracast.metering.models import OfficialScheduleHour
from pyracast.plants.issue_choice import chosen_days
from pyracast.plants.models import (
    MeasurementBasis,
    MethodIssueVersion,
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


def test_partly_stopped_hourly_day_scores_stopped_hours_and_keeps_daily_in_force_error(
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
        assert h["scored"] is True
        assert h["forecast_error_mwh"] == -20
    assert compared["compared_intervals"] == len(compared["hours"])
    assert compared["reason"] is None
    assert compared["forecast_error_total_mwh"] is not None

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
        fc_col = headers.index("KGÜP forecast (MWh)")
        diff_col = headers.index("KGÜP forecast \u2212 output (MWh)")
        status_col = headers.index("Status")
        outage_rows = [
            row
            for row in hourly_sheet.iter_rows(min_row=2, values_only=True)
            if row[status_col] == "Outage"
        ]
        assert len(outage_rows) == 2
        for row in outage_rows:
            assert row[fc_col] == 0
            assert row[diff_col] == -20
    finally:
        wb.close()


def test_unknown_effect_outage_day_scores_all_hours_and_marks_full_unknown_day(
    series_reads: SeriesReads,
) -> None:
    read = series_reads
    day = local_day(-1)
    start, _ = local_day_bounds(day, read.system.region.timezone)
    read.meter(-1, energy_mwh=20)
    read.issue(-1, issued_at=start - timedelta(hours=15), power_mw=40)
    _save_stop(read, start + 10 * HOUR, start + 12 * HOUR, effect="unknown")

    [compared] = read.compare(-1, -1)
    assert compared["reason"] is None
    assert compared["compared_intervals"] == len(compared["hours"])
    assert compared["forecast_error_total_mwh"] is not None
    affected = [h for h in compared["hours"] if h["outage"]]
    assert len(affected) == 2
    assert all(h["scored"] is True and h["forecast_error_mwh"] == 20 for h in affected)

    day_full = local_day(-2)
    start_full, end_full = local_day_bounds(day_full, read.system.region.timezone)
    read.meter(-2, energy_mwh=20)
    read.issue(-2, issued_at=start_full - timedelta(hours=15), power_mw=40)
    _save_stop(read, start_full, end_full, effect="unknown")

    [compared_full] = read.compare(-2, -2)
    assert compared_full["reason"] is None
    assert compared_full["compared_intervals"] == 11
    assert compared_full["forecast_error_total_mwh"] == 220


@pytest.mark.parametrize("whole_hour", [False, True])
def test_quarter_plant_scores_stopped_quarters_and_keeps_15m_mode(
    series_reads: SeriesReads,
    whole_hour: bool,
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

    # An hourly-only round made after the KGÜP was due never takes the quarters away.
    read.issue(-1, issued_at=start - timedelta(hours=8), power_mw=20)
    stop_start = start + 10 * HOUR if whole_hour else start + 10 * HOUR + quarter
    stop_end = stop_start + (HOUR if whole_hour else quarter)
    _save_stop(read, stop_start, stop_end, effect="plant_stopped")

    answer = read.read("performance", start_date=day.isoformat(), end_date=day.isoformat())
    assert answer["comparison_interval_minutes"] == 15
    [compared] = answer["days"]
    marked = [h for h in compared["hours"] if h["outage"]]
    assert len(marked) == (4 if whole_hour else 1)
    for index, item in enumerate(marked):
        assert datetime.fromisoformat(item["start"]) == stop_start + index * quarter
        assert item["outage"] is True
        assert item["forecast_energy_mwh"] == 0.0
        assert item["forecast_error_mwh"] == -5
    assert compared["compared_intervals"] == len(compared["hours"])


def test_comparison_replays_split_equipment_without_fetching_full_stages(
    series_reads: SeriesReads,
) -> None:
    from pyracast.plants.comparison_figure import comparison_figure
    from pyracast.plants.incident_forecasts import overlay_records
    from pyracast.plants.issued_forecasts import comparison_issues_by_id, issue_options

    read = series_reads
    day = local_day(-1)
    start, end = local_day_bounds(day, read.system.region.timezone)
    ten = start + 10 * HOUR
    middle = ten + HOUR / 2
    eleven = ten + HOUR

    def stages(first: int, second: int) -> dict[str, object]:
        pieces = [
            {"start": ten.isoformat(), "end": middle.isoformat(), "power_mw": first},
            {"start": middle.isoformat(), "end": eleven.isoformat(), "power_mw": second},
        ]
        return {"equipment_slices": {"10": {"60": pieces}}}

    issue = read.issue(-1, issued_at=start - 15 * HOUR, power_mw=40, stages=stages(20, 60))
    version = MethodIssueVersion.objects.create(
        issue=issue,
        plant=read.plant,
        capacity=issue.capacity,
        version_number=1,
        call_fingerprint="a" * 64,
        day_fingerprint="b" * 64,
        incident_revision_ids=[],
        reason="outage_record",
        calculated_at=start - 2 * HOUR,
        committed_at=start - HOUR,
        inputs=issue.inputs,
        diagnostics=issue.diagnostics,
        payloads=issue.payloads,
        steps=issue.steps,
        stages=stages(60, 20),
    )
    _save_stop(read, middle, eleven)
    overlays = overlay_records(read.plant.pk, start, end, NOW)
    issues = comparison_issues_by_id(read.plant.pk, [issue.pk], with_overlay_fields=True)
    original = issues[issue.pk]
    updated = issue_options(
        read.plant.pk, [day], known_by=NOW, today=local_day(0), whole_versions=True
    ).versions[version.pk]
    for source in (original, updated):
        assert "stages" in source.get_deferred_fields()
    with CaptureQueriesContext(connection) as queries:
        for revision, expected in ((None, 10), (updated, 30)):
            figure = comparison_figure(
                original,
                context="performance",
                plant=read.plant,
                version=revision,
                now=NOW,
                overlays=overlays,
            )
            assert figure.intervals[10]["energy_mwh"] == expected
    assert len(queries) == 0


def test_outage_day_candidate_and_version_scoring_stays_batched_as_days_grow(
    series_reads: SeriesReads,
) -> None:
    read = series_reads
    zone = read.system.region.timezone
    standing: dict[object, int] = {}
    for offset in range(-10, 0):
        day = local_day(offset)
        start, _ = local_day_bounds(day, zone)
        read.meter(offset, energy_mwh=20)
        closer = read.issue(offset, issued_at=start - timedelta(hours=16), power_mw=45)
        latest = read.issue(offset, issued_at=start - timedelta(hours=15), power_mw=50)
        standing[day] = latest.pk
        for idx, (issue, power) in enumerate(((closer, 21.0), (latest, 35.0))):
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
    # Keep the real dirty flag set by _save_stop and warm up the test client session so
    # chosen_q1/q10 and api_q1/q10 verify O(1) batching across the real dirty assessment path too.
    read.plant.refresh_from_db()
    assert read.plant.forecast_updates_dirty_since is not None
    assert read.plant.region is not None
    assert read.plant.current_configuration is not None

    with CaptureQueriesContext(connection) as chosen_q1:
        picked_1 = chosen_days(read.plant, local_day(-1), local_day(-1), now=NOW)
    with CaptureQueriesContext(connection) as chosen_q10:
        picked_10 = chosen_days(read.plant, local_day(-10), local_day(-1), now=NOW)

    assert len(picked_1) == 1
    for offset in range(-10, 0):
        day = local_day(offset)
        picked_issue = picked_10[day].issue
        assert picked_issue is not None
        assert picked_issue.pk == standing[day]
        assert picked_10[day].version is not None
    assert len(chosen_q10) == len(chosen_q1), (
        f"chosen_days queries grew from {len(chosen_q1)} (1 outage day) "
        f"to {len(chosen_q10)} (10 outage days)"
    )

    read.client.get("/api/session/")
    with CaptureQueriesContext(connection) as api_q1:
        compared_1 = read.compare(-1, -1)
    with CaptureQueriesContext(connection) as api_q10:
        compared_10 = read.compare(-10, -1)
    assert len(compared_1) == 1
    assert len(compared_10) == 10
    assert len(api_q10) == len(api_q1), (
        f"performance API queries grew from {len(api_q1)} (1 outage day) "
        f"to {len(api_q10)} (10 outage days)"
    )


def test_settled_outage_updates_stay_batched_as_days_grow(
    monkeypatch: pytest.MonkeyPatch,
    settings: LazySettings,
) -> None:
    from datetime import date

    from django.test import Client

    from pyracast.forecast_method.contract import Member
    from pyracast.method_forecasts.forecast_update_reconcile import reconcile_forecast_updates
    from pyracast.method_forecasts.forecast_update_runtime import deliver_forecast_update
    from pyracast.plants.models import ForecastUpdateState, MethodIssue
    from tests.support.forecast_replay import (
        FIRST,
        replay_plant,
        without_reconcile_time_budget,
    )
    from tests.support.method_issues import LIVE_SLOT

    with without_reconcile_time_budget():
        rp = replay_plant(monkeypatch, settings)
        rp.register()
        for day in (date(2026, 11, 25), date(2026, 11, 26), date(2026, 11, 27)):
            rp.meters(
                day,
                kind="realtime_generation",
                value="20",
                collected_at=LIVE_SLOT - timedelta(hours=1),
            )
        target_days = [FIRST + timedelta(days=offset) for offset in range(6)]
        for offset in range(7):
            day = FIRST + timedelta(days=offset)
            slot = LIVE_SLOT + timedelta(days=offset)
            rp.named_runs(day, (Member.ICON_GLOBAL, Member.GFS), slot - timedelta(hours=1))
            if offset < 6:
                rp.meters(
                    day,
                    kind="realtime_generation",
                    value="20",
                    collected_at=slot + timedelta(days=1),
                )
        for offset in range(6):
            rp.morning(LIVE_SLOT + timedelta(days=offset))
        settled_at = LIVE_SLOT + timedelta(days=9)
        rp.at(settled_at)
        for day in target_days:
            day_start, day_end = local_day_bounds(day, rp.system.region.timezone)
            rp.outage(
                day_start,
                day_end,
                recorded_at=settled_at,
                effect="reduced_capacity",
                panels_mw=60,
            )
        reconcile_forecast_updates(settled_at)
        pending_states = list(ForecastUpdateState.objects.filter(plant=rp.plant).order_by("pk"))
        assert pending_states
        for state in pending_states:
            deliver_forecast_update(state.pk, bypass_admission=True)
        rp.plant.refresh_from_db()
        assert rp.plant.forecast_updates_dirty_since is None
        assert rp.plant.region is not None
        assert rp.plant.current_configuration is not None
        assert MethodIssueVersion.objects.filter(
            plant=rp.plant, issue__target_date__in=target_days
        ).count() >= len(target_days)

        with CaptureQueriesContext(connection) as chosen_q2:
            picked_2 = chosen_days(rp.plant, target_days[-2], target_days[-1], now=settled_at)
        with CaptureQueriesContext(connection) as chosen_q6:
            picked_6 = chosen_days(rp.plant, target_days[0], target_days[-1], now=settled_at)
        assert len(picked_2) == 2
        assert all(
            picked_6[day].issue is not None and picked_6[day].version is not None
            for day in target_days
        )
        assert len(chosen_q6) == len(chosen_q2), (
            f"settled chosen_days queries grew from {len(chosen_q2)} (2 days) "
            f"to {len(chosen_q6)} (6 days)"
        )

        client = Client()
        client.force_login(rp.system.member)
        client.get("/api/session/")
        url = (
            f"/api/tenants/{rp.system.tenant.pk}/regions/{rp.system.region.pk}"
            f"/plants/{rp.plant.pk}/performance/"
        )
        with CaptureQueriesContext(connection) as api_q2:
            resp_2 = client.get(
                url,
                {
                    "start_date": target_days[-2].isoformat(),
                    "end_date": target_days[-1].isoformat(),
                },
            )
        with CaptureQueriesContext(connection) as api_q6:
            resp_6 = client.get(
                url,
                {
                    "start_date": target_days[0].isoformat(),
                    "end_date": target_days[-1].isoformat(),
                },
            )
        assert resp_2.status_code == 200
        assert resp_6.status_code == 200
        assert resp_2.json()["compared_days"] == 2
        assert resp_6.json()["compared_days"] == 6
        assert MethodIssue.objects.filter(plant=rp.plant, target_date__in=target_days).exists()
        assert len(api_q6) == len(api_q2), (
            f"settled performance API queries grew from {len(api_q2)} (2 days) "
            f"to {len(api_q6)} (6 days)"
        )


def test_a_partial_stop_changes_the_figure_and_never_which_forecast_stands(
    series_reads: SeriesReads,
) -> None:
    read = series_reads
    day = local_day(-1)
    start, _ = local_day_bounds(day, read.system.region.timezone)
    read.meter(-1, 0.0, by_hour={10: 5.0, 11: 10.0})
    # After a half-hour stop, 10 MW delivers the measured 5 MWh; the later round only half of it.
    read.issue(
        -1, issued_at=start - timedelta(hours=16), power_mw=0.0, by_hour={10: 10.0, 11: 10.0}
    )
    latest = read.issue(
        -1, issued_at=start - timedelta(hours=15), power_mw=0.0, by_hour={10: 5.0, 11: 10.0}
    )
    _save_stop(read, start + 10 * HOUR, start + 10.5 * HOUR, effect="plant_stopped")

    [compared] = read.compare(-1, -1)
    assert datetime.fromisoformat(compared["forecast_slot_at"]) == latest.slot_at
    assert compared["forecast_error_total_mwh"] == pytest.approx(2.5)
    assert chosen_days(read.plant, day, day, now=NOW)[day].issue == latest


def test_retrospective_outage_scoring_matches_across_solo_mixed_forecast_and_workbook(
    series_reads: SeriesReads,
) -> None:
    read = series_reads
    zone = ZoneInfo(read.system.region.timezone)
    retro_day = local_day(-2)
    retro_start, _ = local_day_bounds(retro_day, read.system.region.timezone)

    # Meter only 10:00 (0 MWh, stopped) and 11:00 (10 MWh, normal) on day -2.
    read.meter(-2, 0.0, by_hour={11: 10.0})
    ProductionObservation.objects.filter(
        plant=read.plant, starts_at__gte=retro_start, starts_at__lt=retro_start + 24 * HOUR
    ).exclude(starts_at__in=[retro_start + 10 * HOUR, retro_start + 11 * HOUR]).delete()

    def _set_hours(values: dict[int, float]) -> Callable[[dict[str, object]], None]:
        def _edit(result: dict[str, object]) -> None:
            intervals = result["intervals"]
            assert isinstance(intervals, list)
            for row in intervals:
                hour = datetime.fromisoformat(row["start"]).astimezone(zone).hour
                energy = values.get(hour, 0.0)
                row["energy_mwh"] = energy
                row["mean_power_mw"] = energy
            total = sum(values.values())
            result["energy_mwh"] = total
            daylight = result["daylight"]
            assert isinstance(daylight, dict)
            daylight["energy_mwh"] = total

        return _edit

    estimate = read.retrospective(
        -2, time(9, 50), power_mw=0.0, edit_hourly_result=_set_hours({10: 5.0, 11: 10.0})
    )
    _save_stop(read, retro_start + 10 * HOUR, retro_start + 11 * HOUR, effect="plant_stopped")

    [solo] = read.compare(-2, -2)
    assert datetime.fromisoformat(solo["forecast_slot_at"]) == estimate.slot_at
    assert solo["compared_intervals"] == 2
    assert solo["forecast_error_total_mwh"] == pytest.approx(0.0)
    solo_by_hour = {
        datetime.fromisoformat(h["start"]).astimezone(zone).hour: h for h in solo["hours"]
    }
    assert solo_by_hour[10]["outage"] is True
    assert solo_by_hour[10]["scored"] is True
    assert solo_by_hour[10]["forecast_energy_mwh"] == 0
    assert solo_by_hour[10]["forecast_error_mwh"] == 0
    assert solo_by_hour[11]["scored"] is True
    assert solo_by_hour[11]["forecast_error_mwh"] == pytest.approx(0.0)

    # The Forecast page shows the same estimate.
    online = read.forecast(-2)
    assert online["retrospective"] is not None
    assert online["retrospective"]["energy_mwh"] == pytest.approx(10.0)

    download = read.client.get(
        read.path("forecast/export"),
        {"date": retro_day.isoformat(), "expected_stamp": online["figure_stamp"]},
        headers={"Accept-Language": "en"},
    )
    assert download.status_code == 200
    book = load_workbook(BytesIO(download.content), data_only=True)
    try:
        hourly = [
            (start.hour, end.hour, energy)
            for start, end, energy, *_ in book["Forecast"].values
            if isinstance(start, (datetime, time)) and isinstance(end, (datetime, time))
        ]
        assert hourly == [(10, 11, 0), (11, 12, 10)]
    finally:
        book.close()

    solo_export = read.client.get(
        read.path("performance/export"),
        {"start_date": retro_day.isoformat(), "end_date": retro_day.isoformat()},
        headers={"Accept-Language": "en"},
    )
    assert solo_export.status_code == 200
    wb = load_workbook(BytesIO(solo_export.content))
    try:
        hours_sheet = wb["Hours"]
        headers = [str(cell.value or "") for cell in hours_sheet[1]]
        fc_col = headers.index("Model forecast (MWh)")
        diff_col = headers.index("Model forecast \u2212 output (MWh)")
        status_col = headers.index("Status")
        outage_rows = [
            row
            for row in hours_sheet.iter_rows(min_row=2, values_only=True)
            if row[status_col] == "Outage"
        ]
        assert len(outage_rows) == 1
        assert outage_rows[0][fc_col] == 0
        assert outage_rows[0][diff_col] == 0
    finally:
        wb.close()

    # Extending the range to include a live day (-1) produces identical scoring for day -2.
    read.meter(-1, 20.0)
    read.issue(-1, issued_at=datetime.combine(local_day(-2), time(9, 50), zone), power_mw=20.0)
    mixed_retro, _mixed_live = read.compare(-2, -1)
    assert mixed_retro == solo

    unk_day = local_day(-3)
    unk_start, _ = local_day_bounds(unk_day, read.system.region.timezone)
    read.meter(-3, 0.0, by_hour={11: 10.0})
    ProductionObservation.objects.filter(
        plant=read.plant, starts_at__gte=unk_start, starts_at__lt=unk_start + 24 * HOUR
    ).exclude(starts_at__in=[unk_start + 10 * HOUR, unk_start + 11 * HOUR]).delete()
    unk_estimate = read.retrospective(
        -3, time(9, 50), power_mw=0.0, edit_hourly_result=_set_hours({10: 5.0, 11: 10.0})
    )
    _save_stop(read, unk_start + 10 * HOUR, unk_start + 11 * HOUR, effect="unknown")
    [unk_solo] = read.compare(-3, -3)
    assert datetime.fromisoformat(unk_solo["forecast_slot_at"]) == unk_estimate.slot_at
    assert unk_solo["compared_intervals"] == 2
    assert unk_solo["forecast_error_total_mwh"] == pytest.approx(5.0)


def test_outage_hour_and_missing_value_day_agreement_and_full_outage_score(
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
    assert comp1["compared_intervals"] == 3
    assert comp1["forecast_error_total_mwh"] == pytest.approx(23.0)
    assert comp1["forecast_error_average_mwh"] == pytest.approx(7.67)
    assert comp1["plan_error_total_mwh"] == pytest.approx(5.0)
    assert comp1["plan_error_average_mwh"] == pytest.approx(1.67)
    assert comp1["lower_error"] == "plan"
    by_hour = {datetime.fromisoformat(h["start"]).astimezone(zone).hour: h for h in comp1["hours"]}
    assert by_hour[12]["outage"] is True
    assert by_hour[12]["scored"] is True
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
        assert wb.sheetnames == ["Days", "Hours", "About"]
        hours_sheet = wb["Hours"]
        headers = [str(cell.value or "") for cell in hours_sheet[1]]
        start_col = headers.index("Start")
        fc_diff_col = headers.index("KGÜP forecast \u2212 output (MWh)")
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

    day3 = local_day(-4)
    start3, end3 = local_day_bounds(day3, read.system.region.timezone)
    read.meter(-4, 0.0)
    read.issue(-4, issued_at=datetime.combine(local_day(-5), time(9, 50), zone), power_mw=20.0)
    _save_stop(read, start3, end3, effect="plant_stopped")
    [comp3] = read.compare(-4, -4)
    assert comp3["reason"] is None
    assert comp3["compared_intervals"] == 11
    assert comp3["forecast_error_total_mwh"] == 0


@pytest.mark.parametrize("surviving", [None, 0, 1])
def test_an_hour_awaiting_an_update_leaves_the_others_comparable(
    series_reads: SeriesReads,
    surviving: int | None,
) -> None:
    from pyracast.incidents.models import IncidentRevision
    from pyracast.incidents.operations import finish_incident
    from tests.support.invariants import stored_again

    read = series_reads
    start, _ = local_day_bounds(local_day(-1), read.system.region.timezone)
    read.meter(-1, energy_mwh=10)
    read.issue(-1, issued_at=start - 16 * HOUR, power_mw=10)
    standing = read.issue(-1, issued_at=start - 15 * HOUR, power_mw=15)
    scope = (
        WorkspaceMember(read.system.member),
        read.system.tenant.pk,
        read.system.region.pk,
        read.plant.pk,
    )
    losses = [
        save_incident(
            *scope,
            kind="maintenance",
            title="",
            notes="",
            starts_at=start + h * HOUR,
            ends_at=start + (h + 1) * HOUR,
            effect="grid_limit",
            grid_limit_mw=20,
            stations_out=[],
            available_dc_mw=None,
        )
        for h in (11, 15)
    ]
    ids = [IncidentRevision.objects.get(incident=loss).pk for loss in losses]
    stored_again(standing, inputs={**standing.inputs, "incident_revision_ids": ids})
    finish_incident(
        *scope, incident_id=losses[1].pk, expected_revision=losses[1].revision, cancel=True
    )
    # The forecast knew both losses; the later one was taken back, so its hour waits.
    waiting = start + 15 * HOUR
    if surviving is not None:
        mapping = official_mapping(read, MeasurementBasis.NET_EXPORT)
        official_day(read, mapping, -1)
        OfficialScheduleHour.objects.filter(snapshot__mapping=mapping).exclude(
            interval_start=waiting
        ).delete()
        ProductionObservation.objects.filter(plant=read.plant).exclude(
            starts_at__in=[waiting] + [start + 12 * HOUR] * surviving
        ).delete()
        [day] = read.compare(-1, -1)
        assert day["plan_state"] == "missing"
        assert day["compared_intervals"] == surviving
        assert day["forecast_error_share"] == (0.5 if surviving else None)
        assert day["plan_error_total_mwh"] is None
        return

    [day] = read.compare(-1, -1)
    assert datetime.fromisoformat(day["forecast_slot_at"]) == standing.slot_at
    assert day["compared_intervals"] == len(day["hours"]) - 1
    assert sum(h["forecast_energy_mwh"] is None for h in day["hours"]) == 1

    mapping = official_mapping(read, MeasurementBasis.NET_EXPORT)
    official_day(read, mapping, -1)
    OfficialScheduleHour.objects.filter(snapshot__mapping=mapping).exclude(
        interval_start=waiting
    ).delete()
    [disjoint] = read.compare(-1, -1)
    assert disjoint["plan_state"] == "missing"
    assert disjoint["forecast_error_share"] == 0.5
    assert disjoint["plan_error_share"] is None
    assert disjoint["compared_intervals"] == len(day["hours"]) - 1

    OfficialScheduleHour.objects.filter(snapshot__mapping=mapping).delete()
    stored_again(standing, inputs={**standing.inputs, "incident_revision_ids": ids[:1]})
    [complete] = read.compare(-1, -1)
    assert datetime.fromisoformat(complete["forecast_slot_at"]) == standing.slot_at
    assert complete["compared_intervals"] == len(complete["hours"])


def test_an_export_limit_still_marks_ac_generation_after_a_basis_change(
    series_reads: SeriesReads,
) -> None:
    from copy import copy

    from pyracast.plants.models import Plant

    read = series_reads
    start, _ = local_day_bounds(local_day(-1), read.system.region.timezone)
    save_incident(
        WorkspaceMember(read.system.member),
        read.system.tenant.pk,
        read.system.region.pk,
        read.plant.pk,
        kind="maintenance",
        title="",
        notes="",
        starts_at=start + 11 * HOUR,
        ends_at=start + 12 * HOUR,
        effect="grid_limit",
        grid_limit_mw=2,
        stations_out=[],
        available_dc_mw=None,
    )
    config = copy(read.plant.current_configuration)
    assert config is not None
    config.pk = None
    config.revision += 1
    config.measurement_basis = MeasurementBasis.AC_GENERATION
    config.save(force_insert=True)
    Plant.objects.filter(pk=read.plant.pk).update(current_configuration=config)
    read.plant.current_configuration = config
    read.meter(-1, energy_mwh=9)
    read.issue(-1, issued_at=start - 16 * HOUR, power_mw=10)
    [day] = read.compare(-1, -1)
    [marked] = [h for h in day["hours"] if h["outage"]]
    assert marked["forecast_energy_mwh"] == 10
    assert marked["scored"]
