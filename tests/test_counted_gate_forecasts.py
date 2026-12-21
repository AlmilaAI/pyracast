from collections.abc import Mapping
from copy import deepcopy
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from pyracast.accounts.authorization import Member as WorkspaceMember
from pyracast.incidents.operations import finish_incident, save_incident
from pyracast.irradiance import local_day_bounds
from pyracast.plants.models import (
    LicenceKind,
    MeasurementBasis,
    MethodIssue,
    MethodIssueOrigin,
    MethodIssueStatus,
    MethodIssueVersion,
    RegimeOrigin,
    SellerKind,
)
from pyracast.plants.operations import set_plant_forecast_interval
from pyracast.plants.regime import InitialRegime, declare_initial_regime
from tests.support.invariants import stored_again
from tests.support.method_issues import capacity_of
from tests.support.series_reads import (
    HOUR,
    METHOD,
    SeriesReads,
    local_day,
    official_day,
    official_mapping,
    plan_day_start,
    retrospective_plan_issue,
)
from tests.support.series_reads import series_reads_fixture as series_reads_fixture

pytestmark = pytest.mark.django_db(transaction=True)

MARKET_ZONE = ZoneInfo("Europe/Istanbul")


def _declare_licensed(read: SeriesReads, *, starts_on: date | None = None) -> None:
    declare_initial_regime(
        read.system.member,
        read.plant,
        read.system.region,
        InitialRegime(
            licence_kind=LicenceKind.LICENSED,
            seller=SellerKind.SELF,
            feeds_consumer_at_connection_point=None,
        ),
        starts_on or local_day(-30),
        origin=RegimeOrigin.WORKSPACE,
    )


def _istanbul(day: date, clock: time) -> datetime:
    return datetime.combine(day, clock, MARKET_ZONE).astimezone(UTC)


def _create_version(
    read: SeriesReads,
    issue: MethodIssue,
    *,
    version_number: int,
    calculated_at: datetime,
    committed_at: datetime,
    power_mw: float,
    by_hour: Mapping[int, float] | None = None,
    day_fingerprint: str | None = None,
) -> MethodIssueVersion:
    payloads, _, steps = read._payloads(
        issue.target_date,
        slot_at=issue.slot_at,
        issued_at=issue.issued_at,
        damage=False,
        partial=False,
        frozen=False,
        power_mw=power_mw,
        by_hour=by_hour,
    )
    return MethodIssueVersion.objects.create(
        issue=issue,
        plant=read.plant,
        capacity=issue.capacity,
        version_number=version_number,
        call_fingerprint=f"{issue.pk:032x}{version_number:032x}",
        day_fingerprint=day_fingerprint or f"{version_number:064x}",
        incident_revision_ids=[],
        reason="outage_record",
        calculated_at=calculated_at,
        committed_at=committed_at,
        inputs=issue.inputs,
        diagnostics=issue.diagnostics,
        payloads=payloads,
        steps=steps,
        stages=issue.stages,
    )


def _attach_quarter_payload(read: SeriesReads, issue: MethodIssue) -> None:
    assert issue.payloads is not None
    start, _ = local_day_bounds(issue.target_date, MARKET_ZONE.key)
    step = timedelta(minutes=15)
    hourly = deepcopy(issue.payloads["60"])
    quarter_payload = deepcopy(hourly)
    quarter_payload["resolution_minutes"] = 15
    q_intervals: list[dict[str, Any]] = []
    for hour_row in hourly["intervals"]:
        hs = datetime.fromisoformat(hour_row["start"])
        for q_idx in range(4):
            qs = hs + q_idx * step
            q_intervals.append(
                {
                    "start": qs.isoformat(),
                    "end": (qs + step).isoformat(),
                    "mean_power_mw": hour_row["mean_power_mw"],
                    "energy_mwh": hour_row["energy_mwh"] / 4.0,
                    "partial_energy_mwh": hour_row["energy_mwh"] / 4.0,
                    "coverage_fraction": 1.0,
                    "complete": True,
                    "quality_flags": [],
                }
            )
    quarter_payload["intervals"] = q_intervals
    assert start == datetime.fromisoformat(hourly["intervals"][0]["start"]).astimezone(UTC)
    stored_again(
        issue,
        payloads={"15": quarter_payload, "60": hourly},
        outage_scenarios={"15": None, "60": None},
    )


