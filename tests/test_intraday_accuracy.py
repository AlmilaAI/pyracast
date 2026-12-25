import json
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from io import StringIO
from zoneinfo import ZoneInfo

import pytest
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import Client
from django.utils import timezone

from pyracast.accounts.authorization import Member as WorkspaceMember
from pyracast.incidents.operations import save_incident
from pyracast.local_time import local_day_bounds
from pyracast.plants.models import (
    MeasurementBasis,
    MethodIssue,
    MethodIssueOrigin,
    MethodIssueStatus,
    ProductionObservation,
)
from pyracast.plants.operations import revise_plant
from pyracast.plants.parameters import PlantParameters
from pyracast.solar import daylight_window
from tests.support.domain import NOW, declared_start
from tests.support.meter_periods import meter_source
from tests.support.method_issues import capacity_of, enroll, neutral_plant
from tests.support.provisional_measurements import acquisition
from tests.support.series_reads import ROWS, SeriesReads

pytestmark = pytest.mark.django_db(transaction=True)

MARKET = ZoneInfo("Europe/Istanbul")
HOUR = timedelta(hours=1)
MINUTE = timedelta(minutes=1)
VARIANTS = (
    "settlement_all_hours",
    "settlement_without_outages",
    "provisional_all_hours",
    "provisional_without_outages",
)


def _make_read(monkeypatch: pytest.MonkeyPatch) -> SeriesReads:
    system, plant = neutral_plant(monkeypatch)
    facts = enroll(system, plant, monkeypatch, at=NOW - timedelta(days=10), rows=ROWS)
    client = Client()
    client.force_login(system.member)
    return SeriesReads(system, plant, facts, client)


def _create_pair_issue(
    read: SeriesReads,
    target_date: date,
    *,
    origin: MethodIssueOrigin,
    reference_at: datetime,
    slot_at: datetime,
    issued_at: datetime,
    by_hour: dict[int, float],
    meter_sha256: str = "same-meter-sha",
) -> MethodIssue:
    configuration = read.plant.current_configuration
    assert configuration is not None
    start, _ = local_day_bounds(target_date, configuration.timezone)
    payloads, scenarios, steps = read._payloads(
        target_date,
        slot_at=slot_at,
        issued_at=issued_at,
        damage=False,
        partial=False,
        frozen=False,
        power_mw=0.0,
        by_hour=by_hour,
    )
    return MethodIssue.objects.create(
        plant=read.plant,
        capacity=capacity_of(read.plant),
        facts=read.facts,
        configuration=configuration,
        version="open-blend-v4",
        target_date=target_date,
        slot_at=slot_at,
        reference_at=reference_at,
        issued_at=issued_at,
        cutoff_at=start + 6 * HOUR,
        mode="paid",
        origin=origin,
        status=MethodIssueStatus.ISSUED,
        payloads=payloads,
        outage_scenarios=scenarios,
        steps=steps,
        inputs={"meter_sha256": meter_sha256, "target_runs": {}},
        diagnostics={},
    )


def test_pure_intraday_scoring_matches_hand_computed_values_and_stratifies_common_pairs() -> None:
    from pyracast.method_forecasts.intraday_scores import ShadowPairEvidence, score_intraday_pairs

    target = date(2026, 12, 20)
    slot_at = datetime(2026, 12, 20, 10, 15, tzinfo=UTC)
    shadow_issued_at = datetime(2026, 12, 20, 11, 0, tzinfo=UTC)
    boundary_hour = datetime(2026, 12, 20, 12, 0, tzinfo=UTC)  # == shadow_issued_at + 60m
    scored_hour = datetime(2026, 12, 20, 13, 0, tzinfo=UTC)  # 16:00 Istanbul, lead 2h
    no_meter_hour = datetime(2026, 12, 20, 14, 0, tzinfo=UTC)
    missing_forecast_hour = datetime(2026, 12, 20, 15, 0, tzinfo=UTC)

    evidence = ShadowPairEvidence(
        target_date=target,
        slot_at=slot_at,
        reference_at=slot_at,
        shadow_issued_at=shadow_issued_at,
        morning_issue_id=10,
        shadow_issue_id=20,
        changed_meter_evidence=True,
        scored_hours=(boundary_hour, scored_hour, no_meter_hour, missing_forecast_hour),
        outage_hours={
            "settlement": frozenset({scored_hour}),
            "provisional": frozenset({scored_hour}),
        },
        morning_forecast={
            boundary_hour: 9.0,
            scored_hour: 8.0,
            no_meter_hour: 7.0,
        },
        shadow_forecast={
            boundary_hour: 5.0,
            scored_hour: 4.0,
            no_meter_hour: 6.0,
            missing_forecast_hour: 3.0,
        },
        provisional={
            boundary_hour: 5.0,
            scored_hour: 5.0,
            missing_forecast_hour: 5.0,
        },
        settlement={
            boundary_hour: 5.0,
            scored_hour: 5.0,
            missing_forecast_hour: 5.0,
        },
    )

    raw = score_intraday_pairs(
        plant_id=1,
        first_day=target,
        last_day=target,
        measurement_basis=MeasurementBasis.NET_EXPORT.value,
        read_at=datetime(2026, 12, 22, 9, 0, tzinfo=UTC),
        evidence=(evidence,),
        lead_minutes=60,
        tolerance_percent=None,
        shadow_issues_in_span=1,
        excluded_without_morning_baseline=0,
    )
    assert raw.tolerance_percent is None
    assert raw.pairs_with_changed_meter_evidence == 1
    assert set(raw.variants) == set(VARIANTS)

    all_hours = raw.variants["settlement_all_hours"]
    assert all_hours.pairs == 1
    assert all_hours.hours_before_lead_cutoff == 1
    assert all_hours.hours_without_meter == 1
    assert all_hours.hours_with_missing_forecast == 1
    (bucket,) = all_hours.by_lead_hour
    assert (
        bucket.month,
        bucket.update_time_utc,
        bucket.horizon,
        bucket.lead_hours,
        bucket.target_hour,
    ) == ("2026-12", "10:15", "today", 2, 16)
    assert bucket.pairs == 1
    assert bucket.morning_mae_mw == 3.0
    assert bucket.shadow_mae_mw == 1.0
    assert bucket.delta_mae_mw == -2.0
    assert bucket.morning_bias_mw == 3.0
    assert bucket.shadow_bias_mw == -1.0
    assert bucket.morning_excess_mwh is None
    assert bucket.shadow_excess_mwh is None
    assert bucket.delta_excess_mwh is None
    assert len(all_hours.by_horizon) == 1
    assert len(all_hours.by_month_update) == 1
    assert raw.variants["settlement_without_outages"].pairs == 0

    with_tol = score_intraday_pairs(
        plant_id=1,
        first_day=target,
        last_day=target,
        measurement_basis=MeasurementBasis.NET_EXPORT.value,
        read_at=datetime(2026, 12, 22, 9, 0, tzinfo=UTC),
        evidence=(evidence,),
        lead_minutes=60,
        tolerance_percent=Decimal("10"),
        shadow_issues_in_span=1,
        excluded_without_morning_baseline=0,
    )
    assert with_tol.tolerance_percent == 10.0
    (tol_bucket,) = with_tol.variants["settlement_all_hours"].by_lead_hour
    assert tol_bucket.morning_excess_mwh == 2.2
    assert tol_bucket.shadow_excess_mwh == 0.6
    assert tol_bucket.delta_excess_mwh == -1.6