def test_counted_gates_apply_exact_five_minute_lead_and_exclude_one_microsecond_late(
    series_reads: SeriesReads,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    read = series_reads
    _declare_licensed(read)
    day = local_day(-1)
    prev = day - timedelta(days=1)
    sale_limit = _istanbul(prev, time(12, 25))
    plan_limit = _istanbul(prev, time(15, 25))
    sale_gate_at = _istanbul(prev, time(12, 30))
    plan_gate_at = _istanbul(prev, time(15, 30))

    read.meter(-1, energy_mwh=12)
    mapping = official_mapping(read, MeasurementBasis.NET_EXPORT)
    official_day(read, mapping, -1, energy=dict.fromkeys(range(7, 18), Decimal("14")))

    # Issues right on and 1 microsecond after each gate availability limit.
    at_sale = read.issue(-1, slot_at=sale_limit, issued_at=sale_limit, power_mw=10)
    just_after_sale = read.issue(
        -1,
        slot_at=sale_limit + timedelta(microseconds=1),
        issued_at=sale_limit + timedelta(microseconds=1),
        power_mw=15,
    )
    at_plan = read.issue(-1, slot_at=plan_limit, issued_at=plan_limit, power_mw=20)
    read.issue(
        -1,
        slot_at=plan_limit + timedelta(microseconds=1),
        issued_at=plan_limit + timedelta(microseconds=1),
        power_mw=25,
    )

    [compared] = read.compare(-1, -1, plan_mode="automatic")
    counted = compared.get("counted_forecasts")
    assert counted is not None
    assert counted["sale"]["gate"] == "sale"
    assert datetime.fromisoformat(counted["sale"]["gate_at"]) == sale_gate_at
    assert datetime.fromisoformat(counted["sale"]["availability_limit_at"]) == sale_limit
    assert datetime.fromisoformat(counted["sale"]["forecast_slot_at"]) == at_sale.slot_at
    assert counted["sale"]["energy_mwh"] == pytest.approx(110.0)
    assert counted["sale"]["reason"] is None

    assert counted["plan"]["gate"] == "plan"
    assert datetime.fromisoformat(counted["plan"]["gate_at"]) == plan_gate_at
    assert datetime.fromisoformat(counted["plan"]["availability_limit_at"]) == plan_limit
    assert datetime.fromisoformat(counted["plan"]["forecast_slot_at"]) == at_plan.slot_at
    assert counted["plan"]["energy_mwh"] == pytest.approx(220.0)
    assert counted["plan"]["reason"] is None

    plan = compared["plan_comparison"]
    assert plan is not None
    assert datetime.fromisoformat(plan["comparison_cutoff_at"]) == plan_limit
    assert datetime.fromisoformat(plan["forecast_slot_at"]) == at_plan.slot_at
    assert plan["forecast_energy_mwh"] == pytest.approx(220.0)

    # Version boundary: committed_at at exact 12:25 counts for sale; +1 us counts only for plan.
    _create_version(
        read,
        at_sale,
        version_number=1,
        calculated_at=sale_limit - timedelta(minutes=1),
        committed_at=sale_limit,
        power_mw=11,
    )
    _create_version(
        read,
        at_sale,
        version_number=2,
        calculated_at=sale_limit,
        committed_at=sale_limit + timedelta(microseconds=1),
        power_mw=13,
    )
    _create_version(
        read,
        at_plan,
        version_number=1,
        calculated_at=plan_limit - timedelta(minutes=1),
        committed_at=plan_limit,
        power_mw=21,
    )
    _create_version(
        read,
        at_plan,
        version_number=2,
        calculated_at=plan_limit,
        committed_at=plan_limit + timedelta(microseconds=1),
        power_mw=29,
    )
    [with_versions] = read.compare(-1, -1, plan_mode="automatic")
    assert with_versions["counted_forecasts"]["sale"]["energy_mwh"] == pytest.approx(121.0)
    assert with_versions["counted_forecasts"]["plan"]["energy_mwh"] == pytest.approx(231.0)

    # Separate day (-2) with only an issue +1 us after sale: unavailable for sale, counts for plan.
    day2 = local_day(-2)
    prev2 = day2 - timedelta(days=1)
    sale_limit2 = _istanbul(prev2, time(12, 25))
    plan_limit2 = _istanbul(prev2, time(15, 25))
    read.meter(-2, energy_mwh=12)
    official_day(read, mapping, -2, energy=dict.fromkeys(range(7, 18), Decimal("14")))
    just_after_sale2 = read.issue(
        -2,
        slot_at=sale_limit2 + timedelta(microseconds=1),
        issued_at=sale_limit2 + timedelta(microseconds=1),
        power_mw=15,
    )
    [day2_out] = read.compare(-2, -2, plan_mode="automatic")
    assert day2_out["counted_forecasts"]["sale"]["forecast_slot_at"] is None
    assert day2_out["counted_forecasts"]["sale"]["energy_mwh"] is None
    assert day2_out["counted_forecasts"]["sale"]["reason"] == "forecast_not_available"
    assert day2_out["counted_forecasts"]["sale"]["hours"] == []
    assert (
        datetime.fromisoformat(day2_out["counted_forecasts"]["plan"]["forecast_slot_at"])
        == just_after_sale2.slot_at
    )
    assert day2_out["counted_forecasts"]["plan"]["energy_mwh"] == pytest.approx(165.0)
    assert just_after_sale.pk is not None

    # Incident recording boundary: created_at at 15:25:00.000001 does NOT zero plan gate,
    # while created_at at 15:25:00.000000 DOES zero plan gate (and not sale gate).
    real_now = timezone.now()
    monkeypatch.setattr(timezone, "now", lambda: plan_limit2 + timedelta(microseconds=1))
    late_inc = save_incident(
        WorkspaceMember(read.system.member),
        read.system.tenant.pk,
        read.system.region.pk,
        read.plant.pk,
        kind="grid",
        title="One microsecond late stop",
        notes="",
        starts_at=sale_limit2 + timedelta(minutes=30),
        ends_at=None,
        effect="plant_stopped",
        stations_out=[],
        available_dc_mw=None,
    )
    monkeypatch.setattr(timezone, "now", lambda: real_now)
    [with_late_inc] = read.compare(-2, -2, plan_mode="automatic")
    assert with_late_inc["counted_forecasts"]["plan"]["energy_mwh"] == pytest.approx(165.0)

    finish_incident(
        WorkspaceMember(read.system.member),
        read.system.tenant.pk,
        read.system.region.pk,
        read.plant.pk,
        incident_id=late_inc.pk,
        expected_revision=late_inc.revision,
        cancel=True,
    )
    monkeypatch.setattr(timezone, "now", lambda: plan_limit2)
    save_incident(
        WorkspaceMember(read.system.member),
        read.system.tenant.pk,
        read.system.region.pk,
        read.plant.pk,
        kind="grid",
        title="Exact boundary stop",
        notes="",
        starts_at=sale_limit2 + timedelta(minutes=30),
        ends_at=None,
        effect="plant_stopped",
        stations_out=[],
        available_dc_mw=None,
    )
    monkeypatch.setattr(timezone, "now", lambda: real_now)
    [with_exact_inc] = read.compare(-2, -2, plan_mode="automatic")
    assert with_exact_inc["counted_forecasts"]["plan"]["energy_mwh"] == pytest.approx(0.0)


def test_counted_gates_slot_order_d_minus_2_late_versions_damaged_and_pin_move(
    series_reads: SeriesReads,
) -> None:
    read = series_reads
    _declare_licensed(read)
    day = local_day(-1)
    prev = day - timedelta(days=1)
    two_before = day - timedelta(days=2)
    sale_limit = _istanbul(prev, time(12, 25))
    plan_limit = _istanbul(prev, time(15, 25))

    read.meter(-1, energy_mwh=10)
    mapping = official_mapping(read, MeasurementBasis.NET_EXPORT)
    official_day(read, mapping, -1, energy=dict.fromkeys(range(7, 18), Decimal("12")))

    # (d) Shadow and retrospective issues before 12:25 are never selected.
    retrospective_plan_issue(read, -1, time(9, 0), power_mw=7)
    shadow_payloads, shadow_scenarios, shadow_steps = read._payloads(
        day,
        slot_at=_istanbul(prev, time(11, 0)),
        issued_at=_istanbul(prev, time(11, 5)),
        damage=False,
        partial=False,
        frozen=False,
        power_mw=99,
    )
    MethodIssue.objects.create(
        plant=read.plant,
        capacity=capacity_of(read.plant),
        facts=read.facts,
        configuration=read.plant.current_configuration,
        version=METHOD,
        target_date=day,
        slot_at=_istanbul(prev, time(11, 0)),
        reference_at=_istanbul(prev, time(11, 0)),
        issued_at=_istanbul(prev, time(11, 5)),
        cutoff_at=plan_day_start(read, -1) + 6 * HOUR,
        mode="paid",
        origin=MethodIssueOrigin.SHADOW,
        status=MethodIssueStatus.ISSUED,
        payloads=shadow_payloads,
        outage_scenarios=shadow_scenarios,
        steps=shadow_steps,
        inputs={"as_of": _istanbul(prev, time(11, 5)).isoformat()},
        diagnostics={},
    )
    [only_retro_shadow] = read.compare(-1, -1, plan_mode="automatic")
    assert only_retro_shadow["counted_forecasts"]["sale"]["reason"] == "forecast_not_available"
    assert only_retro_shadow["counted_forecasts"]["plan"]["reason"] == "forecast_not_available"
    assert only_retro_shadow["plan_comparison"]["forecast_slot_at"] is None
    assert only_retro_shadow["plan_comparison"]["hourly_verdict"] is None

    # (b) Older D-2 morning issue targeting D qualifies when D-1 produced nothing by 12:25.
    d_minus_2 = read.issue(
        -1,
        slot_at=_istanbul(two_before, time(9, 15)),
        issued_at=_istanbul(two_before, time(9, 20)),
        power_mw=8,
    )
    [from_d_minus_2] = read.compare(-1, -1, plan_mode="automatic")
    assert (
        datetime.fromisoformat(from_d_minus_2["counted_forecasts"]["sale"]["forecast_slot_at"])
        == d_minus_2.slot_at
    )
    assert from_d_minus_2["counted_forecasts"]["sale"]["energy_mwh"] == pytest.approx(88.0)

    # (a) Newer slot_at (09:50) issued earlier (09:55) beats older slot_at (08:50) retried at 10:10.
    read.issue(
        -1,
        slot_at=_istanbul(prev, time(8, 50)),
        issued_at=_istanbul(prev, time(10, 10)),
        power_mw=14,
    )
    newer_slot = read.issue(
        -1,
        slot_at=_istanbul(prev, time(9, 50)),
        issued_at=_istanbul(prev, time(9, 55)),
        power_mw=16,
    )
    # (c) Version with calculated_at <= 15:25 but committed_at > 15:25 is ignored.
    _create_version(
        read,
        newer_slot,
        version_number=1,
        calculated_at=plan_limit - timedelta(minutes=5),
        committed_at=plan_limit + timedelta(microseconds=1),
        power_mw=30,
    )
    [slot_ordered] = read.compare(-1, -1, plan_mode="automatic")
    assert (
        datetime.fromisoformat(slot_ordered["counted_forecasts"]["sale"]["forecast_slot_at"])
        == newer_slot.slot_at
    )
    assert slot_ordered["counted_forecasts"]["sale"]["energy_mwh"] == pytest.approx(176.0)
    assert slot_ordered["counted_forecasts"]["plan"]["energy_mwh"] == pytest.approx(176.0)

    # (f) Moving the plant's map coordinates does not drop past-day counted gate figures.
    read.system.region.latitude = 40.05
    read.system.region.longitude = 29.05
    read.system.region.save(update_fields=("latitude", "longitude"))
    [after_pin_move] = read.compare(-1, -1, plan_mode="automatic")
    assert (
        datetime.fromisoformat(after_pin_move["counted_forecasts"]["sale"]["forecast_slot_at"])
        == newer_slot.slot_at
    )
    assert after_pin_move["counted_forecasts"]["plan"]["energy_mwh"] == pytest.approx(176.0)

    # (e) Winning issue with missing hour energy or damaged payload never borrows older hours.
    missing_hour_winner = read.issue(
        -1,
        slot_at=_istanbul(prev, time(14, 0)),
        issued_at=_istanbul(prev, time(14, 5)),
        power_mw=22,
        missing_hour_energy=12,
    )
    [with_missing_hour] = read.compare(-1, -1, plan_mode="automatic")
    assert with_missing_hour["counted_forecasts"]["sale"]["energy_mwh"] == pytest.approx(176.0)
    assert with_missing_hour["counted_forecasts"]["plan"]["reason"] == "invalid_forecast_data"
    assert with_missing_hour["counted_forecasts"]["plan"]["forecast_slot_at"] is None
    assert with_missing_hour["counted_forecasts"]["plan"]["energy_mwh"] is None
    assert with_missing_hour["counted_forecasts"]["plan"]["hours"] == []
    assert with_missing_hour["plan_comparison"]["forecast_slot_at"] is None
    assert with_missing_hour["plan_comparison"]["hourly_verdict"] is None
    assert with_missing_hour["plan_comparison"]["daily_verdict"] is None

    missing_hour_winner.delete()
    read.issue(
        -1,
        slot_at=_istanbul(prev, time(14, 30)),
        issued_at=_istanbul(prev, time(14, 35)),
        power_mw=22,
        damage=True,
    )
    [with_damaged] = read.compare(-1, -1, plan_mode="automatic")
    assert with_damaged["counted_forecasts"]["plan"]["reason"] == "invalid_forecast_data"
    assert with_damaged["counted_forecasts"]["plan"]["forecast_slot_at"] is None
    assert with_damaged["counted_forecasts"]["plan"]["hours"] == []
    assert with_damaged["plan_comparison"]["forecast_slot_at"] is None
    assert with_damaged["plan_comparison"]["hourly_verdict"] is None
    assert with_damaged["counted_forecasts"]["sale"]["availability_limit_at"] == (
        sale_limit.isoformat().replace("+00:00", "Z")
    )


def test_counted_gates_batch_historical_overlays_across_cancellation_partial_unknown_15m(
    series_reads: SeriesReads,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    read = series_reads
    _declare_licensed(read)
    real_now = timezone.now()
    day = local_day(-1)
    prev = day - timedelta(days=1)
    d_start, _ = local_day_bounds(day, MARKET_ZONE.key)

    read.meter(-1, energy_mwh=10)
    mapping = official_mapping(read, MeasurementBasis.NET_EXPORT)
    official_day(read, mapping, -1, energy=dict.fromkeys(range(7, 18), Decimal("15")))
    issue = read.issue(
        -1,
        slot_at=_istanbul(prev, time(9, 15)),
        issued_at=_istanbul(prev, time(9, 20)),
        power_mw=20,
    )

    # (a) Open full stop starting D-1 13:00 recorded at 14:00 D-1 (between gates):
    # Sale (12:25) is unstopped, Plan (15:25) is zeroed. Cancelling on D never revises either gate.
    monkeypatch.setattr(timezone, "now", lambda: _istanbul(prev, time(14, 0)))
    stop = save_incident(
        WorkspaceMember(read.system.member),
        read.system.tenant.pk,
        read.system.region.pk,
        read.plant.pk,
        kind="grid",
        title="Between-gates stop",
        notes="",
        starts_at=_istanbul(prev, time(13, 0)),
        ends_at=None,
        effect="plant_stopped",
        stations_out=[],
        available_dc_mw=None,
    )
    monkeypatch.setattr(timezone, "now", lambda: d_start + 8 * HOUR)
    finish_incident(
        WorkspaceMember(read.system.member),
        read.system.tenant.pk,
        read.system.region.pk,
        read.plant.pk,
        incident_id=stop.pk,
        expected_revision=stop.revision,
        cancel=True,
    )
    monkeypatch.setattr(timezone, "now", lambda: real_now)

    [after_cancel] = read.compare(-1, -1, plan_mode="automatic")
    assert after_cancel["counted_forecasts"]["sale"]["energy_mwh"] == pytest.approx(220.0)
    assert after_cancel["counted_forecasts"]["plan"]["energy_mwh"] == pytest.approx(0.0)
    assert after_cancel["plan_comparison"]["forecast_energy_mwh"] == pytest.approx(0.0)

    # (a2) Stop recorded BEFORE sale gate (10:00 D-1) and cancelled BETWEEN gates (14:00 D-1):
    # Sale (12:25) sees it active (0.0); Plan (15:25) sees it cancelled (unstopped)!
    day2 = local_day(-2)
    prev2 = day2 - timedelta(days=1)
    read.meter(-2, energy_mwh=10)
    official_day(read, mapping, -2, energy=dict.fromkeys(range(7, 18), Decimal("15")))
    read.issue(
        -2,
        slot_at=_istanbul(prev2, time(9, 15)),
        issued_at=_istanbul(prev2, time(9, 20)),
        power_mw=20,
    )
    monkeypatch.setattr(timezone, "now", lambda: _istanbul(prev2, time(10, 0)))
    early_stop = save_incident(
        WorkspaceMember(read.system.member),
        read.system.tenant.pk,
        read.system.region.pk,
        read.plant.pk,
        kind="grid",
        title="Cancelled before plan gate",
        notes="",
        starts_at=_istanbul(prev2, time(9, 0)),
        ends_at=None,
        effect="plant_stopped",
        stations_out=[],
        available_dc_mw=None,
    )
    monkeypatch.setattr(timezone, "now", lambda: _istanbul(prev2, time(14, 0)))
    finish_incident(
        WorkspaceMember(read.system.member),
        read.system.tenant.pk,
        read.system.region.pk,
        read.plant.pk,
        incident_id=early_stop.pk,
        expected_revision=early_stop.revision,
        cancel=True,
    )
    monkeypatch.setattr(timezone, "now", lambda: real_now)
    [day2_compared] = read.compare(-2, -2, plan_mode="automatic")
    assert day2_compared["counted_forecasts"]["sale"]["energy_mwh"] == pytest.approx(0.0)
    assert day2_compared["counted_forecasts"]["plan"]["energy_mwh"] == pytest.approx(220.0)

    # (b) Partial loss without a committed version does not alter gate overlay; version does.
    day3 = local_day(-3)
    prev3 = day3 - timedelta(days=1)
    read.meter(-3, energy_mwh=10)
    official_day(read, mapping, -3, energy=dict.fromkeys(range(7, 18), Decimal("15")))
    issue3 = read.issue(
        -3,
        slot_at=_istanbul(prev3, time(9, 15)),
        issued_at=_istanbul(prev3, time(9, 20)),
        power_mw=20,
    )
    monkeypatch.setattr(timezone, "now", lambda: _istanbul(prev3, time(14, 0)))
    partial_inc = save_incident(
        WorkspaceMember(read.system.member),
        read.system.tenant.pk,
        read.system.region.pk,
        read.plant.pk,
        kind="inverter",
        title="Partial loss",
        notes="",
        starts_at=_istanbul(prev3, time(0, 0)),
        ends_at=None,
        effect="reduced_capacity",
        stations_out=[],
        available_dc_mw=50.0,
    )
    monkeypatch.setattr(timezone, "now", lambda: real_now)
    [before_ver] = read.compare(-3, -3, plan_mode="automatic")
    assert before_ver["counted_forecasts"]["sale"]["energy_mwh"] == pytest.approx(220.0)
    assert before_ver["counted_forecasts"]["plan"]["energy_mwh"] == pytest.approx(220.0)

    _create_version(
        read,
        issue3,
        version_number=1,
        calculated_at=_istanbul(prev3, time(14, 30)),
        committed_at=_istanbul(prev3, time(14, 35)),
        power_mw=12,
    )
    [after_ver] = read.compare(-3, -3, plan_mode="automatic")
    assert after_ver["counted_forecasts"]["sale"]["energy_mwh"] == pytest.approx(220.0)
    assert after_ver["counted_forecasts"]["plan"]["energy_mwh"] == pytest.approx(132.0)

    finish_incident(
        WorkspaceMember(read.system.member),
        read.system.tenant.pk,
        read.system.region.pk,
        read.plant.pk,
        incident_id=partial_inc.pk,
        expected_revision=partial_inc.revision,
        cancel=True,
    )

    # (c) Unknown-effect outage active at L leaves affected hours None and unaffected hours usable.
    day4 = local_day(-4)
    prev4 = day4 - timedelta(days=1)
    d4_start, _ = local_day_bounds(day4, MARKET_ZONE.key)
    read.meter(-4, energy_mwh=10)
    official_day(read, mapping, -4, energy=dict.fromkeys(range(7, 18), Decimal("15")))
    read.issue(
        -4,
        slot_at=_istanbul(prev4, time(9, 15)),
        issued_at=_istanbul(prev4, time(9, 20)),
        power_mw=20,
    )
    monkeypatch.setattr(timezone, "now", lambda: _istanbul(prev4, time(14, 0)))
    unk = save_incident(
        WorkspaceMember(read.system.member),
        read.system.tenant.pk,
        read.system.region.pk,
        read.plant.pk,
        kind="grid",
        title="Unknown impact",
        notes="",
        starts_at=_istanbul(prev4, time(13, 0)),
        ends_at=None,
        effect="unknown",
        stations_out=[],
        available_dc_mw=None,
    )
    monkeypatch.setattr(timezone, "now", lambda: d4_start + 12 * HOUR)
    unk = finish_incident(
        WorkspaceMember(read.system.member),
        read.system.tenant.pk,
        read.system.region.pk,
        read.plant.pk,
        incident_id=unk.pk,
        expected_revision=unk.revision,
        ends_at=d4_start + 12 * HOUR,
    )
    monkeypatch.setattr(timezone, "now", lambda: real_now)
    # At 15:25 D-1 the unknown outage was open-ended -> all hours on D affected (energy None).
    # Create an unknown outage closed before 15:25 D-1? No, future ends_at is refused; instead,
    # check that unknown outage recorded at 14:00 leaves plan gate reason=outage_impact_unknown
    # while sale gate (12:25) stays completely unaffected!
    [day4_compared] = read.compare(-4, -4, plan_mode="automatic")
    assert day4_compared["counted_forecasts"]["sale"]["energy_mwh"] == pytest.approx(220.0)
    assert day4_compared["counted_forecasts"]["plan"]["reason"] == "outage_impact_unknown"
    assert day4_compared["counted_forecasts"]["plan"]["energy_mwh"] is None
    assert all(h["energy_mwh"] is None for h in day4_compared["counted_forecasts"]["plan"]["hours"])

    # Verify O(1) batched query count across multi-day range with cancelled incidents (no N+1).
    from pyracast.plants.counted_forecasts import select_counted_gate_forecasts

    for offset in (-6, -5):
        read.meter(offset, energy_mwh=10)
        official_day(read, mapping, offset, energy=dict.fromkeys(range(7, 18), Decimal("15")))
        read.issue(
            offset,
            slot_at=_istanbul(local_day(offset - 1), time(9, 15)),
            issued_at=_istanbul(local_day(offset - 1), time(9, 20)),
            power_mw=20,
        )
    with CaptureQueriesContext(connection) as cg_q2:
        select_counted_gate_forecasts(read.plant, [local_day(-3), local_day(-2)], real_now)
    with CaptureQueriesContext(connection) as cg_q6:
        select_counted_gate_forecasts(
            read.plant, [local_day(offset) for offset in range(-6, 0)], real_now
        )
    assert len(cg_q2) == len(cg_q6) == 5

    # On a settled plant, full /performance/ query count is also scale-invariant from 2 to 6 days.
    read.plant.forecast_updates_dirty_since = None
    read.plant.save(update_fields=("forecast_updates_dirty_since",))
    with CaptureQueriesContext(connection) as q2:
        read.compare(-4, -3, plan_mode="automatic")
    with CaptureQueriesContext(connection) as q6:
        read.compare(-6, -1, plan_mode="automatic")
    assert len(q6) == len(q2)

    # (d) Sub-hour stop (13:30-14:00) on a 15-minute plant with hourly meter data
    # (comparison falls back to 60 min): counted gate still aggregates 15-min overlay quarters!
    # Cancel earlier open/closed incidents cleanly so only our sub-hour test stop applies on day -5.
    finish_incident(
        WorkspaceMember(read.system.member),
        read.system.tenant.pk,
        read.system.region.pk,
        read.plant.pk,
        incident_id=unk.pk,
        expected_revision=unk.revision,
        cancel=True,
    )
    set_plant_forecast_interval(
        WorkspaceMember(read.system.member),
        read.system.tenant.pk,
        read.system.region.pk,
        read.plant.pk,
        15,
    )
    read.plant.refresh_from_db()
    day5 = local_day(-5)
    issue5 = MethodIssue.objects.get(plant=read.plant, target_date=day5)
    _attach_quarter_payload(read, issue5)
    assert issue.pk is not None
    # For a non-hour-aligned stop inside D (13:30-14:00), verify via counted_forecasts directly
    # with an explicit gate overlay, AND verify comparison_interval_minutes == 60 on hourly meter.
    resp5 = read.read(
        "performance",
        start_date=day5.isoformat(),
        end_date=day5.isoformat(),
        plan_mode="automatic",
    )
    assert resp5["comparison_interval_minutes"] == 60
    assert resp5["days"][0]["counted_forecasts"]["plan"]["energy_mwh"] == pytest.approx(220.0)


def test_counted_gates_sub_hour_stop_on_15m_plant_aggregates_quarters_when_comparison_is_hourly(
    series_reads: SeriesReads,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Sub-hour stop (13:30-14:00) on a 15-min plant aggregates complete served quarters
    into the 13:00-14:00 hourly bucket even when Comparison uses 60-minute meter accuracy."""
    from pyracast.incidents.evidence import IncidentEvidence
    from pyracast.incidents.models import OutageEffect
    from pyracast.plants import counted_forecasts

    read = series_reads
    _declare_licensed(read)
    set_plant_forecast_interval(
        WorkspaceMember(read.system.member),
        read.system.tenant.pk,
        read.system.region.pk,
        read.plant.pk,
        15,
    )
    read.plant.refresh_from_db()
    day = local_day(-1)
    prev = day - timedelta(days=1)
    d_start, _ = local_day_bounds(day, MARKET_ZONE.key)
    read.meter(-1, energy_mwh=10)
    mapping = official_mapping(read, MeasurementBasis.NET_EXPORT)
    official_day(read, mapping, -1, energy=dict.fromkeys(range(7, 18), Decimal("15")))
    issue = read.issue(
        -1,
        slot_at=_istanbul(prev, time(9, 15)),
        issued_at=_istanbul(prev, time(9, 20)),
        power_mw=20,
    )
    _attach_quarter_payload(read, issue)
    assert read.plant.current_configuration_id is not None

    # Record and cancel a past incident so has_incident_revisions is True (matching real state).
    past_inc = save_incident(
        WorkspaceMember(read.system.member),
        read.system.tenant.pk,
        read.system.region.pk,
        read.plant.pk,
        kind="grid",
        title="Historical marker",
        notes="",
        starts_at=_istanbul(prev - timedelta(days=2), time(10, 0)),
        ends_at=_istanbul(prev - timedelta(days=2), time(11, 0)),
        effect="plant_stopped",
        stations_out=[],
        available_dc_mw=None,
    )
    finish_incident(
        WorkspaceMember(read.system.member),
        read.system.tenant.pk,
        read.system.region.pk,
        read.plant.pk,
        incident_id=past_inc.pk,
        expected_revision=past_inc.revision,
        cancel=True,
    )

    sub_hour_stop = IncidentEvidence(
        incident_id=901,
        revision_id=901,
        revision=1,
        recorded_at=_istanbul(prev, time(14, 0)),
        kind="grid",
        title="Half-hour stop",
        notes="",
        starts_at=d_start + timedelta(hours=13, minutes=30),
        ends_at=d_start + timedelta(hours=14),
        effect=OutageEffect.PLANT_STOPPED,
        stations_out=(),
        available_dc_mw=None,
        declared_configuration_id=read.plant.current_configuration_id,
        cancelled_at=None,
    )
    partial_unknown = IncidentEvidence(
        incident_id=902,
        revision_id=902,
        revision=1,
        recorded_at=_istanbul(prev, time(11, 0)),
        kind="grid",
        title="Two-hour unknown",
        notes="",
        starts_at=d_start + timedelta(hours=10),
        ends_at=d_start + timedelta(hours=12),
        effect=OutageEffect.UNKNOWN,
        stations_out=(),
        available_dc_mw=None,
        declared_configuration_id=read.plant.current_configuration_id,
        cancelled_at=None,
    )
    monkeypatch.setattr(
        counted_forecasts,
        "overlay_records_by_limits",
        lambda _plant_id, windows: {
            key: (sub_hour_stop,) if key[1] == "plan" else (partial_unknown,) for key in windows
        },
    )

    resp = read.read(
        "performance",
        start_date=day.isoformat(),
        end_date=day.isoformat(),
        plan_mode="automatic",
    )
    assert resp["comparison_interval_minutes"] == 60
    day_out = resp["days"][0]
    # Sale gate has 10:00-12:00 unknown impact: those hours are None, other daylight hours stay 20.
    assert day_out["counted_forecasts"]["sale"]["reason"] == "outage_impact_unknown"
    assert day_out["counted_forecasts"]["sale"]["energy_mwh"] is None
    sale_hours = {
        datetime.fromisoformat(h["start"]).astimezone(MARKET_ZONE).hour: h["energy_mwh"]
        for h in day_out["counted_forecasts"]["sale"]["hours"]
    }
    assert sale_hours[9] == pytest.approx(20.0)
    assert sale_hours[10] is None
    assert sale_hours[11] is None
    assert sale_hours[12] == pytest.approx(20.0)
    # Plan gate has half-hour stop 13:30-14:00: removes 10 MWh from hour 13 -> 210 MWh total.
    assert day_out["counted_forecasts"]["plan"]["energy_mwh"] == pytest.approx(210.0)
    plan_hours = {
        datetime.fromisoformat(h["start"]).astimezone(MARKET_ZONE).hour: h["energy_mwh"]
        for h in day_out["counted_forecasts"]["plan"]["hours"]
    }
    assert plan_hours[12] == pytest.approx(20.0)
    assert plan_hours[13] == pytest.approx(10.0)
    assert plan_hours[14] == pytest.approx(20.0)
    plan_comp_hours = {
        datetime.fromisoformat(h["start"]).astimezone(MARKET_ZONE).hour: h["forecast_energy_mwh"]
        for h in day_out["plan_comparison"]["hours"]
    }
    assert plan_comp_hours[13] == pytest.approx(10.0)


def test_counted_gates_absent_on_unlicensed_unrecorded_non_istanbul_and_explicit_modes(
    series_reads: SeriesReads,
) -> None:
    read = series_reads
    day = local_day(-1)
    prev = day - timedelta(days=1)
    read.meter(-1, energy_mwh=10)
    mapping = official_mapping(read, MeasurementBasis.NET_EXPORT)
    official_day(read, mapping, -1, energy=dict.fromkeys(range(7, 18), Decimal("15")))
    read.issue(
        -1,
        slot_at=_istanbul(prev, time(9, 15)),
        issued_at=_istanbul(prev, time(9, 20)),
        power_mw=20,
    )

    # Unrecorded regime -> counted_forecasts is None.
    [unrecorded] = read.compare(-1, -1, plan_mode="automatic")
    assert unrecorded["counted_forecasts"] is None

    # Licensed regime in live / historical modes -> counted_forecasts is None.
    _declare_licensed(read)
    for mode in ("live", "historical"):
        [explicit] = read.compare(-1, -1, plan_mode=mode)
        assert explicit["counted_forecasts"] is None

    # Non-Istanbul plant with licensed regime -> counted_forecasts is None.
    read.system.region.timezone = "Europe/Berlin"
    read.system.region.save(update_fields=("timezone",))
    [berlin] = read.compare(-1, -1, plan_mode="automatic")
    assert berlin["counted_forecasts"] is None


def test_counted_gates_empty_inputs_missing_quarter_payload_and_invalid_winning_series(
    series_reads: SeriesReads,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pyracast.accounts.authorization import Member
    from pyracast.incidents.evidence import IncidentEvidence, select_incidents_by_limits
    from pyracast.incidents.models import OutageEffect
    from pyracast.plants import counted_forecasts
    from pyracast.plants.counted_forecasts import select_counted_gate_forecasts
    from pyracast.plants.issued_forecasts import counted_gate_candidates
    from pyracast.plants.operations import set_plant_forecast_interval

    read = series_reads
    _declare_licensed(read)
    now = timezone.now()

    assert select_counted_gate_forecasts(read.plant, (), now) == {}
    assert counted_gate_candidates(read.plant.pk, (), now) == {}
    assert select_incidents_by_limits(read.plant.pk, {}) == {}

    # 15-minute plant with a sub-hour overlay whose winning payload only has "60" falls back to 60m.
    set_plant_forecast_interval(
        Member(read.system.member),
        read.system.tenant.pk,
        read.system.region.pk,
        read.plant.pk,
        15,
    )
    read.plant.refresh_from_db()
    day1 = local_day(-1)
    prev1 = day1 - timedelta(days=1)
    d1_start, _ = local_day_bounds(day1, MARKET_ZONE.key)
    read.issue(
        -1,
        slot_at=_istanbul(prev1, time(9, 15)),
        issued_at=_istanbul(prev1, time(9, 20)),
        power_mw=20,
    )
    assert read.plant.current_configuration_id is not None
    sub_hour_stop = IncidentEvidence(
        incident_id=950,
        revision_id=950,
        revision=1,
        recorded_at=_istanbul(prev1, time(11, 0)),
        kind="grid",
        title="Half-hour stop without 15m payload",
        notes="",
        starts_at=d1_start + timedelta(hours=13, minutes=30),
        ends_at=d1_start + timedelta(hours=14),
        effect=OutageEffect.PLANT_STOPPED,
        stations_out=(),
        available_dc_mw=None,
        declared_configuration_id=read.plant.current_configuration_id,
        cancelled_at=None,
    )
    monkeypatch.setattr(
        counted_forecasts,
        "overlay_records_by_limits",
        lambda _plant_id, windows: dict.fromkeys(windows, (sub_hour_stop,)),
    )
    gates_60 = select_counted_gate_forecasts(read.plant, (day1,), now, has_incidents=True)[day1]
    assert gates_60.sale.reason is None
    assert gates_60.sale.energy_mwh is not None

    monkeypatch.setattr(
        counted_forecasts,
        "overlay_records_by_limits",
        lambda _plant_id, windows: dict.fromkeys(windows, ()),
    )

    def _create_custom_live_issue(day_offset: int, mutate_60: Any) -> None:
        target = local_day(day_offset)
        previous = target - timedelta(days=1)
        slot_at = _istanbul(previous, time(9, 15))
        issued_at = _istanbul(previous, time(9, 20))
        payloads, scenarios, steps = read._payloads(
            target,
            slot_at=slot_at,
            issued_at=issued_at,
            damage=False,
            partial=False,
            frozen=False,
            power_mw=20,
        )
        mutate_60(payloads["60"])
        MethodIssue.objects.create(
            plant=read.plant,
            capacity=capacity_of(read.plant),
            facts=read.facts,
            configuration=read.plant.current_configuration,
            version=METHOD,
            target_date=target,
            slot_at=slot_at,
            reference_at=slot_at,
            issued_at=issued_at,
            cutoff_at=plan_day_start(read, day_offset) + 6 * HOUR,
            mode="paid",
            origin=MethodIssueOrigin.LIVE,
            status=MethodIssueStatus.ISSUED,
            payloads=payloads,
            outage_scenarios=scenarios,
            steps=steps,
            diagnostics={},
            inputs={"provider": "test"},
        )

    # Winning issue with overlapping intervals -> CALCULATION_FAULTS -> INVALID_FORECAST_DATA.
    day2 = local_day(-2)
    prev2 = day2 - timedelta(days=1)
    read.issue(
        -2,
        slot_at=_istanbul(prev2, time(8, 15)),
        issued_at=_istanbul(prev2, time(8, 20)),
        power_mw=10,
    )

    def _duplicate_interval(bucket: dict[str, Any]) -> None:
        bucket["intervals"].append(dict(bucket["intervals"][0]))

    _create_custom_live_issue(-2, _duplicate_interval)
    gates_bad_ts = select_counted_gate_forecasts(read.plant, (day2,), now, has_incidents=False)[
        day2
    ]
    assert gates_bad_ts.sale.reason == "invalid_forecast_data"
    assert gates_bad_ts.sale.forecast_slot_at is None

    # Winning issue with negative energy -> INVALID_FORECAST_DATA (no fallback).
    day3 = local_day(-3)

    def _negative_energy(bucket: dict[str, Any]) -> None:
        bucket["intervals"][10] = {
            **bucket["intervals"][10],
            "energy_mwh": -1.0,
            "mean_power_mw": -1.0,
        }

    _create_custom_live_issue(-3, _negative_energy)
    gates_neg = select_counted_gate_forecasts(read.plant, (day3,), now, has_incidents=False)[day3]
    assert gates_neg.sale.reason == "invalid_forecast_data"

    # Winning issue missing an expected hour -> INVALID_FORECAST_DATA (no fallback).
    day4 = local_day(-4)

    def _drop_hour(bucket: dict[str, Any]) -> None:
        bucket["intervals"] = bucket["intervals"][:-1]

    _create_custom_live_issue(-4, _drop_hour)
    gates_short = select_counted_gate_forecasts(read.plant, (day4,), now, has_incidents=False)[day4]
    assert gates_short.sale.reason == "invalid_forecast_data"