def test_intraday_accuracy_command_hand_case_tolerance_exclusions_and_meter_cohorts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    read = _make_read(monkeypatch)
    day1 = date(2026, 12, 20)
    day2 = date(2026, 12, 21)
    now = datetime(2026, 12, 23, 9, 0, tzinfo=UTC)
    monkeypatch.setattr(timezone, "now", lambda: now)

    configuration = read.plant.current_configuration
    assert configuration is not None
    connection = meter_source(read.plant, read.system.member)
    # Seed EPİAŞ meters for day1 (5.0 MWh every hour) and entered-only for day2 (not pooled).
    acquisition((configuration, connection), day=day1, values=["5"] * 24)
    acquisition((configuration, connection), "settlement_injection", day=day1, values=["5"] * 24)
    start_day2, _ = local_day_bounds(day2, MARKET.key)
    ProductionObservation.objects.bulk_create(
        ProductionObservation(
            plant=read.plant,
            configuration=configuration,
            measurement_basis=configuration.measurement_basis,
            code_run=configuration.code_run,
            starts_at=start_day2 + h * HOUR,
            ends_at=start_day2 + (h + 1) * HOUR,
            energy_mwh=5.0,
            recorded_by=read.system.member,
            source="entered",
        )
        for h in range(24)
    )

    windows = daylight_window(
        day1, MARKET.key, configuration.latitude, configuration.longitude
    ).windows
    start_day1, _ = local_day_bounds(day1, MARKET.key)
    daylight_local_hours = [
        h
        for h in range(24)
        if any(
            begin < start_day1 + (h + 1) * HOUR and end > start_day1 + h * HOUR
            for begin, end in windows
        )
    ]
    last_daylight_hour = daylight_local_hours[-1]
    prev_daylight_hour = daylight_local_hours[-2]
    # Exact boundary: prev_daylight_hour == shadow_issued_1 + 60m -> excluded;
    # last_daylight_hour > shadow_issued_1 + 60m -> the sole scored hour.
    morning_ref_1 = datetime(2026, 12, 20, 5, 40, tzinfo=UTC)
    shadow_slot_1 = datetime(2026, 12, 20, 10, 15, tzinfo=UTC)
    shadow_issued_1 = (start_day1 + prev_daylight_hour * HOUR).astimezone(UTC) - HOUR

    _create_pair_issue(
        read,
        day1,
        origin=MethodIssueOrigin.LIVE,
        reference_at=morning_ref_1,
        slot_at=morning_ref_1,
        issued_at=morning_ref_1 + 30 * MINUTE,  # after winter sunrise -> no sunrise cutoff on today
        by_hour=dict.fromkeys(range(24), 8.0),
        meter_sha256="morning-sha",
    )
    _create_pair_issue(
        read,
        day1,
        origin=MethodIssueOrigin.SHADOW,
        reference_at=shadow_slot_1,
        slot_at=shadow_slot_1,
        issued_at=shadow_issued_1,
        by_hour=dict.fromkeys(range(24), 4.0),
        meter_sha256="shadow-sha",
    )

    # Day 2: previous-day morning LIVE (Dec 20 05:40 for Dec 21) + Dec 21 10:15 SHADOW with NO
    # Dec 21 05:40 LIVE baseline -> must not substitute previous day's morning.
    _create_pair_issue(
        read,
        day2,
        origin=MethodIssueOrigin.LIVE,
        reference_at=morning_ref_1,
        slot_at=morning_ref_1,
        issued_at=morning_ref_1 + 5 * MINUTE,
        by_hour=dict.fromkeys(range(24), 9.0),
    )
    shadow_slot_2 = datetime(2026, 12, 21, 10, 15, tzinfo=UTC)
    _create_pair_issue(
        read,
        day2,
        origin=MethodIssueOrigin.SHADOW,
        reference_at=shadow_slot_2,
        slot_at=shadow_slot_2,
        issued_at=shadow_slot_2 + MINUTE,
        by_hour=dict.fromkeys(range(24), 6.0),
    )

    # Paired day2 tomorrow-horizon shadow (Dec 20 10:15 for Dec 21): day2 has entered-only meter
    # proving entered readings are never pooled into EPİAŞ cohorts.
    _create_pair_issue(
        read,
        day2,
        origin=MethodIssueOrigin.SHADOW,
        reference_at=shadow_slot_1,
        slot_at=shadow_slot_1,
        issued_at=shadow_slot_1 + MINUTE,
        by_hour=dict.fromkeys(range(24), 6.0),
    )

    save_incident(
        WorkspaceMember(read.system.member),
        read.system.tenant.pk,
        read.system.region.pk,
        read.plant.pk,
        kind="grid",
        title="Afternoon curtailment",
        notes="",
        starts_at=start_day1 + last_daylight_hour * HOUR,
        ends_at=start_day1 + (last_daylight_hour + 1) * HOUR,
        effect="plant_stopped",
        stations_out=[],
        available_dc_mw=None,
    )

    base_args = (
        "--username",
        read.system.admin.username,
        "--plant-id",
        str(read.plant.pk),
        "--from",
        day1.isoformat(),
        "--to",
        day2.isoformat(),
    )

    raw_out = StringIO()
    call_command("intraday_accuracy", *base_args, "--json", stdout=raw_out)
    raw = json.loads(raw_out.getvalue())
    assert raw["measurement_basis"] == MeasurementBasis.NET_EXPORT.value
    assert raw["tolerance_percent"] is None
    assert raw["excluded_without_morning_baseline"] == 1
    assert raw["excluded_other_basis"] == 0
    assert raw["pairs_with_changed_meter_evidence"] == 1
    for key in ("settlement_all_hours", "provisional_all_hours"):
        variant = raw["variants"][key]
        assert variant["pairs"] == 1
        assert variant["hours_before_lead_cutoff"] >= 1
        assert variant["hours_without_meter"] > 0
        (row,) = variant["by_lead_hour"]
        assert row["pairs"] == 1
        assert row["morning_mae_mw"] == 3.0
        assert row["shadow_mae_mw"] == 1.0
        assert row["delta_mae_mw"] == -2.0
        assert row["morning_bias_mw"] == 3.0
        assert row["shadow_bias_mw"] == -1.0
        assert row["morning_excess_mwh"] is None
        assert row["shadow_excess_mwh"] is None
        assert row["delta_excess_mwh"] is None
    assert raw["variants"]["settlement_without_outages"]["pairs"] == 0

    tol_out = StringIO()
    call_command(
        "intraday_accuracy", *base_args, "--tolerance-percent", "10", "--json", stdout=tol_out
    )
    tol = json.loads(tol_out.getvalue())
    assert tol["tolerance_percent"] == 10.0
    (tol_row,) = tol["variants"]["settlement_all_hours"]["by_lead_hour"]
    assert tol_row["morning_excess_mwh"] == 2.2
    assert tol_row["shadow_excess_mwh"] == 0.6
    assert tol_row["delta_excess_mwh"] == -1.6

    text_raw = StringIO()
    call_command("intraday_accuracy", *base_args, stdout=text_raw)
    assert "Intraday shadow accuracy" in text_raw.getvalue()
    assert "excess" not in text_raw.getvalue().lower()
    text_tol = StringIO()
    call_command("intraday_accuracy", *base_args, "--tolerance-percent", "10", stdout=text_tol)
    assert "excess" in text_tol.getvalue().lower()

    for bad_tolerance in ("-1", "101", "nan", "inf", "-inf", "abc"):
        with pytest.raises(CommandError) as err:
            call_command(
                "intraday_accuracy",
                *base_args,
                f"--tolerance-percent={bad_tolerance}",
                stdout=StringIO(),
            )
        assert err.value.returncode == 2, bad_tolerance
        assert str(err.value) == "--tolerance-percent must be a finite number between 0 and 100.", (
            bad_tolerance
        )

    with pytest.raises(CommandError) as bad_lead:
        call_command("intraday_accuracy", *base_args, "--lead-minutes", "59", stdout=StringIO())
    assert bad_lead.value.returncode == 2


def test_intraday_accuracy_scores_only_pairs_at_current_measurement_basis(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    read = _make_read(monkeypatch)
    day1 = date(2026, 12, 20)
    day2 = date(2026, 12, 21)
    now = datetime(2026, 12, 23, 9, 0, tzinfo=UTC)
    monkeypatch.setattr(timezone, "now", lambda: now)

    # Start on AC_GENERATION and record a paired morning + shadow issue on day1.
    revise_plant(
        WorkspaceMember(read.system.member),
        read.system.tenant.pk,
        read.system.region.pk,
        read.plant.pk,
        PlantParameters(
            name=read.plant.name,
            production_start=declared_start(read.plant),
            measurement_basis=MeasurementBasis.AC_GENERATION,
        ),
    )
    read.plant.refresh_from_db()
    assert read.plant.current_configuration is not None
    assert read.plant.current_configuration.measurement_basis == MeasurementBasis.AC_GENERATION

    def post_lead_issued_at(day: date) -> datetime:
        cfg = read.plant.current_configuration
        assert cfg is not None
        start, _ = local_day_bounds(day, MARKET.key)
        windows = daylight_window(day, MARKET.key, cfg.latitude, cfg.longitude).windows
        daylight = [
            h
            for h in range(24)
            if any(
                begin < start + (h + 1) * HOUR and end > start + h * HOUR for begin, end in windows
            )
        ]
        return (start + daylight[-2] * HOUR).astimezone(UTC) - HOUR

    morning_1 = datetime(2026, 12, 20, 5, 40, tzinfo=UTC)
    shadow_1 = datetime(2026, 12, 20, 10, 15, tzinfo=UTC)
    _create_pair_issue(
        read,
        day1,
        origin=MethodIssueOrigin.LIVE,
        reference_at=morning_1,
        slot_at=morning_1,
        issued_at=morning_1 + 30 * MINUTE,
        by_hour=dict.fromkeys(range(24), 50.0),
    )
    _create_pair_issue(
        read,
        day1,
        origin=MethodIssueOrigin.SHADOW,
        reference_at=shadow_1,
        slot_at=shadow_1,
        issued_at=post_lead_issued_at(day1),
        by_hour=dict.fromkeys(range(24), 1.0),
    )

    # Switch to NET_EXPORT (the plant's current basis) and record a day2 pair + EPİAŞ meters.
    revise_plant(
        WorkspaceMember(read.system.member),
        read.system.tenant.pk,
        read.system.region.pk,
        read.plant.pk,
        PlantParameters(
            name=read.plant.name,
            production_start=declared_start(read.plant),
            measurement_basis=MeasurementBasis.NET_EXPORT,
        ),
    )
    read.plant.refresh_from_db()
    current_cfg = read.plant.current_configuration
    assert current_cfg is not None
    assert current_cfg.measurement_basis == MeasurementBasis.NET_EXPORT

    connection = meter_source(read.plant, read.system.member)
    for day in (day1, day2):
        acquisition((current_cfg, connection), day=day, values=["5"] * 24)
        acquisition((current_cfg, connection), "settlement_injection", day=day, values=["5"] * 24)

    morning_2 = datetime(2026, 12, 21, 5, 40, tzinfo=UTC)
    shadow_2 = datetime(2026, 12, 21, 10, 15, tzinfo=UTC)
    _create_pair_issue(
        read,
        day2,
        origin=MethodIssueOrigin.LIVE,
        reference_at=morning_2,
        slot_at=morning_2,
        issued_at=morning_2 + 30 * MINUTE,
        by_hour=dict.fromkeys(range(24), 8.0),
    )
    _create_pair_issue(
        read,
        day2,
        origin=MethodIssueOrigin.SHADOW,
        reference_at=shadow_2,
        slot_at=shadow_2,
        issued_at=post_lead_issued_at(day2),
        by_hour=dict.fromkeys(range(24), 4.0),
    )

    span_out = StringIO()
    call_command(
        "intraday_accuracy",
        "--username",
        read.system.admin.username,
        "--plant-id",
        str(read.plant.pk),
        "--from",
        day1.isoformat(),
        "--to",
        day2.isoformat(),
        "--json",
        stdout=span_out,
    )
    full = json.loads(span_out.getvalue())

    current_only_out = StringIO()
    call_command(
        "intraday_accuracy",
        "--username",
        read.system.admin.username,
        "--plant-id",
        str(read.plant.pk),
        "--from",
        day2.isoformat(),
        "--to",
        day2.isoformat(),
        "--json",
        stdout=current_only_out,
    )
    current_only = json.loads(current_only_out.getvalue())

    assert full["measurement_basis"] == MeasurementBasis.NET_EXPORT.value
    assert full["shadow_issues_in_span"] == 2
    assert full["paired_issues"] == 1
    assert full["excluded_without_morning_baseline"] == 0
    assert full["excluded_other_basis"] == 1
    assert full["variants"] == current_only["variants"]
    for key in VARIANTS:
        variant = full["variants"][key]
        assert variant["pairs"] == 1
        (row,) = variant["by_lead_hour"]
        assert row["morning_mae_mw"] == 3.0
        assert row["shadow_mae_mw"] == 1.0
        assert row["delta_mae_mw"] == -2.0
        assert row["morning_bias_mw"] == 3.0
        assert row["shadow_bias_mw"] == -1.0

    text_out = StringIO()
    call_command(
        "intraday_accuracy",
        "--username",
        read.system.admin.username,
        "--plant-id",
        str(read.plant.pk),
        "--from",
        day1.isoformat(),
        "--to",
        day2.isoformat(),
        stdout=text_out,
    )
    assert "other basis: 1" in text_out.getvalue()
# Run once beside this change.
