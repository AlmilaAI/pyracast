# ruff: noqa: RUF001
"""Real-PostgreSQL and numerical tests for SALES-KIT1 Evidence & CFO Trial Approval packs."""

from __future__ import annotations

import html as html_lib
import io
import json
from dataclasses import replace
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any
from unittest.mock import patch

import openpyxl
import pytest
from allauth.mfa.models import Authenticator
from django.contrib.auth.models import User
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import OperationalError
from django.http import Http404
from django.test import Client
from django.urls import reverse

from pyracast.accounts.authorization import Member, Platform
from pyracast.accounts.models import Membership, WorkspaceRole
from pyracast.epias import TIMEZONE as MARKET_ZONE
from pyracast.error_cost import (
    DeviationTerms,
    Direction,
    ImbalanceTerms,
    PriceLimits,
    PriceSteps,
)
from pyracast.errors import DomainError, ErrorCode, ForbiddenError
from pyracast.hosted_weather.models import SatelliteLightDay
from pyracast.incidents.models import (
    StopDecision,
    StopVerdict,
)
from pyracast.local_time import local_day_bounds
from pyracast.market_rules.models import MarketDecision, MarketRuleValue
from pyracast.metering.market_price_models import (
    BalanceDirection,
    MarketPrice,
    PriceSeries,
    SystemDirection,
)
from pyracast.method_forecasts.kgup_reads import kgup_forecast_days
from pyracast.method_forecasts.stored_light import stored_satellite_light
from pyracast.outreach.comparisons import compare_plant
from pyracast.outreach.customer_proof_payload import customer_pack_payload
from pyracast.outreach.customer_proof_render import render_customer_proof_html
from pyracast.outreach.pack_copy import (
    ANNUAL_ENERGY_UNKNOWN_NOTE,
    ERROR_COST_CAVEAT,
    FORECAST_NOTE,
    NON_BINDING_PRICE_NOTE,
    TRIAL_INTERIM_TITLE,
    TRIAL_REVIEW_TITLE,
    breakeven_sentence,
    format_tr_decimal,
    non_final_rate_note,
    recalculated_note,
    seasonality_warning,
    trial_delivery_sentence,
)
from pyracast.outreach.pack_costs import evaluate_paired_costs
from pyracast.outreach.pack_guardrails import (
    default_settled_month,
    detect_unverified_zero_runs,
    evaluate_evidence_guardrails,
    is_settlement_workday,
    settlement_calendar,
    validate_period,
)
from pyracast.outreach.pack_metrics import (
    compute_breakeven,
    compute_coverage,
    compute_paired_mae,
    compute_trial_mae,
    evidence_verdict,
    rank_days_and_hours,
    validate_annual_price,
    worst_trial_day,
)
from pyracast.outreach.pack_payload import (
    evidence_pack_payload,
    refusal_payload,
    trial_pack_payload,
)
from pyracast.outreach.pack_render import render_evidence_html, render_trial_html
from pyracast.outreach.pack_types import (
    AnnualEnergySource,
    EvidencePack,
    EvidenceRequest,
    ForecastOrigin,
    MeterStatus,
    PackHour,
    PackRefusal,
    PackRefusalCode,
    PackRefused,
    PackScope,
    SettlementCalendar,
    TrialPack,
    TrialRequest,
)
from pyracast.outreach.pack_workbook import (
    evidence_pack_filename,
    evidence_pack_workbook,
    trial_pack_filename,
    trial_pack_workbook,
)
from pyracast.outreach.sales_packs import build_evidence_pack, build_trial_pack
from pyracast.plants.capacity import (
    OtherGenerationSpec,
    StorageSpec,
    plant_capacity,
    record_capacity,
)
from pyracast.plants.error_cost_month import ErrorCostDayRates, MarketHourPrice, UsedRule
from pyracast.plants.models import CapacityOrigin, Plant
from tests.support.api import verified_admin
from tests.support.compared_month import (
    DAYS,
    OCTOBER,
    ComparedPlant,
    energies,
    planned_plant,
    record_settlement_receipt,
)
from tests.support.domain import NOW, make_system
from tests.support.forecast_deletion import remove_live
from tests.support.incidents import incident as record_incident
from tests.support.invariants import stored_again
from tests.support.series_reads import HOUR, SeriesReads
from tests.support.series_reads import series_reads_fixture as series_reads_fixture
from tests.support.step_up import with_proof
from tests.support.support_visits import operator_in_visit

REVIEW_NOW = datetime(2026, 11, 20, 10, 0, tzinfo=MARKET_ZONE).astimezone(UTC)
INTERIM_NOW = datetime(2026, 11, 10, 10, 0, tzinfo=MARKET_ZONE).astimezone(UTC)

STEPPED_SHORT = ImbalanceTerms(
    Decimal("0.06"),
    Decimal("0.03"),
    PriceSteps(Decimal("100"), Decimal("100"), Decimal("1.05")),
    PriceLimits(Decimal(0), Decimal(4500), Decimal(4500)),
)
STEPPED_SURPLUS = ImbalanceTerms(
    Decimal("0.03"),
    Decimal("0.06"),
    PriceSteps(Decimal("100"), Decimal("100"), Decimal("1.05")),
    PriceLimits(Decimal(0), Decimal(4500), Decimal(4500)),
)
DEV_2026 = DeviationTerms(Decimal("0.08"), Decimal("0.05"), Decimal("750"))


def _make_hour(
    day: date,
    hour_local: int,
    *,
    actual: str | None = "10.000",
    plan: str | None = "11.000",
    forecast: str | None = "10.500",
    origin: ForecastOrigin = ForecastOrigin.LIVE_ON_TIME,
    meter_status: MeterStatus | None = MeterStatus.SETTLEMENT_RECHECKED,
    declared_stop: bool = False,
    power_out_mwp: str | None = None,
    power_out_unknown: bool = False,
    curtailed: bool = False,
    dispatch: bool = False,
    false_zero: bool = False,
    clock_shifted: bool = False,
    left_out_reason: str | None = None,
) -> PackHour:
    start = datetime.combine(day, time(hour_local), MARKET_ZONE).astimezone(UTC)
    return PackHour(
        day=day,
        start=start,
        end=start + HOUR,
        actual_mwh=Decimal(actual) if actual is not None else None,
        plan_mwh=Decimal(plan) if plan is not None else None,
        forecast_mwh=Decimal(forecast) if forecast is not None else None,
        forecast_available_at=start - timedelta(hours=24) if forecast is not None else None,
        forecast_origin=origin,
        meter_status=meter_status,
        declared_stop=declared_stop,
        power_out_mwp=Decimal(power_out_mwp) if power_out_mwp is not None else None,
        power_out_unknown=power_out_unknown,
        curtailed=curtailed,
        dispatch=dispatch,
        false_zero=false_zero,
        clock_shifted=clock_shifted,
        left_out_reason=left_out_reason,
    )


def _seed_market_rules_2026() -> None:
    if MarketDecision.objects.exists():
        return
    decision = MarketDecision.objects.create(
        title="14907 sayili Kurul Karari",
        article="Madde 2",
        gazette_url="https://www.resmigazete.gov.tr/eskiler/2026/10/20261019-9.pdf",
        first_day=date(2026, 1, 1),
        is_final=True,
        read_on=date(2026, 10, 20),
    )
    numeric = {
        "settlement.intervalMinutes": Decimal("60"),
        "imbalance.lowPriceThreshold": Decimal("100"),
        "imbalance.lowPriceBase": Decimal("100"),
        "market.priceCeiling": Decimal("4500"),
        "imbalance.ceilingStep": Decimal("0.05"),
        "imbalance.k.deficit": Decimal("0.06"),
        "imbalance.l.deficit": Decimal("0.03"),
        "imbalance.k.surplus": Decimal("0.03"),
        "imbalance.l.surplus": Decimal("0.06"),
        "imbalance.k.balanced": Decimal("0.03"),
        "imbalance.l.balanced": Decimal("0.03"),
        "kupst.tolerance.licensed": Decimal("0.08"),
        "kupst.coefficient.licensed": Decimal("0.05"),
        "kupst.priceFloor": Decimal("750"),
        "kupst.manyFaults.threshold": Decimal("30"),
        "kupst.manyFaults.coefficient": Decimal("0.08"),
    }
    MarketRuleValue.objects.bulk_create(
        [
            MarketRuleValue(decision=decision, code="imbalance.formula", choice="stepped"),
            *[
                MarketRuleValue(decision=decision, code=code, number=value)
                for code, value in numeric.items()
            ],
        ]
    )


def _seed_market_prices(
    first_day: date,
    last_day: date,
    *,
    ptf: Decimal = Decimal("2000.00"),
    smf: Decimal = Decimal("2500.00"),
    direction: str = BalanceDirection.SHORT,
) -> None:
    ptf_rows: list[MarketPrice] = []
    smf_rows: list[MarketPrice] = []
    dir_rows: list[SystemDirection] = []
    for offset in range((last_day - first_day).days + 1):
        day = first_day + timedelta(days=offset)
        start, end = local_day_bounds(day, MARKET_ZONE.key)
        for index in range((end - start) // HOUR):
            moment = start + index * HOUR
            ptf_rows.append(
                MarketPrice(
                    series=PriceSeries.DAY_AHEAD,
                    starts_at=moment,
                    publication=1,
                    price=ptf,
                    first_seen_at=NOW,
                )
            )
            smf_rows.append(
                MarketPrice(
                    series=PriceSeries.SYSTEM_MARGINAL,
                    starts_at=moment,
                    publication=1,
                    price=smf,
                    first_seen_at=NOW,
                )
            )
            dir_rows.append(
                SystemDirection(
                    starts_at=moment,
                    publication=1,
                    direction=direction,
                    first_seen_at=NOW,
                )
            )
    MarketPrice.objects.bulk_create(ptf_rows + smf_rows)
    SystemDirection.objects.bulk_create(dir_rows)


def _setup_clean_october_plant(
    read: SeriesReads,
    *,
    settled: bool = True,
    rechecked: bool = True,
    with_prices: bool = True,
    forecast_error: int = 1,
    issue_clock: time = time(8, 0),
    is_internal: bool = False,
) -> ComparedPlant:
    if is_internal:
        read.system.tenant.is_internal = True
        read.system.tenant.save(update_fields=("is_internal",))
    plant_fixture = planned_plant(read)
    kind = "settlement_injection" if settled else "realtime_generation"
    for index, day in enumerate(DAYS):
        # Vary forecast error cleanly across days so rankings have deterministic spread.
        day_err = forecast_error + (index % 3)
        plant_fixture.issue(day, energies(day_err), clock=issue_clock)
        plant_fixture.measure(day, energies(), kind=kind)
    if settled and rechecked:
        record_settlement_receipt(
            plant_fixture,
            OCTOBER,
            DAYS[-1],
            acquired_at=datetime(2026, 11, 17, 8, 0, tzinfo=MARKET_ZONE).astimezone(UTC),
        )
    if with_prices:
        _seed_market_rules_2026()
        _seed_market_prices(OCTOBER, DAYS[-1])
    return plant_fixture


# --- Pure numerical & guardrail unit tests ---


def test_independent_mae_and_rankings_match_hand_calculated_reference() -> None:
    day1 = date(2026, 11, 1)
    day2 = date(2026, 11, 2)
    day3 = date(2026, 11, 3)
    day4 = date(2026, 11, 4)
    # Day 1 independent check: actual=[10, 20, 30], forecast=[12, 17, 34], kgup=[11, 25, 24]
    # Forecast abs errors: [2, 3, 4] -> sum=9, MAE=3.000
    # KGUP abs errors: [1, 5, 6] -> sum=12, MAE=4.000, lead=+3.000
    hours = [
        _make_hour(day1, 9, actual="10", forecast="12", plan="11"),
        _make_hour(day1, 10, actual="20", forecast="17", plan="25"),
        _make_hour(day1, 11, actual="30", forecast="34", plan="24"),
    ]
    fc_mae, kgup_mae, lead = compute_paired_mae(hours)
    assert fc_mae == Decimal("3.000")
    assert kgup_mae == Decimal("4.000")
    assert lead == Decimal("1.000")

    # Add 3 more days with distinct leads and worst-day MAEs + tiebreak on earliest date.
    more = [
        *hours,
        _make_hour(day2, 10, actual="20", forecast="21", plan="30"),
        _make_hour(day3, 10, actual="20", forecast="26", plan="21"),
        _make_hour(day4, 10, actual="20", forecast="26", plan="28"),
    ]
    strongest, worst_days, worst_hours = rank_days_and_hours(more)
    assert [row.day for row in strongest] == [day2, day1, day4]
    assert strongest[0].lead_mwh == Decimal("9")
    # day3 and day4 tie at 6.000 MAE -> earliest date (day3) wins first.
    assert [row.day for row in worst_days] == [day3, day4, day1]
    assert [row.forecast_error_mwh for row in worst_hours] == [
        Decimal("6"),
        Decimal("6"),
        Decimal("4"),
    ]
    assert worst_hours[0].day == day3
    worst_tr = worst_trial_day(more)
    assert worst_tr is not None
    assert worst_tr.day == day3
    assert worst_trial_day([]) is None


def test_evidence_verdict_covers_closer_plan_closer_few_days_and_no_clear_difference() -> None:
    days = [date(2026, 11, d) for d in range(1, 6)]
    # Clear consistent lead across all 5 days.
    closer = [_make_hour(d, 10, actual="10", forecast="11", plan="14") for d in days]
    assert evidence_verdict(closer) == "closer"

    # Plan clearly closer.
    plan_better = [_make_hour(d, 10, actual="10", forecast="15", plan="11") for d in days]
    assert evidence_verdict(plan_better) == "plan_closer"

    # Lead comes ONLY from best 3 days (days 4 & 5 have negative lead).
    few = [
        _make_hour(days[0], 10, actual="10", forecast="10", plan="16"),
        _make_hour(days[1], 10, actual="10", forecast="10", plan="16"),
        _make_hour(days[2], 10, actual="10", forecast="10", plan="16"),
        _make_hour(days[3], 10, actual="10", forecast="12", plan="11"),
        _make_hour(days[4], 10, actual="10", forecast="12", plan="11"),
    ]
    assert evidence_verdict(few) == "few_days"

    # Tiny difference (<10%).
    small = [_make_hour(d, 10, actual="10", forecast="11.9", plan="12.0") for d in days]
    assert evidence_verdict(small) == "no_clear_difference"


def test_trial_mae_and_coverage_handle_empty_and_partial_plan() -> None:
    assert compute_trial_mae([]) == (None, 0, None, None)
    day1 = date(2026, 11, 1)
    no_plan = [_make_hour(day1, 10, actual="10", forecast="12", plan=None)]
    assert compute_trial_mae(no_plan) == (Decimal("2.000"), 0, None, None)
    # M1 regression: side-by-side MAE uses identical paired hours; missing plan stays None.
    mixed_plan = [
        _make_hour(day1, 9, actual="10", forecast="10", plan=None),
        _make_hour(day1, 10, actual="10", forecast="13", plan="12"),
    ]
    assert compute_trial_mae(mixed_plan) == (
        Decimal("1.500"),
        1,
        Decimal("3.000"),
        Decimal("2.000"),
    )
    wd_no_plan = worst_trial_day(no_plan)
    assert wd_no_plan is not None
    assert wd_no_plan.plan_mae_mwh is None
    assert wd_no_plan.plan_total_error_mwh is None
    assert wd_no_plan.lead_mwh is None

    empty_cov = compute_coverage([], period_days=30)
    assert empty_cov.coverage_percent == Decimal("0.0")
    assert empty_cov.declared_stop_percent == Decimal("0.0")
    partial_day = [
        _make_hour(day1, 9, actual="10", forecast="11", plan="12"),
        _make_hour(
            day1, 10, actual=None, forecast="11", plan="12", left_out_reason="no_production"
        ),
    ]
    cov = compute_coverage(partial_day, period_days=1)
    assert cov.left_out_counts == {"no_production": 1}
    assert cov.paired_days == 0  # 50% < 80% day threshold


def test_breakeven_math_and_validation_rules() -> None:
    # 120,000 / 18,000 = 6.6666... -> 6.67 TL/MWh
    settled = compute_breakeven(
        annual_price_tl=Decimal("120000.00"),
        vat_included=False,
        capacity_ac_mw=Decimal("10"),
        capacity_dc_mw=Decimal("12"),
        capacity_source="Santral kaydi",
        last_12_settled_mwh=Decimal("18000"),
        last_12_period_label="1 Aralik 2025 - 30 Kasim 2026",
        measured_period_mwh=Decimal("1500"),
        measured_days=30,
        measured_period_label="Kasim 2026",
        allow_annualized_period=True,
        capacity_changed_in_period=False,
        annual_yield_mwh_per_mw=None,
        annual_yield_basis=None,
        annual_yield_source=None,
    )
    assert settled.energy_source == AnnualEnergySource.LAST_12_SETTLED_MONTHS
    assert settled.breakeven_tl_per_mwh == Decimal("6.67")
    assert "6,67 TL" in breakeven_sentence(
        settled.annual_price_tl,
        settled.vat_included,
        settled.annual_energy_mwh or Decimal(0),
        settled.breakeven_tl_per_mwh or Decimal(0),
    )

    # Annualized measured period when 12 months unavailable and capacity constant.
    annualized = compute_breakeven(
        annual_price_tl=Decimal("73000.00"),
        vat_included=True,
        capacity_ac_mw=Decimal("10"),
        capacity_dc_mw=Decimal("12"),
        capacity_source="Santral kaydi",
        last_12_settled_mwh=None,
        last_12_period_label=None,
        measured_period_mwh=Decimal("1000"),
        measured_days=30,
        measured_period_label="Kasim 2026",
        allow_annualized_period=True,
        capacity_changed_in_period=False,
        annual_yield_mwh_per_mw=None,
        annual_yield_basis=None,
        annual_yield_source=None,
    )
    assert annualized.energy_source == AnnualEnergySource.ANNUALIZED_MEASURED_PERIOD
    # annual_energy = 1000 * 365 / 30 = 12166.6666... -> 73000 / 12166.6666... = 6.00
    assert annualized.breakeven_tl_per_mwh == Decimal("6.00")

    # Capacity changed in period refuses silent annualization -> falls through to unknown.
    changed = compute_breakeven(
        annual_price_tl=Decimal("73000.00"),
        vat_included=False,
        capacity_ac_mw=Decimal("10"),
        capacity_dc_mw=Decimal("12"),
        capacity_source="Santral kaydi",
        last_12_settled_mwh=None,
        last_12_period_label=None,
        measured_period_mwh=Decimal("1000"),
        measured_days=30,
        measured_period_label="Kasim 2026",
        allow_annualized_period=True,
        capacity_changed_in_period=True,
        annual_yield_mwh_per_mw=None,
        annual_yield_basis=None,
        annual_yield_source=None,
    )
    assert changed.energy_source == AnnualEnergySource.ANNUAL_ENERGY_UNKNOWN
    assert changed.breakeven_tl_per_mwh is None

    # Capacity yield strictly matches AC or DC basis.
    dc_yield = compute_breakeven(
        annual_price_tl=Decimal("120000"),
        vat_included=False,
        capacity_ac_mw=Decimal("10"),
        capacity_dc_mw=Decimal("12"),
        capacity_source="Santral kaydi",
        last_12_settled_mwh=None,
        last_12_period_label=None,
        measured_period_mwh=None,
        measured_days=None,
        measured_period_label=None,
        allow_annualized_period=False,
        capacity_changed_in_period=False,
        annual_yield_mwh_per_mw=Decimal("1500"),
        annual_yield_basis="dc",
        annual_yield_source="PVsyst raporu",
    )
    assert dc_yield.energy_source == AnnualEnergySource.CAPACITY_YIELD
    assert dc_yield.annual_energy_mwh == Decimal("18000.000")
    assert dc_yield.breakeven_tl_per_mwh == Decimal("6.67")

    # Invalid prices & yield inputs refused cleanly.
    for bad_price in (Decimal("0"), Decimal("-10"), Decimal("NaN"), Decimal("100.123")):
        with pytest.raises(DomainError):
            validate_annual_price(bad_price)

    for kwargs in (
        {
            "annual_yield_mwh_per_mw": Decimal("-1"),
            "annual_yield_basis": "ac",
            "annual_yield_source": "x",
        },
        {
            "annual_yield_mwh_per_mw": Decimal("1500"),
            "annual_yield_basis": None,
            "annual_yield_source": "x",
        },
        {
            "annual_yield_mwh_per_mw": Decimal("1500"),
            "annual_yield_basis": "ac",
            "annual_yield_source": " ",
        },
        {
            "annual_yield_mwh_per_mw": Decimal("1500"),
            "annual_yield_basis": "ac",
            "annual_yield_source": "x",
            "capacity_ac_mw": None,
        },
    ):
        base: dict[str, Any] = {
            "annual_price_tl": Decimal("100000"),
            "vat_included": False,
            "capacity_ac_mw": Decimal("10"),
            "capacity_dc_mw": Decimal("12"),
            "capacity_source": "Santral",
            "last_12_settled_mwh": None,
            "last_12_period_label": None,
            "measured_period_mwh": None,
            "measured_days": None,
            "measured_period_label": None,
            "allow_annualized_period": False,
            "capacity_changed_in_period": False,
        }
        base.update(kwargs)
        with pytest.raises(DomainError):
            compute_breakeven(**base)


def test_settlement_calendar_handles_workdays_weekends_holidays_and_unknown_year() -> None:
    # Nov 2026 -> Dec 15, 2026 is Tuesday -> review Dec 16, 2026.
    nov = settlement_calendar(date(2026, 11, 30))
    assert isinstance(nov, SettlementCalendar)
    assert (nov.preliminary_due, nov.final_due, nov.review_on) == (
        date(2026, 12, 11),
        date(2026, 12, 15),
        date(2026, 12, 16),
    )

    # Dec 2026 -> Jan 15, 2027 is Friday -> review Jan 16, 2027.
    dec = settlement_calendar(date(2026, 12, 31))
    assert isinstance(dec, SettlementCalendar)
    assert dec.final_due == date(2027, 1, 15)
    assert dec.review_on == date(2027, 1, 16)

    # Jul 2026 -> Aug 15, 2026 is Saturday -> final Aug 17 Monday -> review Aug 18 Tuesday.
    jul = settlement_calendar(date(2026, 7, 31))
    assert isinstance(jul, SettlementCalendar)
    assert jul.final_due == date(2026, 8, 17)
    assert jul.review_on == date(2026, 8, 18)

    # Apr 2027 -> May 15 Sat, May 16-19 Kurban + 19 Mayis -> final May 20 Thu -> review May 21.
    apr = settlement_calendar(date(2027, 4, 30))
    assert isinstance(apr, SettlementCalendar)
    assert apr.final_due == date(2027, 5, 20)
    assert apr.review_on == date(2027, 5, 21)

    # Dec 2027 -> Jan 2028 holiday calendar unknown -> explicit refusal.
    unknown = settlement_calendar(date(2027, 12, 31))
    assert isinstance(unknown, PackRefusal)
    assert unknown.code == PackRefusalCode.HOLIDAY_CALENDAR_UNKNOWN
    assert is_settlement_workday(date(2028, 1, 15)) is None

    # Default settled month picks latest month whose review_on <= today.
    assert default_settled_month(date(2026, 12, 20)) == (date(2026, 11, 1), date(2026, 11, 30))
    assert default_settled_month(date(2026, 12, 10)) == (date(2026, 10, 1), date(2026, 10, 31))
    # M5 regression: unknown holiday year refuses immediately instead of falling back 18+ months.
    unknown_default = default_settled_month(date(2029, 6, 1))
    assert isinstance(unknown_default, PackRefusal)
    assert unknown_default.code == PackRefusalCode.HOLIDAY_CALENDAR_UNKNOWN

    # Period validation boundaries.
    assert validate_period(date(2026, 11, 10), date(2026, 11, 1), date(2026, 12, 1)) is not None
    assert validate_period(date(2026, 11, 1), date(2026, 11, 24), date(2026, 12, 1)) is not None
    assert validate_period(date(2026, 11, 1), date(2026, 11, 25), date(2026, 12, 1)) is None
    assert validate_period(date(2026, 8, 1), date(2026, 10, 31), date(2026, 12, 1)) is None
    assert validate_period(date(2026, 8, 1), date(2026, 11, 1), date(2026, 12, 1)) is not None


def test_unverified_zero_run_detection_respects_satellites_sun_gaps_and_outages() -> None:
    day1 = date(2026, 7, 15)  # high summer sun in Konya (37.87, 32.48)
    lat, lon = 37.87, 32.48
    ac = {day1: Decimal("10")}
    dc = {day1: Decimal("12")}

    # 3 consecutive sunny hours with actual=0 and forecast=5.0 -> detected!
    three = [_make_hour(day1, h, actual="0", forecast="5.0") for h in (10, 11, 12)]
    runs = detect_unverified_zero_runs(
        three, ac_mw_by_day=ac, dc_mw_by_day=dc, latitude=lat, longitude=lon
    )
    assert len(runs) == 1
    assert len(runs[0]) == 3

    # Dark satellites (>=2 witnesses all < 100 W/m2) break the middle hour -> NOT flagged.
    sat_dark = {three[1].start: (50.0, 80.0)}
    assert (
        detect_unverified_zero_runs(
            three,
            ac_mw_by_day=ac,
            dc_mw_by_day=dc,
            latitude=lat,
            longitude=lon,
            satellite_light=sat_dark,
        )
        == ()
    )

    # Conflicting satellite (one >=100 W/m2) does NOT exonerate -> flagged!
    sat_mixed = {three[1].start: (50.0, 250.0)}
    assert (
        len(
            detect_unverified_zero_runs(
                three,
                ac_mw_by_day=ac,
                dc_mw_by_day=dc,
                latitude=lat,
                longitude=lon,
                satellite_light=sat_mixed,
            )
        )
        == 1
    )

    # Clear-sky fallback when forecast is None still flags 3 sunny zero hours.
    no_fc = [_make_hour(day1, h, actual="0", forecast=None) for h in (10, 11, 12)]
    assert (
        len(
            detect_unverified_zero_runs(
                no_fc, ac_mw_by_day=ac, dc_mw_by_day=dc, latitude=lat, longitude=lon
            )
        )
        == 1
    )

    # Non-contiguous gap (10, 11, 12, gap at 13, 14) preserves the first 3-hour streak.
    gapped = [
        *three,
        _make_hour(day1, 14, actual="0", forecast="5.0"),
    ]
    assert (
        len(
            detect_unverified_zero_runs(
                gapped, ac_mw_by_day=ac, dc_mw_by_day=dc, latitude=lat, longitude=lon
            )
        )
        == 1
    )

    # Declared stop in middle breaks streak; trailing valid hour flushes prior 3-hour streak.
    with_outage = [
        _make_hour(day1, 10, actual="0", forecast="5.0"),
        _make_hour(day1, 11, actual="0", forecast="5.0", declared_stop=True),
        _make_hour(day1, 12, actual="0", forecast="5.0"),
    ]
    assert (
        detect_unverified_zero_runs(
            with_outage, ac_mw_by_day=ac, dc_mw_by_day=dc, latitude=lat, longitude=lon
        )
        == ()
    )

    # 3 zeros followed by normal production flushes the run; missing capacity skips day.
    flushed = [*three, _make_hour(day1, 13, actual="6.0", forecast="6.0")]
    assert (
        len(
            detect_unverified_zero_runs(
                flushed, ac_mw_by_day=ac, dc_mw_by_day=dc, latitude=lat, longitude=lon
            )
        )
        == 1
    )
    flushed_low_sun = [*three, _make_hour(day1, 20, actual="0", forecast="0")]
    assert (
        len(
            detect_unverified_zero_runs(
                flushed_low_sun, ac_mw_by_day=ac, dc_mw_by_day=dc, latitude=lat, longitude=lon
            )
        )
        == 1
    )
    assert (
        detect_unverified_zero_runs(
            three, ac_mw_by_day={}, dc_mw_by_day={}, latitude=lat, longitude=lon
        )
        == ()
    )
    # 3 zeros followed by a dark satellite hour flushes streak on else branch.
    four = [_make_hour(day1, h, actual="0", forecast="5.0") for h in (10, 11, 12, 13)]
    assert (
        len(
            detect_unverified_zero_runs(
                four,
                ac_mw_by_day=ac,
                dc_mw_by_day=dc,
                latitude=lat,
                longitude=lon,
                satellite_light={four[3].start: (20.0, 30.0)},
            )
        )
        == 1
    )


def test_evaluate_evidence_guardrails_returns_all_applicable_codes() -> None:
    day1 = date(2026, 11, 1)
    hours = [_make_hour(day1, h, declared_stop=True) for h in (9, 10, 11)]
    refusals = evaluate_evidence_guardrails(
        period_days=30,
        hours=hours,
        meter_status=MeterStatus.REALTIME_PROVISIONAL,
        allow_provisional=False,
        has_settlement_readings=False,
        has_provisional_readings=True,
        rechecked_after_review=False,
        review_reached=False,
        has_any_plan=False,
        has_any_live_on_time=False,
        clock_shifted=True,
        clock_verified=False,
        undeclared_proven_stops=1,
        unverified_zero_runs=((hours[0].start, hours[1].start, hours[2].start),),
    )
    codes = {item.code for item in refusals}
    assert codes == {
        PackRefusalCode.PROVISIONAL_ONLY,
        PackRefusalCode.NO_FIRST_KGUP,
        PackRefusalCode.NO_LIVE_FORECAST,
        PackRefusalCode.CLOCK_SHIFT,
        PackRefusalCode.INSUFFICIENT_PAIRED_DAYS,
        PackRefusalCode.INSUFFICIENT_PAIRED_HOURS,
        PackRefusalCode.DECLARED_STOPS,
        PackRefusalCode.UNDECLARED_STOP,
        PackRefusalCode.ZERO_RUN_UNVERIFIED,
    }

    # CLOCK_UNVERIFIED and SETTLEMENT_UNVERIFIED branches.
    refusals2 = evaluate_evidence_guardrails(
        period_days=30,
        hours=hours,
        meter_status=MeterStatus.SETTLEMENT_PRELIMINARY,
        allow_provisional=False,
        has_settlement_readings=True,
        has_provisional_readings=False,
        rechecked_after_review=False,
        review_reached=False,
        has_any_plan=True,
        has_any_live_on_time=True,
        clock_shifted=False,
        clock_verified=False,
        undeclared_proven_stops=0,
        unverified_zero_runs=(),
    )
    codes2 = {item.code for item in refusals2}
    assert PackRefusalCode.SETTLEMENT_UNVERIFIED in codes2
    assert PackRefusalCode.CLOCK_UNVERIFIED in codes2


def test_evaluate_paired_costs_exact_money1_math_and_exclusion_buckets() -> None:
    day1 = date(2026, 11, 1)
    h1 = _make_hour(day1, 9, actual="10", forecast="11", plan="13")
    h2 = _make_hour(day1, 10, actual="10", forecast="11", plan="13", curtailed=True)
    h3 = _make_hour(day1, 11, actual="10", forecast="11", plan="13", dispatch=True)
    h4 = _make_hour(day1, 12, actual="10", forecast="11", plan="13")  # missing price
    h5 = _make_hour(day1, 13, actual="10", forecast="11", plan="13")  # missing direction
    h6 = _make_hour(day1, 14, actual="10", forecast="11", plan="13")  # missing direction rate

    prices = {
        h1.start: MarketHourPrice(Decimal("2000"), Decimal("2500"), Direction.SHORT),
        h5.start: MarketHourPrice(Decimal("2000"), Decimal("2500"), None),
        h6.start: MarketHourPrice(Decimal("2000"), Decimal("2500"), Direction.BALANCED),
    }
    non_final_rule = UsedRule(
        code="imbalance.formula",
        title="Formula",
        unit="text",
        value="plain",
        first_day=date(2027, 1, 1),
        decision_id=1,
        decision_title="Decision",
        article="1",
        gazette_url="https://example.invalid",
        is_final=False,
    )
    rates = ErrorCostDayRates(
        quarter_hour=False,
        formula="stepped",
        imbalance_terms={Direction.SHORT: STEPPED_SHORT, Direction.SURPLUS: STEPPED_SURPLUS},
        deviation_terms=DEV_2026,
        many_faults_threshold=30,
        many_faults_coefficient=Decimal("0.08"),
        used_rules=(non_final_rule,),
    )
    summary = evaluate_paired_costs(
        [h1, h2, h3, h4, h5, h6],
        timezone_name=MARKET_ZONE.key,
        first_day=day1,
        last_day=day1,
        regime_rows=(),
        capacity_rows=(),
        prices=prices,
        rates_on=lambda _d: rates,
    )
    assert summary.eligible is True
    assert summary.priced_hours == 1
    assert summary.total_paired_hours == 6
    assert summary.unpriced_by_reason == {
        "curtailed": 1,
        "grid_outage": 1,
        "missing_direction": 1,
        "missing_price": 1,
        "rate_missing": 1,
    }
    # A formula that is not final is said beside its open amounts, not for the month.
    assert summary.any_rate_not_final is False

    # Shortfall costs 2500 * 1.06 - 2000 = 650 TL/MWh. Charge 125 TL/MWh
    # beyond 8% of the reference, on 0.12 and 1.96 MWh respectively.
    assert summary.forecast is not None
    assert summary.plan is not None
    assert summary.forecast.imbalance_tl == Decimal("650.00")
    assert summary.forecast.kupst_tl == Decimal("15.00")
    assert summary.plan.imbalance_tl == Decimal("1950.00")
    assert summary.plan.kupst_tl == Decimal("245.00")
    assert summary.delta_tl == Decimal("-1530.00")

    # Quarter-hour unsupported & rate-missing & non-Istanbul ineligible branches.
    qh_rates = ErrorCostDayRates(True, None, None, None, None, None, ())
    qh_summary = evaluate_paired_costs(
        [h1],
        timezone_name=MARKET_ZONE.key,
        first_day=day1,
        last_day=day1,
        regime_rows=(),
        capacity_rows=(),
        prices=prices,
        rates_on=lambda _d: qh_rates,
    )
    assert qh_summary.quarter_hour_unsupported is True
    assert qh_summary.priced_hours == 0

    empty_rates = ErrorCostDayRates(False, None, None, None, None, None, ())
    rm_summary = evaluate_paired_costs(
        [h1],
        timezone_name=MARKET_ZONE.key,
        first_day=day1,
        last_day=day1,
        regime_rows=(),
        capacity_rows=(),
        prices=prices,
        rates_on=lambda _d: empty_rates,
    )
    assert rm_summary.unpriced_by_reason == {"rate_missing": 1}

    ineligible = evaluate_paired_costs(
        [h1],
        timezone_name="Europe/Berlin",
        first_day=day1,
        last_day=day1,
        regime_rows=(),
        capacity_rows=(),
        prices=prices,
        rates_on=lambda _d: rates,
    )
    assert ineligible.eligible is False


def test_copy_helpers_cover_all_variants() -> None:
    assert format_tr_decimal(Decimal("-0.0001"), 2) == "0,00"
    assert format_tr_decimal(Decimal("120000"), 0) == "120.000"
    assert "kesinleşmedi" in non_final_rate_note()
    assert "30 günlük" in seasonality_warning(30)
    assert "tamamında" in trial_delivery_sentence(30, 30, 0, 0)
    assert "2 gün 15:30'a yetişmedi." in trial_delivery_sentence(30, 27, 2, 1)
    assert "3 gün için model tahmini var." in recalculated_note(3)
    assert "Bu tahminleri hata hesabına katmadık." in recalculated_note(3)
    assert "Bu günleri" not in recalculated_note(3)
    assert "Modelimiz o gün çalışsaydı ne tahmin ederdi?" in recalculated_note(3)
    assert recalculated_note(3, include_count=False).startswith(
        "Model tahminlerini hata hesabına katmadık."
    )
    from pyracast.outreach.pack_copy import missed_days_note

    assert "2 gün" in missed_days_note(2)


# --- Real-PostgreSQL integration tests ---


def _check_common_hours(result: EvidencePack, admin: User, plant: Plant, scope: PackScope) -> None:
    trial = build_trial_pack(
        Platform(admin),
        scope,
        TrialRequest(annual_price_tl=Decimal("84000"), month="2026-10"),
        now=REVIEW_NOW,
    )
    assert isinstance(trial, TrialPack)
    plant.refresh_from_db()
    compared = compare_plant(plant, REVIEW_NOW)
    period = compared.figures.month
    frozen = compared.freeze(period)
    proof = customer_pack_payload(result)
    assert proof["status"] == "ready"
    assert html_lib.unescape(render_customer_proof_html(proof)).count(FORECAST_NOTE) == 1
    assert frozen.statement["origin"] in FORECAST_NOTE
    assert frozen.statement["blocks"][0]["forecast_label"] == "KGÜP tahmini"
    counted = {h.start: h.forecast_mwh for h in result.hours if h.paired_with_plan}
    assert counted == {h.start: h.forecast_mwh for h in trial.hours if h.paired_with_plan}
    assert counted == {h.start: h.forecast for h in period.counted}
    assert len(counted) == result.coverage.paired_hours == trial.trial_run.paired_plan_hours
    expected = Decimal(0)
    planned = Decimal(0)
    for start, value in counted.items():
        local = start.astimezone(MARKET_ZONE)
        error = 6 if local.day == 1 else 1 + (local.day - 1) % 3
        assert value == energies(error).get(local.hour, 0)
        expected += abs(energies(error).get(local.hour, 0) - energies().get(local.hour, 0))
        planned += abs(energies(4).get(local.hour, 0) - energies().get(local.hour, 0))
    assert period.errors.ours == expected
    assert period.errors.plan == planned
    assert period.mean_error.quantize(Decimal("0.001")) == result.forecast_mae_mwh
    assert period.mean_plan_error.quantize(Decimal("0.001")) == result.kgup_mae_mwh
    assert Decimal(proof["metrics"]["forecast_mae_mwh"]) == trial.trial_run.paired_forecast_mae_mwh
    assert Decimal(proof["metrics"]["kgup_mae_mwh"]) == trial.trial_run.kgup_mae_mwh
    assert trial.costs.delta_tl == result.costs.delta_tl
    assert proof["costs"]["forecast_minus_plan_tl"] == str(result.costs.delta_tl)
    for table in (bytes(frozen.table), trial_pack_workbook(trial), evidence_pack_workbook(result)):
        hours = openpyxl.load_workbook(io.BytesIO(table))["Saatler"]
        headers = [cell.value for cell in hours[1]]
        assert headers[2:4] == ["KGÜP (MWh)", "KGÜP tahmini (MWh)"]
        assert "Tahminin zamanı" not in headers
        assert hours.max_row == len(counted) + 1
        for at, _, _, energy, *_ in hours.iter_rows(min_row=2, values_only=True):
            assert isinstance(at, datetime)
            assert counted[at.replace(tzinfo=MARKET_ZONE)] == energy


@pytest.mark.django_db(transaction=True)
def test_clean_settled_internal_st1_plant_generates_consistent_evidence_html_json_xlsx(
    series_reads: SeriesReads,
) -> None:
    plant_fixture = _setup_clean_october_plant(series_reads, is_internal=True)
    plant_fixture.issue(OCTOBER, energies(6), clock=time(15, 29))
    plant_fixture.issue(OCTOBER, energies(), clock=time(15, 30))
    _, admin = verified_admin()
    plant = plant_fixture.read.plant
    scope = PackScope(
        tenant_id=plant.region.tenant_id, plant_id=plant.pk, region_id=plant.region_id
    )

    result = build_evidence_pack(
        Platform(admin),
        scope,
        EvidenceRequest(month="2026-10"),
        now=REVIEW_NOW,
    )
    assert isinstance(result, EvidencePack)
    assert result.is_internal is True
    assert result.provenance.meter_status == MeterStatus.SETTLEMENT_RECHECKED
    assert result.provenance.rechecked_after_review is True
    assert result.coverage.paired_days == 31
    assert result.coverage.paired_hours >= 200
    assert result.forecast_mae_mwh < result.kgup_mae_mwh
    assert len(result.strongest_days) == 3
    assert len(result.worst_days) == 3
    assert len(result.worst_hours) == 3
    assert result.costs.eligible is True
    assert result.costs.priced_hours == result.coverage.paired_hours
    assert result.costs.delta_tl is not None
    assert result.costs.delta_tl < 0

    payload = evidence_pack_payload(result)
    assert payload["schema_version"] == 2
    assert payload["status"] == "ready"
    assert payload["metrics"]["forecast_mae_mwh"] == str(result.forecast_mae_mwh)
    assert payload["review"]["cutoff_caveat"] == FORECAST_NOTE
    assert payload["costs"]["caveat"] == ERROR_COST_CAVEAT

    html = html_lib.unescape(render_evidence_html(result))
    assert FORECAST_NOTE in html
    assert ERROR_COST_CAVEAT in html
    assert "KGÜP'e göre en iyi 3 gün" in html
    assert "Tahmin hatasının en yüksek olduğu 3 gün" in html
    assert "Tahmin hatasının en yüksek olduğu 3 saat" in html
    assert "Nihai bildirim tarihinden sonra okunan UEVM" in html

    wb_bytes = evidence_pack_workbook(result)
    assert evidence_pack_filename(result).endswith(".xlsx")
    wb = openpyxl.load_workbook(io.BytesIO(wb_bytes))
    assert wb.sheetnames == ["Özet", "Saatler"]
    summary = {row[0]: row[1] for row in wb["Özet"].iter_rows(min_row=2, values_only=True)}
    assert (
        summary["Hata"]
        == "Saatlik üretim ile KGÜP tahmini veya KGÜP arasındaki farkın mutlak değeri"
    )
    assert (
        Decimal(str(summary["Ortalama saatlik hata, KGÜP tahmini (MWh)"])).quantize(
            Decimal("0.001")
        )
        == result.forecast_mae_mwh
    )

    _check_common_hours(result, admin, plant, scope)

    # With explicit final confirmation reference, status upgrades to FINAL_CONFIRMED.
    confirmed = build_evidence_pack(
        Platform(admin),
        scope,
        EvidenceRequest(month="2026-10", final_confirmation_ref="PYS-2026-10-OK"),
        now=REVIEW_NOW,
    )
    assert isinstance(confirmed, EvidencePack)
    assert confirmed.provenance.meter_status == MeterStatus.FINAL_CONFIRMED
    assert confirmed.provenance.final_confirmation_ref == "PYS-2026-10-OK"


@pytest.mark.django_db(transaction=True)
def test_evidence_pack_refuses_provisional_unrechecked_clock_shift_stops_replays_and_zeros(
    series_reads: SeriesReads,
) -> None:
    _, admin = verified_admin()
    plant_fixture = _setup_clean_october_plant(
        series_reads, settled=False, rechecked=False, with_prices=False
    )
    plant = plant_fixture.read.plant
    scope = PackScope(tenant_id=plant.region.tenant_id, plant_id=plant.pk)

    # 1) Provisional-only refused by default.
    refused_prov = build_evidence_pack(
        Platform(admin), scope, EvidenceRequest(month="2026-10"), now=REVIEW_NOW
    )
    assert isinstance(refused_prov, PackRefused)
    assert PackRefusalCode.PROVISIONAL_ONLY in {r.code for r in refused_prov.refusals}
    ref_json = refusal_payload(refused_prov)
    assert ref_json["status"] == "refused"

    # Explicit opt-in allow_provisional succeeds and labels REALTIME_PROVISIONAL.
    allowed_prov = build_evidence_pack(
        Platform(admin),
        scope,
        EvidenceRequest(month="2026-10", allow_provisional=True),
        now=REVIEW_NOW,
    )
    assert isinstance(allowed_prov, EvidencePack)
    assert allowed_prov.provenance.meter_status == MeterStatus.REALTIME_PROVISIONAL
    assert "Gerçek zamanlı üretim · Geçici" in render_evidence_html(allowed_prov)

    # 2) Add settlement readings WITHOUT recheck after review_on -> SETTLEMENT_UNVERIFIED.
    for day in DAYS:
        plant_fixture.measure(day, energies(), kind="settlement_injection")
    refused_unverified = build_evidence_pack(
        Platform(admin), scope, EvidenceRequest(month="2026-10"), now=REVIEW_NOW
    )
    assert isinstance(refused_unverified, PackRefused)
    assert PackRefusalCode.SETTLEMENT_UNVERIFIED in {r.code for r in refused_unverified.refusals}

    # Add receipt after review_on -> now passes; next test undeclared StopDecision (PRICE).
    record_settlement_receipt(
        plant_fixture,
        OCTOBER,
        DAYS[-1],
        acquired_at=datetime(2026, 11, 17, 9, 0, tzinfo=MARKET_ZONE).astimezone(UTC),
    )
    stop_start = datetime.combine(date(2026, 10, 10), time(10), MARKET_ZONE).astimezone(UTC)
    StopDecision.objects.create(
        plant=plant,
        starts_at=stop_start,
        ends_at=stop_start + timedelta(hours=3),
        still_standing=False,
        verdict=StopVerdict.PRICE,
        engine_version=1,
        evidence={"proven": [stop_start.isoformat()]},
        decided_at=REVIEW_NOW - timedelta(days=5),
    )
    refused_stop = build_evidence_pack(
        Platform(admin), scope, EvidenceRequest(month="2026-10"), now=REVIEW_NOW
    )
    assert isinstance(refused_stop, PackRefused)
    assert PackRefusalCode.UNDECLARED_STOP in {r.code for r in refused_stop.refusals}

    # Clean up StopDecision and add declared stop covering >2% of period -> DECLARED_STOPS.
    StopDecision.objects.filter(plant=plant).delete()
    record_incident(
        plant_fixture.read.system,
        plant,
        datetime.combine(date(2026, 10, 5), time(7), MARKET_ZONE).astimezone(UTC),
        datetime.combine(date(2026, 10, 7), time(19), MARKET_ZONE).astimezone(UTC),
    )
    refused_declared = build_evidence_pack(
        Platform(admin), scope, EvidenceRequest(month="2026-10"), now=REVIEW_NOW
    )
    assert isinstance(refused_declared, PackRefused)
    assert PackRefusalCode.DECLARED_STOPS in {r.code for r in refused_declared.refusals}


@pytest.mark.parametrize("day", [DAYS[3], DAYS[0] - timedelta(days=1)], ids=["in it", "before it"])
@pytest.mark.django_db(transaction=True)
def test_no_pack_of_a_plant_with_a_deleted_day(series_reads: SeriesReads, day: date) -> None:
    _, admin = verified_admin()
    october = _setup_clean_october_plant(series_reads)
    if day not in DAYS:
        october.issue(day, energies())
    plant = october.read.plant
    scope = PackScope(tenant_id=plant.region.tenant_id, plant_id=plant.pk)
    month = EvidenceRequest(month="2026-10")
    trial = TrialRequest(annual_price_tl=Decimal(84000), month="2026-10")
    assert isinstance(
        build_evidence_pack(Platform(admin), scope, month, now=REVIEW_NOW), EvidencePack
    )
    assert isinstance(build_trial_pack(Platform(admin), scope, trial, now=REVIEW_NOW), TrialPack)

    remove_live(plant, day, day, by=admin, now=REVIEW_NOW)

    for refused in (
        build_evidence_pack(Platform(admin), scope, month, now=REVIEW_NOW),
        build_trial_pack(Platform(admin), scope, trial, now=REVIEW_NOW),
    ):
        assert isinstance(refused, PackRefused)
        assert [(item.code, item.message) for item in refused.refusals] == [
            ("DELETED_DAYS", "Bu santralin son 12 ayda tahmini silinen günleri var.")
        ]


@pytest.mark.django_db(transaction=True)
def test_evidence_pack_refuses_clock_shift_replay_only_zero_run_and_unsupported_plant(
    series_reads: SeriesReads,
) -> None:
    _, admin = verified_admin()
    plant_fixture = planned_plant(series_reads)
    plant = plant_fixture.read.plant
    scope = PackScope(tenant_id=plant.region.tenant_id, plant_id=plant.pk)

    # Shift output by +1h AND use only replays -> CLOCK_SHIFT & NO_LIVE_FORECAST.
    shifted = {hour + 1: val for hour, val in energies().items() if hour + 1 < 24}
    for day in DAYS:
        plant_fixture.recalculate(day, energies(1))
        plant_fixture.measure(day, shifted, kind="settlement_injection")
    record_settlement_receipt(
        plant_fixture,
        OCTOBER,
        DAYS[-1],
        acquired_at=datetime(2026, 11, 17, 9, 0, tzinfo=MARKET_ZONE).astimezone(UTC),
    )

    refused = build_evidence_pack(
        Platform(admin), scope, EvidenceRequest(month="2026-10"), now=REVIEW_NOW
    )
    assert isinstance(refused, PackRefused)
    codes = {r.code for r in refused.refusals}
    assert PackRefusalCode.CLOCK_SHIFT in codes
    assert PackRefusalCode.NO_LIVE_FORECAST in codes

    # Test invalid period & unknown holiday calendar refusals.
    bad_period = build_evidence_pack(
        Platform(admin), scope, EvidenceRequest(month="bad"), now=REVIEW_NOW
    )
    assert isinstance(bad_period, PackRefused)
    assert bad_period.refusals[0].code == PackRefusalCode.INVALID_PERIOD

    both_period = build_evidence_pack(
        Platform(admin),
        scope,
        EvidenceRequest(month="2026-10", first_day=OCTOBER, last_day=DAYS[-1]),
        now=REVIEW_NOW,
    )
    assert isinstance(both_period, PackRefused)
    assert both_period.refusals[0].code == PackRefusalCode.INVALID_PERIOD

    invalid_cal_month = build_evidence_pack(
        Platform(admin), scope, EvidenceRequest(month="2026-13"), now=REVIEW_NOW
    )
    assert isinstance(invalid_cal_month, PackRefused)
    assert invalid_cal_month.refusals[0].code == PackRefusalCode.INVALID_PERIOD

    half_range = build_evidence_pack(
        Platform(admin), scope, EvidenceRequest(first_day=OCTOBER), now=REVIEW_NOW
    )
    assert isinstance(half_range, PackRefused)
    assert half_range.refusals[0].code == PackRefusalCode.INVALID_PERIOD

    future_cal = build_evidence_pack(
        Platform(admin),
        scope,
        EvidenceRequest(first_day=date(2027, 12, 1), last_day=date(2027, 12, 31)),
        now=datetime(2028, 2, 1, 10, 0, tzinfo=MARKET_ZONE).astimezone(UTC),
    )
    assert isinstance(future_cal, PackRefused)
    assert future_cal.refusals[0].code == PackRefusalCode.HOLIDAY_CALENDAR_UNKNOWN

    # Unsupported plant (storage present) -> UNSUPPORTED_PLANT.
    _, existing_rows = plant_capacity(plant)
    record_capacity(
        plant,
        [
            replace(
                existing_rows[0],
                storage=StorageSpec(present=True, power_mw=2.0, energy_mwh=4.0),
                other_generation=OtherGenerationSpec(present=False),
            )
        ],
        actor=admin,
        origin=CapacityOrigin.PLATFORM,
        revision=99,
        recorded_at=REVIEW_NOW,
    )
    unsupported = build_evidence_pack(
        Platform(admin), scope, EvidenceRequest(month="2026-10"), now=REVIEW_NOW
    )
    assert isinstance(unsupported, PackRefused)
    assert PackRefusalCode.UNSUPPORTED_PLANT in {r.code for r in unsupported.refusals}


@pytest.mark.django_db(transaction=True)
def test_kgup_forecast_days_distinguishes_on_time_late_recalculated_and_missing(
    series_reads: SeriesReads,
) -> None:
    plant_fixture = planned_plant(series_reads)
    plant = plant_fixture.read.plant
    d_on_time = date(2026, 10, 1)
    d_late = date(2026, 10, 2)
    d_recalc = date(2026, 10, 3)
    d_missing = date(2026, 10, 4)

    plant_fixture.issue(d_on_time, energies(1), clock=time(15, 29))
    plant_fixture.issue(d_late, energies(1), clock=time(15, 30))
    plant_fixture.recalculate(d_recalc, energies(1))

    result = kgup_forecast_days(plant, d_on_time, d_missing, REVIEW_NOW)
    assert result[d_on_time].status == "live_on_time"
    assert bool(result[d_on_time].forecast)
    assert result[d_late].status == "live_late"
    assert result[d_late].forecast == {}
    assert result[d_recalc].status == "recalculated"
    assert result[d_recalc].has_recalculated is True
    assert result[d_missing].status == "missing"

    # Also exercise stored_satellite_light read-only helper.
    config = plant.current_configuration
    assert config is not None
    SatelliteLightDay.objects.create(
        latitude=Decimal(str(config.latitude)).quantize(Decimal("0.0001")),
        longitude=Decimal(str(config.longitude)).quantize(Decimal("0.0001")),
        utc_date=d_on_time,
        ghi_wm2={},
        cell_latitude=float(config.latitude),
        cell_longitude=float(config.longitude),
        request={},
        fetched_at=REVIEW_NOW,
    )
    sat = stored_satellite_light(
        float(config.latitude), float(config.longitude), d_on_time, d_on_time
    )
    assert len(sat) == 24


@pytest.mark.django_db(transaction=True)
def test_cfo_trial_pack_breakeven_settlement_protocol_and_formats(
    series_reads: SeriesReads,
) -> None:
    plant_fixture = _setup_clean_october_plant(series_reads, forecast_error=1)
    plant = plant_fixture.read.plant
    scope = PackScope(
        tenant_id=plant.region.tenant_id, plant_id=plant.pk, region_id=plant.region_id
    )
    workspace_admin = Member(plant_fixture.read.system.member)

    # Interim run (before review day 16 Nov 2026) with yield assumption.
    interim = build_trial_pack(
        workspace_admin,
        scope,
        TrialRequest(
            annual_price_tl=Decimal("120000.00"),
            month="2026-10",
            annual_yield_mwh_per_mw=Decimal("1800.00"),
            annual_yield_basis="ac",
            annual_yield_source="PVsyst 2026",
        ),
        now=INTERIM_NOW,
    )
    assert isinstance(interim, TrialPack)
    assert interim.is_review_day_reached is False
    assert interim.breakeven.energy_source == AnnualEnergySource.CAPACITY_YIELD
    assert interim.breakeven.breakeven_tl_per_mwh is not None
    assert interim.trial_run.expected_days == 31
    assert interim.trial_run.on_time_days == 31
    assert interim.trial_run.late_days == 0
    assert interim.trial_run.missed_days == 0
    assert interim.trial_run.worst_day is not None

    html_interim = html_lib.unescape(render_trial_html(interim))
    assert TRIAL_INTERIM_TITLE in html_interim
    assert NON_BINDING_PRICE_NOTE in html_interim
    assert FORECAST_NOTE in html_interim
    assert "31 / 31 gün" in html_interim
    assert "Geç kalan tahmin" not in html_interim
    assert "Kullanılabilir tahmin yok" not in html_interim
    assert "Model tahmini" not in html_interim

    late_and_missing = replace(interim.trial_run, on_time_days=28, late_days=2, missed_days=1)
    with_gaps = replace(interim, trial_run=late_and_missing)
    html_gaps = html_lib.unescape(render_trial_html(with_gaps))
    assert '<th scope="row">Geç kalan tahmin</th><td class="num">2 gün</td>' in html_gaps
    assert '<th scope="row">Kullanılabilir tahmin yok</th><td class="num">1 gün</td>' in html_gaps
    # After review day with annualized period + capacity override.
    review = build_trial_pack(
        workspace_admin,
        scope,
        TrialRequest(
            annual_price_tl=Decimal("84000.00"),
            first_day=OCTOBER,
            last_day=DAYS[-1],
            allow_annualized_period=True,
            capacity_ac_mw_override=Decimal("10.000"),
            capacity_dc_mw_override=Decimal("12.000"),
            capacity_source_note="Lisans belgesi",
        ),
        now=REVIEW_NOW,
    )
    assert isinstance(review, TrialPack)
    assert review.is_review_day_reached is True
    assert review.breakeven.energy_source == AnnualEnergySource.ANNUALIZED_MEASURED_PERIOD
    assert review.breakeven.capacity_source == "Lisans belgesi"

    html_review = html_lib.unescape(render_trial_html(review))
    assert TRIAL_REVIEW_TITLE in html_review
    # What the operator still has to do stands in the console, not in the firm's report.
    assert "Denemeyi kapatmak" not in html_review
    assert "31 günlük ortalama tüm yılı yansıtmayabilir" in html_review

    payload = trial_pack_payload(review)
    assert payload["kind"] == "trial"
    assert payload["review"]["is_review_day_reached"] is True
    assert payload["metrics"]["breakeven"]["annual_price_tl"] == "84000.00"

    wb_bytes = trial_pack_workbook(review)
    assert trial_pack_filename(review).endswith(".xlsx")
    wb = openpyxl.load_workbook(io.BytesIO(wb_bytes))
    assert wb.sheetnames == ["Özet", "Saatler"]

    def facts(content: bytes) -> dict[object, object]:
        sheet = openpyxl.load_workbook(io.BytesIO(content))["Özet"]
        return {row[0]: row[1] for row in sheet.iter_rows(min_row=2, values_only=True)}

    late, missed = "Geç (gün)", "Kullanılabilir tahmin yok (gün)"
    assert not {late, missed} & facts(wb_bytes).keys()
    gaps = facts(trial_pack_workbook(with_gaps))
    assert (gaps[late], gaps[missed]) == (2, 1)

    # Unknown annual energy omits breakeven honestly.
    unknown_energy = build_trial_pack(
        workspace_admin,
        scope,
        TrialRequest(annual_price_tl=Decimal("84000.00"), month="2026-10"),
        now=REVIEW_NOW,
    )
    assert isinstance(unknown_energy, TrialPack)
    assert unknown_energy.breakeven.energy_source == AnnualEnergySource.ANNUAL_ENERGY_UNKNOWN
    assert unknown_energy.breakeven.breakeven_tl_per_mwh is None
    assert ANNUAL_ENERGY_UNKNOWN_NOTE in render_trial_html(unknown_energy)

    # Invalid capacity override refused.
    with pytest.raises(DomainError):
        build_trial_pack(
            workspace_admin,
            scope,
            TrialRequest(
                annual_price_tl=Decimal("84000.00"),
                month="2026-10",
                capacity_ac_mw_override=Decimal("0"),
            ),
            now=REVIEW_NOW,
        )


@pytest.mark.django_db(transaction=True)
def test_strict_authorization_and_tenant_and_st1_isolation(
    series_reads: SeriesReads,
) -> None:
    plant_fixture = _setup_clean_october_plant(series_reads, is_internal=False)
    plant = plant_fixture.read.plant
    tenant_a = plant.region.tenant
    admin_a = plant_fixture.read.system.member
    scope_a = PackScope(tenant_id=tenant_a.pk, plant_id=plant.pk, region_id=plant.region_id)

    viewer_a = User.objects.create_user(username="viewer_a")
    Membership.objects.create(tenant=tenant_a, user=viewer_a, role=WorkspaceRole.VIEWER)

    other_system = make_system(label="other")
    other_admin = other_system.member

    _, super_admin = verified_admin()
    _, visit = operator_in_visit(tenant_a)
    from pyracast.accounts.authorization import Support, VisitAct

    support_access = Support(visit, VisitAct("GET", "trial-pack", None))

    # 1) Non-superadmin CANNOT build Evidence Pack (even workspace admin of same tenant).
    for denied_access in (Member(admin_a), Member(viewer_a), Member(other_admin), support_access):
        with pytest.raises(ForbiddenError) as exc:
            build_evidence_pack(
                denied_access, scope_a, EvidenceRequest(month="2026-10"), now=REVIEW_NOW
            )
        assert exc.value.code == ErrorCode.PLATFORM_ADMIN_REQUIRED

    # 2) Non-superuser passed inside Platform(...) is rejected by platform_actor.
    with pytest.raises(ForbiddenError):
        build_evidence_pack(
            Platform(admin_a), scope_a, EvidenceRequest(month="2026-10"), now=REVIEW_NOW
        )

    # 3) Workspace ADMIN of Tenant A gets ONLY Tenant A's trial pack.
    ok_trial = build_trial_pack(
        Member(admin_a),
        scope_a,
        TrialRequest(annual_price_tl=Decimal("50000.00"), month="2026-10"),
        now=REVIEW_NOW,
    )
    assert isinstance(ok_trial, TrialPack)

    # 4) Viewer of Tenant A, Admin of Tenant B, and Support visit are refused on Tenant A.
    for denied in (Member(viewer_a), Member(other_admin), support_access):
        with pytest.raises(ForbiddenError):
            build_trial_pack(
                denied,
                scope_a,
                TrialRequest(annual_price_tl=Decimal("50000.00"), month="2026-10"),
                now=REVIEW_NOW,
            )

    # 5) Cross-tenant plant_id / wrong region_id raises Http404.
    with pytest.raises(Http404):
        build_trial_pack(
            Platform(super_admin),
            PackScope(tenant_id=other_system.tenant.pk, plant_id=plant.pk),
            TrialRequest(annual_price_tl=Decimal("50000.00"), month="2026-10"),
            now=REVIEW_NOW,
        )

    # 6) Internal ST1 workspace is strictly off-limits to non-Platform (even if member is ADMIN!).
    tenant_a.is_internal = True
    tenant_a.save(update_fields=("is_internal",))
    with pytest.raises(ForbiddenError):
        build_trial_pack(
            Member(admin_a),
            scope_a,
            TrialRequest(annual_price_tl=Decimal("50000.00"), month="2026-10"),
            now=REVIEW_NOW,
        )
    # Super-admin CAN still build both packs for internal ST1 plant.
    assert isinstance(
        build_trial_pack(
            Platform(super_admin),
            scope_a,
            TrialRequest(annual_price_tl=Decimal("50000.00"), month="2026-10"),
            now=REVIEW_NOW,
        ),
        TrialPack,
    )
    assert isinstance(
        build_evidence_pack(
            Platform(super_admin),
            scope_a,
            EvidenceRequest(month="2026-10"),
            now=REVIEW_NOW,
        ),
        EvidencePack,
    )

    # 7) No public endpoint exposes internal ST1 plants or packs.
    anon = Client()
    assert anon.get("/api/evidence-pack/").status_code == 404
    assert (
        anon.get(f"/admin/workspaces/{tenant_a.pk}/plants/{plant.pk}/evidence-pack/").status_code
        == 302
    )
    member_client = Client()
    member_client.force_login(admin_a)
    assert (
        member_client.get(
            f"/admin/workspaces/{tenant_a.pk}/plants/{plant.pk}/evidence-pack/"
        ).status_code
        == 302
    )


@pytest.mark.django_db(transaction=True)
def test_console_views_and_management_command_end_to_end(
    series_reads: SeriesReads,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    plant_fixture = _setup_clean_october_plant(series_reads, is_internal=True)
    plant = plant_fixture.read.plant
    tenant = plant.region.tenant
    client, super_admin = verified_admin()
    passkey = Authenticator.objects.create(user=super_admin, type="webauthn", data={})
    with_proof(
        client, super_admin, "mfa", age=0, reauthenticated=True, type="webauthn", id=passkey.pk
    )
    monkeypatch.setattr("pyracast.outreach.sales_packs.timezone.now", lambda: REVIEW_NOW)

    ev_url = reverse("admin:workspace_plant_evidence_pack", args=(tenant.pk, plant.pk))
    tr_url = reverse("admin:workspace_plant_trial_pack", args=(tenant.pk, plant.pk))

    # GET renders console forms.
    assert client.get(ev_url).status_code == 200
    assert client.get(tr_url).status_code == 200

    # POST invalid form returns 400.
    assert (
        client.post(tr_url, {"annual_price_tl": "-5", "output_format": "html"}).status_code == 400
    )
    assert client.post(ev_url, {"output_format": "invalid"}).status_code == 400

    # POST evidence in HTML, JSON, XLSX -> 200 + private, no-store.
    for fmt, ctype in (
        ("html", "text/html"),
        ("json", "application/json"),
        ("xlsx", "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"),
    ):
        resp = client.post(ev_url, {"month": "2026-10", "output_format": fmt})
        assert resp.status_code == 200
        assert "private" in resp["Cache-Control"]
        assert "no-store" in resp["Cache-Control"]
        assert resp["Content-Type"].startswith(ctype)
        if fmt == "html":
            body = resp.content.decode()
            assert 'class="brand-mark"' in body
            assert 'aria-hidden="true"' in body
            assert "Georgia" not in body

    # POST trial in HTML, JSON, XLSX -> 200.
    for fmt in ("html", "json", "xlsx"):
        resp = client.post(
            tr_url,
            {
                "annual_price_tl": "120000.00",
                "month": "2026-10",
                "annual_yield_mwh_per_mw": "1500.00",
                "annual_yield_basis": "dc",
                "annual_yield_source": "PVsyst",
                "output_format": fmt,
            },
        )
        assert resp.status_code == 200
        assert "private" in resp["Cache-Control"]
        assert "no-store" in resp["Cache-Control"]

    # Refusal via console returns HTTP 422 (HTML & JSON) and never leaks pack output.
    ref_html = client.post(ev_url, {"month": "2026-13", "output_format": "html"})
    assert ref_html.status_code == 422
    assert "INVALID_PERIOD" in ref_html.content.decode("utf-8")

    ref_json = client.post(ev_url, {"month": "2026-13", "output_format": "json"})
    assert ref_json.status_code == 422
    assert json.loads(ref_json.content)["status"] == "refused"

    # OperationalError -> 503 on console views.
    with patch(
        "pyracast.outreach.sales_packs.read_period_snapshot",
        side_effect=OperationalError("statement timeout"),
    ):
        assert client.post(ev_url, {"month": "2026-10", "output_format": "html"}).status_code == 503
        assert (
            client.post(
                tr_url,
                {"annual_price_tl": "120000.00", "month": "2026-10", "output_format": "html"},
            ).status_code
            == 503
        )

    # Management command: evidence + trial (json stdout, html file, xlsx file).
    out = io.StringIO()
    call_command(
        "sales_pack",
        "evidence",
        "--username",
        super_admin.username,
        "--tenant-id",
        str(tenant.pk),
        "--plant-id",
        str(plant.pk),
        "--month",
        "2026-10",
        "--format",
        "json",
        stdout=out,
    )
    assert json.loads(out.getvalue())["status"] == "ready"

    ev_html_path = tmp_path / "evidence.html"
    call_command(
        "sales_pack",
        "evidence",
        "--username",
        super_admin.username,
        "--tenant-id",
        str(tenant.pk),
        "--plant-id",
        str(plant.pk),
        "--month",
        "2026-10",
        "--format",
        "html",
        "--output",
        str(ev_html_path),
        stdout=io.StringIO(),
    )
    assert "Santralinizde tahmin hatası" in ev_html_path.read_text(encoding="utf-8")

    ev_xlsx_path = tmp_path / "evidence.xlsx"
    call_command(
        "sales_pack",
        "evidence",
        "--username",
        super_admin.username,
        "--tenant-id",
        str(tenant.pk),
        "--plant-id",
        str(plant.pk),
        "--month",
        "2026-10",
        "--format",
        "xlsx",
        "--output",
        str(ev_xlsx_path),
        stdout=io.StringIO(),
    )
    assert ev_xlsx_path.exists()

    tr_xlsx_path = tmp_path / "trial.xlsx"
    call_command(
        "sales_pack",
        "trial",
        "--username",
        super_admin.username,
        "--tenant-id",
        str(tenant.pk),
        "--plant-id",
        str(plant.pk),
        "--month",
        "2026-10",
        "--annual-price-tl",
        "120000.00",
        "--capacity-ac-mw",
        "10.0",
        "--capacity-dc-mw",
        "12.0",
        "--annual-yield-mwh-per-mw",
        "1500",
        "--annual-yield-basis",
        "dc",
        "--annual-yield-source",
        "PVsyst",
        "--format",
        "xlsx",
        "--output",
        str(tr_xlsx_path),
        stdout=io.StringIO(),
    )
    assert tr_xlsx_path.exists()

    # Refusal via CLI exits with CommandError, emits JSON to stderr, and NEVER creates output file.
    refused_out = tmp_path / "should-not-exist.html"
    err = io.StringIO()
    with pytest.raises(CommandError):
        call_command(
            "sales_pack",
            "evidence",
            "--username",
            super_admin.username,
            "--tenant-id",
            str(tenant.pk),
            "--plant-id",
            str(plant.pk),
            "--month",
            "2026-13",
            "--format",
            "html",
            "--output",
            str(refused_out),
            stderr=err,
        )
    assert not refused_out.exists()
    assert json.loads(err.getvalue())["status"] == "refused"

    # CLI validation errors: xlsx without --output, invalid decimal, missing plant.
    with pytest.raises(CommandError):
        call_command(
            "sales_pack",
            "evidence",
            "--username",
            super_admin.username,
            "--tenant-id",
            str(tenant.pk),
            "--plant-id",
            str(plant.pk),
            "--format",
            "xlsx",
        )
    with pytest.raises(CommandError):
        call_command(
            "sales_pack",
            "trial",
            "--username",
            super_admin.username,
            "--tenant-id",
            str(tenant.pk),
            "--plant-id",
            str(plant.pk),
            "--annual-price-tl",
            "not-a-number",
        )
    with pytest.raises(CommandError):
        call_command(
            "sales_pack",
            "evidence",
            "--username",
            super_admin.username,
            "--tenant-id",
            str(tenant.pk),
            "--plant-id",
            "999999",
        )


def test_remaining_pure_branches_for_costs_metrics_render_and_workbook() -> None:
    from pyracast.outreach.pack_evidence import _effective_ac_mw, _left_out_reason, _power_out
    from pyracast.outreach.pack_types import (
        BreakevenSummary,
        CostScenarioTotals,
        CostSummary,
        CoverageSummary,
        DayRankingRow,
        HourRankingRow,
        ProvenanceSummary,
        TrialRunSummary,
    )
    from pyracast.plants.capacity import Row
    from pyracast.plants.models import LicenceKind, SchemeKind, SellerKind
    from pyracast.plants.regime import RegimeRow

    day1 = date(2026, 11, 1)
    day2 = date(2026, 11, 2)
    h1 = _make_hour(day1, 9, actual="10", forecast="11", plan="13")

    # pack_costs: unlicensed regime -> ineligible; YEKDEM + final rule -> eligible + fixed support.
    unlicensed = (
        RegimeRow(
            entry=1,
            first_day=date(2026, 1, 1),
            licence_kind=LicenceKind.UNLICENSED,
            seller=SellerKind.SELF,
            seller_other=None,
            scheme=SchemeKind.MARKET,
            scheme_ends_on=None,
        ),
    )
    assert (
        evaluate_paired_costs(
            [h1],
            timezone_name=MARKET_ZONE.key,
            first_day=day1,
            last_day=day1,
            regime_rows=unlicensed,
            capacity_rows=(),
            prices={},
        ).eligible
        is False
    )

    yekdem = (
        RegimeRow(
            entry=1,
            first_day=date(2026, 1, 1),
            licence_kind=LicenceKind.LICENSED,
            seller=SellerKind.SELF,
            seller_other=None,
            scheme=SchemeKind.YEKDEM,
            scheme_ends_on=date(2026, 12, 31),
        ),
    )
    final_rule = UsedRule(
        code="kupst.tolerance.licensed",
        title="Tolerance",
        unit="ratio",
        value=Decimal("0.08"),
        first_day=date(2026, 1, 1),
        decision_id=1,
        decision_title="Decision",
        article="1",
        gazette_url="https://example.invalid",
        is_final=True,
    )
    non_final_other = UsedRule(
        code="kupst.priceFloor",
        title="Floor",
        unit="tl",
        value=Decimal("750"),
        first_day=date(2026, 1, 1),
        decision_id=2,
        decision_title="Decision 2",
        article="2",
        gazette_url="https://example.invalid",
        is_final=False,
    )
    rates = ErrorCostDayRates(
        quarter_hour=False,
        formula="stepped",
        imbalance_terms={Direction.SHORT: STEPPED_SHORT},
        deviation_terms=DEV_2026,
        many_faults_threshold=30,
        many_faults_coefficient=Decimal("0.08"),
        used_rules=(final_rule, non_final_other),
    )
    cost_yek = evaluate_paired_costs(
        [h1],
        timezone_name=MARKET_ZONE.key,
        first_day=day1,
        last_day=day1,
        regime_rows=yekdem,
        capacity_rows=(),
        prices={h1.start: MarketHourPrice(Decimal("2000"), Decimal("2500"), Direction.SHORT)},
        rates_on=lambda _d: rates,
    )
    assert cost_yek.has_fixed_support is True
    assert cost_yek.any_rate_not_final is True

    # pack_metrics: day with 0 matched hours & day with 50% (<80%) skipped by _daily_rows.
    mixed_days = [
        _make_hour(day1, 9, actual=None, forecast=None, plan=None, left_out_reason="no_production"),
        _make_hour(day2, 9, actual="10", forecast="11", plan="12"),
        _make_hour(
            day2, 10, actual=None, forecast="11", plan="12", left_out_reason="no_production"
        ),
    ]
    strongest_m, worst_m, worst_hours_m = rank_days_and_hours(mixed_days)
    assert (strongest_m, worst_m) == ((), ())
    assert len(worst_hours_m) == 1

    # pack_evidence pure helpers: _effective_ac_mw, _power_out, _left_out_reason.
    empty_cap = Row(entry=1, first_day=day1, dc_capacity_mw=10.0, export_limit_mw=None)
    assert _effective_ac_mw(empty_cap) == Decimal(0)
    assert _power_out(day1, (), (), limited=True) is not None
    assert (
        _left_out_reason(
            actual=Decimal("0"),
            false_zero=True,
            provisional_only_disallowed=False,
            plan=Decimal("1"),
            forecast_origin=ForecastOrigin.LIVE_ON_TIME,
            forecast=Decimal("1"),
            require_plan=True,
        )
        == "wrong_reading"
    )
    assert (
        _left_out_reason(
            actual=Decimal("1"),
            false_zero=False,
            provisional_only_disallowed=False,
            plan=None,
            forecast_origin=ForecastOrigin.LIVE_ON_TIME,
            forecast=Decimal("1"),
            require_plan=True,
        )
        == "no_plan"
    )
    assert (
        _left_out_reason(
            actual=Decimal("1"),
            false_zero=False,
            provisional_only_disallowed=False,
            plan=Decimal("1"),
            forecast_origin=ForecastOrigin.LIVE_LATE,
            forecast=None,
            require_plan=True,
        )
        == "late_forecast"
    )
    assert (
        _left_out_reason(
            actual=Decimal("1"),
            false_zero=False,
            provisional_only_disallowed=False,
            plan=Decimal("1"),
            forecast_origin=ForecastOrigin.RECALCULATED,
            forecast=None,
            require_plan=True,
        )
        == "recalculated_forecast"
    )
    assert (
        _left_out_reason(
            actual=Decimal("1"),
            false_zero=False,
            provisional_only_disallowed=False,
            plan=Decimal("1"),
            forecast_origin=ForecastOrigin.MISSING,
            forecast=None,
            require_plan=True,
        )
        == "no_forecast"
    )

    # pack_render & pack_workbook: non-final rates, late/recalc/missing notes, DC yield HTML.
    start = datetime(2026, 11, 1, 7, tzinfo=UTC)
    cal = SettlementCalendar(day1, date(2026, 12, 11), date(2026, 12, 15), date(2026, 12, 16))
    ev_pack = EvidencePack(
        tenant_id=1,
        workspace_name="W",
        region_id=1,
        plant_id=1,
        plant_name="P",
        is_internal=False,
        first_day=day1,
        last_day=day2,
        generated_at=REVIEW_NOW,
        settlement=cal,
        provenance=ProvenanceSummary(
            meter_status=MeterStatus.SETTLEMENT_RECHECKED,
            meter_last_read_at=None,
            rechecked_after_review=True,
            final_confirmation_ref=None,
            live_on_time_days=1,
            live_late_days=1,
            recalculated_days=1,
            missing_forecast_days=1,
        ),
        coverage=CoverageSummary(2, 2, 1, 1, Decimal("50.0"), 1, Decimal("50.0"), {}),
        forecast_mae_mwh=Decimal("1.000"),
        kgup_mae_mwh=Decimal("2.000"),
        mae_lead_mwh=Decimal("1.000"),
        verdict_code="closer",
        costs=CostSummary(
            eligible=True,
            priced_hours=1,
            total_paired_hours=2,
            unpriced_by_reason={"missing_price": 1},
            forecast=CostScenarioTotals(
                Decimal("10.00"), Decimal("5.00"), Decimal("15.00"), imbalance_open=True
            ),
            plan=CostScenarioTotals(Decimal("20.00"), Decimal("10.00"), Decimal("30.00")),
            delta_tl=Decimal("-15.00"),
            any_rate_not_final=True,
            quarter_hour_unsupported=False,
            has_fixed_support=False,
        ),
        strongest_days=(
            DayRankingRow(
                day1,
                1,
                Decimal("10"),
                Decimal("2"),
                Decimal("1"),
                Decimal("1"),
                Decimal("2"),
                Decimal("1"),
            ),
        ),
        worst_days=(
            DayRankingRow(
                day1,
                1,
                Decimal("10"),
                Decimal("2"),
                Decimal("1"),
                Decimal("1"),
                Decimal("2"),
                Decimal("1"),
            ),
        ),
        worst_hours=(
            HourRankingRow(
                day1, start, Decimal("10"), Decimal("12"), Decimal("11"), Decimal("2"), Decimal("1")
            ),
        ),
        hours=(
            _make_hour(day1, 9, power_out_mwp="2.500", declared_stop=True),
            _make_hour(
                day1,
                10,
                power_out_unknown=True,
                declared_stop=True,
                forecast=None,
                origin=ForecastOrigin.MISSING,
                left_out_reason="no_forecast",
            ),
        ),
    )
    ev_html = render_evidence_html(ev_pack)
    assert "1 gün için model tahmini var." in ev_html
    assert "Bu tahminleri hata hesabına katmadık." in ev_html
    assert "Modelimiz o gün çalışsaydı ne tahmin ederdi?" in ev_html
    assert "15:30" in ev_html
    assert "09.00" not in ev_html
    assert "kullanılabilir KGÜP tahmini yok" in ev_html
    ev_wb = openpyxl.load_workbook(io.BytesIO(evidence_pack_workbook(ev_pack)))
    ev_summary = {row[0]: row[1] for row in ev_wb["Özet"].iter_rows(min_row=2, values_only=True)}
    assert ev_summary["Piyasa oranları"] == "Henüz kesinleşmedi"
    # An amount of an open hour carries the word; the closed plan amount does not.
    assert ev_summary["Dengesizlik, KGÜP tahmini (TL, kesinleşmedi)"] == 10
    assert ev_summary["Dengesizlik, KGÜP (TL)"] == 20
    assert ev_summary["Model tahmini olan gün sayısı"] == 1

    tr_pack = TrialPack(
        tenant_id=1,
        workspace_name="W",
        region_id=1,
        plant_id=1,
        plant_name="P",
        is_internal=False,
        first_day=day1,
        last_day=day2,
        generated_at=REVIEW_NOW,
        settlement=cal,
        is_review_day_reached=True,
        provenance=ev_pack.provenance,
        breakeven=BreakevenSummary(
            annual_price_tl=Decimal("120000.00"),
            vat_included=False,
            capacity_ac_mw=Decimal("10"),
            capacity_dc_mw=Decimal("12"),
            capacity_source="Kayit",
            energy_source=AnnualEnergySource.CAPACITY_YIELD,
            annual_energy_mwh=Decimal("18000"),
            breakeven_tl_per_mwh=Decimal("6.67"),
            energy_period_label=None,
            measured_days=None,
            yield_mwh_per_mw=Decimal("1500"),
            yield_basis="dc",
            yield_source="PVsyst",
        ),
        trial_run=TrialRunSummary(
            2,
            1,
            1,
            0,
            1,
            1,
            1,
            1,
            2,
            Decimal("50.0"),
            Decimal("1.000"),
            1,
            Decimal("1.000"),
            Decimal("2.000"),
            None,
        ),
        costs=ev_pack.costs,
        hours=ev_pack.hours,
    )
    tr_html = render_trial_html(tr_pack)
    assert "MWp panel gücü" in tr_html
    assert "1 gün için model tahmini var." not in tr_html
    assert "Model tahminlerini hata hesabına katmadık." in tr_html
    assert "Modelimiz o gün çalışsaydı ne tahmin ederdi?" in tr_html
    partial = replace(
        tr_pack,
        hours=(
            _make_hour(day1, 9, actual="10", forecast="10", plan=None),
            _make_hour(day1, 10, actual="10", forecast="13", plan="12"),
        ),
        trial_run=replace(
            tr_pack.trial_run,
            paired_hours=2,
            forecast_mae_mwh=Decimal("1.500"),
            paired_forecast_mae_mwh=Decimal("3.000"),
        ),
    )
    sheet = openpyxl.load_workbook(io.BytesIO(trial_pack_workbook(partial)))["Özet"]
    facts = {key: value for key, value in sheet.iter_rows(min_row=2, values_only=True)}
    assert facts["Ortalama saatlik hata, KGÜP tahmini (MWh)"] == 1.5
    assert facts["KGÜP ile karşılaştırılan saat"] == 1
    assert facts["Aynı saatlerde ortalama hata, KGÜP tahmini (MWh)"] == 3
    assert facts["Aynı saatlerde ortalama hata, KGÜP (MWh)"] == 2


@pytest.mark.django_db(transaction=True)
def test_edge_cases_for_evidence_trial_clock_12m_settled_and_kgup_reads(
    series_reads: SeriesReads,
) -> None:
    from pyracast.incidents.evidence import IncidentEvidence
    from pyracast.incidents.models import OutageEffect
    from pyracast.outreach.pack_evidence import (
        _check_clock,
        _last_12_settled_energy,
        _settlement_receipt_read,
        _undeclared_stops_count,
        plant_supported_for_packs,
    )
    from pyracast.plants.models import (
        LicenceKind,
        MethodIssue,
        PlantRegime,
        PlantRegimeRow,
        RegimeOrigin,
        SellerKind,
    )
    from pyracast.plants.production_import_clock import TimeShift

    _, admin = verified_admin()
    plant_fixture = _setup_clean_october_plant(
        series_reads, settled=True, rechecked=True, with_prices=False
    )
    plant = plant_fixture.read.plant
    config = plant.current_configuration
    assert config is not None
    scope = PackScope(tenant_id=plant.region.tenant_id, plant_id=plant.pk)

    # 1) Default settled month (EvidenceRequest() with no month/dates) resolves to October 2026!
    default_ev = build_evidence_pack(Platform(admin), scope, EvidenceRequest(), now=REVIEW_NOW)
    assert isinstance(default_ev, EvidencePack)
    assert default_ev.first_day == OCTOBER

    # 2) Trial pack refusals: INVALID_PERIOD, HOLIDAY_CALENDAR_UNKNOWN, UNSUPPORTED_PLANT.
    assert isinstance(
        build_trial_pack(
            Platform(admin),
            scope,
            TrialRequest(annual_price_tl=Decimal("50000"), month="bad"),
            now=REVIEW_NOW,
        ),
        PackRefused,
    )
    assert isinstance(
        build_trial_pack(
            Platform(admin),
            scope,
            TrialRequest(
                annual_price_tl=Decimal("50000"),
                first_day=date(2027, 12, 1),
                last_day=date(2027, 12, 31),
            ),
            now=datetime(2028, 2, 1, 10, 0, tzinfo=MARKET_ZONE).astimezone(UTC),
        ),
        PackRefused,
    )

    # 3) _check_clock edge branches (empty readings, missing cap, shift=None, >=45m shift).
    assert _check_clock(config, [OCTOBER], [], {}, ()) == (False, False)
    sample_prod = {
        datetime.combine(OCTOBER, time(10), MARKET_ZONE).astimezone(UTC): 25.0,
    }
    assert _check_clock(config, [OCTOBER], [], sample_prod, ()) == (False, False)
    _, cap_rows = plant_capacity(plant)
    with patch("pyracast.outreach.pack_evidence.time_shift", return_value=None):
        assert _check_clock(config, [OCTOBER], [], sample_prod, cap_rows) == (False, False)
    with patch(
        "pyracast.outreach.pack_evidence.time_shift",
        return_value=TimeShift(minutes=60.0, refused=True),
    ):
        assert _check_clock(config, [OCTOBER], [], sample_prod, cap_rows) == (True, False)
    with patch("pyracast.outreach.pack_evidence.stands_an_hour_off", return_value=True):
        assert _check_clock(config, [OCTOBER], [], sample_prod, cap_rows) == (True, False)

    # 4) _undeclared_stops_count skips stops outside span and stops explained by whole-plant outage.
    outside_start = datetime.combine(date(2026, 9, 1), time(10), MARKET_ZONE).astimezone(UTC)
    StopDecision.objects.create(
        plant=plant,
        starts_at=datetime.combine(date(2026, 10, 1), time(9), MARKET_ZONE).astimezone(UTC),
        ends_at=datetime.combine(date(2026, 10, 1), time(12), MARKET_ZONE).astimezone(UTC),
        still_standing=False,
        verdict=StopVerdict.PRICE,
        engine_version=1,
        evidence={"proven": [outside_start.isoformat()]},
        decided_at=REVIEW_NOW - timedelta(days=5),
    )
    assert (
        _undeclared_stops_count(plant.pk, OCTOBER, DAYS[-1], REVIEW_NOW, config.measurement_basis)
        == 0
    )
    # Proven stop inside span explained by a recorded whole-plant outage is not undeclared.
    explained_start = datetime.combine(date(2026, 10, 12), time(10), MARKET_ZONE).astimezone(UTC)
    record_incident(
        plant_fixture.read.system,
        plant,
        explained_start,
        explained_start + timedelta(hours=2),
    )
    StopDecision.objects.create(
        plant=plant,
        starts_at=explained_start,
        ends_at=explained_start + timedelta(hours=2),
        still_standing=False,
        verdict=StopVerdict.PRICE,
        engine_version=1,
        evidence={"proven": [explained_start.isoformat()]},
        decided_at=REVIEW_NOW - timedelta(days=5),
    )
    assert (
        _undeclared_stops_count(plant.pk, OCTOBER, DAYS[-1], REVIEW_NOW, config.measurement_basis)
        == 0
    )

    # 5) _settlement_receipt_read when no connection exists.
    other_sys = make_system(label="noc")
    from pyracast.plants.capacity import Values
    from pyracast.plants.operations import create_plant
    from pyracast.plants.parameters import PlantParameters

    bare_plant = create_plant(
        Member(other_sys.member),
        other_sys.tenant.pk,
        other_sys.region.pk,
        PlantParameters(production_start=date(2026, 1, 1), name="Bare"),
        Values(10, 10),
    )
    assert _settlement_receipt_read(bare_plant, OCTOBER, DAYS[-1], REVIEW_NOW) == (None, False)

    # 6) _last_12_settled_energy (H4): 1h/day is rejected; full >=90% daylight + rechecked succeeds.
    from pyracast.outreach.pack_evidence import _daylight_hours_for_span
    from pyracast.plants.measurements import MeterHoursBySource

    sparse_hours: dict[datetime, float] = {}
    cur = date(2025, 11, 1)
    while cur <= date(2026, 10, 31):
        sparse_hours[datetime.combine(cur, time(10), MARKET_ZONE).astimezone(UTC)] = 50.0
        cur += timedelta(days=1)
    with (
        patch(
            "pyracast.outreach.pack_evidence._settlement_receipt_read",
            return_value=(REVIEW_NOW, True),
        ),
        patch(
            "pyracast.outreach.pack_evidence.meter_hours_by_source",
            return_value=MeterHoursBySource(settlement=sparse_hours, provisional={}),
        ),
    ):
        assert _last_12_settled_energy(plant, config, date(2026, 10, 31), REVIEW_NOW) == (
            None,
            None,
        )

    daylight_12m = _daylight_hours_for_span(
        date(2025, 11, 1), date(2026, 10, 31), float(config.latitude), float(config.longitude)
    )
    full_12m_hours = {
        moment: 10.0 for hours_tuple in daylight_12m.values() for moment in hours_tuple
    }
    with (
        patch(
            "pyracast.outreach.pack_evidence._settlement_receipt_read",
            return_value=(REVIEW_NOW, True),
        ),
        patch(
            "pyracast.outreach.pack_evidence.meter_hours_by_source",
            return_value=MeterHoursBySource(settlement=full_12m_hours, provisional={}),
        ),
    ):
        total_12m, label_12m = _last_12_settled_energy(
            plant, config, date(2026, 10, 31), REVIEW_NOW
        )
        assert total_12m == Decimal(len(full_12m_hours)) * Decimal("10")
        assert label_12m is not None
        mid_total, _ = _last_12_settled_energy(plant, config, date(2026, 11, 15), REVIEW_NOW)
        assert mid_total == total_12m
    with patch(
        "pyracast.outreach.pack_evidence._settlement_receipt_read",
        return_value=(None, False),
    ):
        assert _last_12_settled_energy(plant, config, date(2026, 10, 31), REVIEW_NOW) == (
            None,
            None,
        )
    zero_12m = dict.fromkeys(full_12m_hours, 0.0)
    with (
        patch(
            "pyracast.outreach.pack_evidence._settlement_receipt_read",
            return_value=(REVIEW_NOW, True),
        ),
        patch(
            "pyracast.outreach.pack_evidence.meter_hours_by_source",
            return_value=MeterHoursBySource(settlement=zero_12m, provisional={}),
        ),
    ):
        assert _last_12_settled_energy(plant, config, date(2026, 10, 31), REVIEW_NOW) == (
            None,
            None,
        )
    assert _last_12_settled_energy(plant, config, date(2028, 3, 31), REVIEW_NOW) == (None, None)
    assert _last_12_settled_energy(
        plant,
        config,
        date(2026, 10, 31),
        datetime(2026, 10, 5, 10, 0, tzinfo=MARKET_ZONE).astimezone(UTC),
    ) == (None, None)
    with (
        patch(
            "pyracast.outreach.pack_evidence._settlement_receipt_read",
            return_value=(REVIEW_NOW, True),
        ),
        patch(
            "pyracast.outreach.pack_evidence.meter_hours_by_source",
            return_value=MeterHoursBySource(settlement={}, provisional={}),
        ),
    ):
        assert _last_12_settled_energy(plant, config, date(2026, 10, 31), REVIEW_NOW) == (
            None,
            None,
        )

    with patch("pyracast.method_forecasts.kgup_reads.provisional_record_days", return_value=5):
        prov_fc = kgup_forecast_days(plant, OCTOBER, OCTOBER, REVIEW_NOW)
        assert prov_fc[OCTOBER].status == "provisional_forecast"

    # 8) read_period_snapshot with a live_late day increments live_late_days.
    plant_fixture.issue(OCTOBER, energies(1), clock=time(15, 30))
    MethodIssue.objects.filter(
        plant=plant,
        target_date=OCTOBER,
        issued_at__lt=datetime.combine(date(2026, 9, 30), time(9, 1), MARKET_ZONE).astimezone(UTC),
    ).delete()
    trial_with_late = build_trial_pack(
        Platform(admin),
        scope,
        TrialRequest(annual_price_tl=Decimal("50000"), month="2026-10"),
        now=REVIEW_NOW,
    )
    assert isinstance(trial_with_late, TrialPack)
    assert trial_with_late.trial_run.late_days == 1

    # 9) CAPACITY_UNKNOWN pre-refusal and UNSUPPORTED_PLANT (unlicensed + non-Istanbul).
    ev_no_cap = build_evidence_pack(
        Platform(admin),
        scope,
        EvidenceRequest(first_day=date(2025, 1, 1), last_day=date(2025, 1, 31)),
        now=REVIEW_NOW,
    )
    assert isinstance(ev_no_cap, PackRefused)
    assert PackRefusalCode.HOLIDAY_CALENDAR_UNKNOWN in {r.code for r in ev_no_cap.refusals}

    with patch(
        "pyracast.outreach.sales_packs.plant_supported_for_packs",
        return_value=(True, False),
    ):
        cap_unknown = build_evidence_pack(
            Platform(admin), scope, EvidenceRequest(month="2026-10"), now=REVIEW_NOW
        )
        assert isinstance(cap_unknown, PackRefused)
        assert PackRefusalCode.CAPACITY_UNKNOWN in {r.code for r in cap_unknown.refusals}

    # Unlicensed plant rejected by plant_supported_for_packs and by build_trial_pack.
    regime = PlantRegime.objects.create(
        plant=plant,
        revision=1,
        origin=RegimeOrigin.PLATFORM,
        recorded_at=REVIEW_NOW,
        actor=admin,
    )
    PlantRegimeRow.objects.create(
        regime=regime,
        plant=plant,
        entry=1,
        first_day=date(2026, 1, 1),
        licence_kind=LicenceKind.UNLICENSED,
        seller=SellerKind.INCUMBENT_SUPPLIER,
        scheme=None,
    )
    trial_unsup = build_trial_pack(
        Platform(admin),
        scope,
        TrialRequest(annual_price_tl=Decimal("50000"), month="2026-10"),
        now=REVIEW_NOW,
    )
    assert isinstance(trial_unsup, PackRefused)
    assert trial_unsup.refusals[0].code == PackRefusalCode.UNSUPPORTED_PLANT

    # Trial pack when capacity row is missing on some/all days still succeeds with None capacity.
    with patch("pyracast.outreach.pack_evidence.in_force", return_value=None):
        no_cap_trial = build_trial_pack(
            Platform(admin),
            scope,
            TrialRequest(annual_price_tl=Decimal("50000"), month="2026-10"),
            now=REVIEW_NOW,
        )
        assert isinstance(no_cap_trial, TrialPack)
        assert no_cap_trial.breakeven.capacity_ac_mw is None

    # Non-Istanbul region rejected by plant_supported_for_packs.
    plant.region.timezone = "Europe/Berlin"
    assert plant_supported_for_packs(plant, [OCTOBER], (), ()) == (False, False)
    _ = IncidentEvidence, OutageEffect  # keep imports used cleanly


def test_review_regressions_h3_h5_h6_h8_m2_m3_m4_m6_l2() -> None:
    from pyracast.incidents.evidence import IncidentEvidence
    from pyracast.incidents.models import IncidentKind, OutageEffect
    from pyracast.outreach.pack_evidence import (
        _effective_ac_mw,
        _power_out,
        _resolve_meter_status,
    )
    from pyracast.plants.capacity import Row
    from pyracast.plants.models import MeasurementBasis
    from pyracast.platform_admin.sales_pack_forms import TrialPackForm

    # H3: final_confirmation_ref WITHOUT post-review recheck stays SETTLEMENT_PRELIMINARY.
    status_unrechecked = _resolve_meter_status(
        has_settlement=True,
        rechecked_after_review=False,
        review_reached=True,
        final_confirmation_ref="Oct",
    )
    assert status_unrechecked == MeterStatus.SETTLEMENT_PRELIMINARY

    # H5: annualization_eligible=False blocks annualizing sparse readings.
    sparse_be = compute_breakeven(
        annual_price_tl=Decimal("73000.00"),
        vat_included=False,
        capacity_ac_mw=Decimal("10"),
        capacity_dc_mw=Decimal("12"),
        capacity_source="Kayit",
        last_12_settled_mwh=None,
        last_12_period_label=None,
        measured_period_mwh=Decimal("10"),
        measured_days=30,
        measured_period_label="Kasim 2026",
        allow_annualized_period=True,
        annualization_eligible=False,
        capacity_changed_in_period=False,
        annual_yield_mwh_per_mw=None,
        annual_yield_basis=None,
        annual_yield_source=None,
    )
    assert sparse_be.energy_source == AnnualEnergySource.ANNUAL_ENERGY_UNKNOWN
    assert sparse_be.breakeven_tl_per_mwh is None

    # H6: overall MAE and evidence_verdict use identical paired_with_plan hours.
    h6_hours: list[PackHour] = []
    for offset in range(29):
        day = date(2026, 11, 1) + timedelta(days=offset)
        for hr in range(8, 18):
            h6_hours.append(_make_hour(day, hr, actual="20", forecast="19", plan="18"))
    day30 = date(2026, 11, 30)
    for hr in range(8, 15):  # 7/10 hours (<80% day coverage) with huge forecast error (50 MWh!)
        h6_hours.append(_make_hour(day30, hr, actual="20", forecast="70", plan="18"))
    for hr in range(15, 18):
        h6_hours.append(
            _make_hour(
                day30, hr, actual=None, forecast="20", plan="18", left_out_reason="no_production"
            )
        )
    fc_mae, kgup_mae, _ = compute_paired_mae(h6_hours)
    assert fc_mae > kgup_mae
    assert evidence_verdict(h6_hours) != "closer"

    # H8: grid_limit_mw == 0 on net_export plant counts as full stop (share=1, is_stop=True).
    cap_row = Row(
        entry=1,
        first_day=date(2026, 1, 1),
        dc_capacity_mw=12.0,
        inverter_capacity_mw=10.0,
        export_limit_mw=8.0,
    )
    zero_limit = IncidentEvidence(
        incident_id=1,
        revision_id=1,
        revision=1,
        recorded_at=REVIEW_NOW,
        kind=IncidentKind.GRID,
        title="Zero export",
        notes="",
        starts_at=datetime(2026, 11, 1, 7, tzinfo=UTC),
        ends_at=datetime(2026, 11, 1, 12, tzinfo=UTC),
        effect=OutageEffect.GRID_LIMIT,
        stations_out=(),
        available_dc_mw=None,
        declared_configuration_id=1,
        cancelled_at=None,
        grid_limit_mw=0.0,
    )
    pout = _power_out(
        date(2026, 11, 1),
        (zero_limit,),
        (cap_row,),
        limited=False,
        measurement_basis=MeasurementBasis.NET_EXPORT,
    )
    assert pout is not None
    assert pout.is_stop is True
    assert pout.share == Decimal(1)

    # M2: zero forecast does NOT mask 3 sunny zero hours when satellites prove >=200 W/m2.
    july = date(2026, 7, 15)
    zero_fc_hours = [_make_hour(july, h, actual="0", forecast="0") for h in (10, 11, 12)]
    bright_sat = {h.start: (700.0, 800.0) for h in zero_fc_hours}
    runs = detect_unverified_zero_runs(
        zero_fc_hours,
        ac_mw_by_day={july: Decimal("10")},
        dc_mw_by_day={july: Decimal("12")},
        latitude=37.87,
        longitude=32.48,
        satellite_light=bright_sat,
    )
    assert len(runs) == 1

    # M3: _effective_ac_mw uses inverter MW, falling back to export limit only if None.
    assert _effective_ac_mw(cap_row) == Decimal("10")
    export_only = Row(entry=1, first_day=date(2026, 1, 1), dc_capacity_mw=12.0, export_limit_mw=8.0)
    assert _effective_ac_mw(export_only) == Decimal("8")

    # M4: total_tl computed from unrounded components avoids 1-kurus mismatch with delta_tl.
    d_m4 = date(2026, 11, 1)
    h_m4 = _make_hour(d_m4, 10, actual="10.000", forecast="11.123", plan="10.000")
    m4_rates = ErrorCostDayRates(
        quarter_hour=False,
        formula="stepped",
        imbalance_terms={Direction.SHORT: STEPPED_SHORT},
        deviation_terms=DEV_2026,
        many_faults_threshold=30,
        many_faults_coefficient=Decimal("0.08"),
        used_rules=(),
    )
    m4_cost = evaluate_paired_costs(
        [h_m4],
        timezone_name=MARKET_ZONE.key,
        first_day=d_m4,
        last_day=d_m4,
        regime_rows=(),
        capacity_rows=(),
        prices={
            h_m4.start: MarketHourPrice(Decimal("2000.01"), Decimal("2500.03"), Direction.SHORT)
        },
        rates_on=lambda _d: m4_rates,
    )
    assert m4_cost.forecast is not None
    assert m4_cost.plan is not None
    assert m4_cost.plan.total_tl == Decimal("0.00")
    assert m4_cost.delta_tl == m4_cost.forecast.total_tl

    # M6: non-final rule on an UNPRICED 2027 day does NOT contaminate priced 2026 days.
    d_2026 = date(2026, 12, 31)
    d_2027 = date(2027, 1, 1)
    h_2026 = _make_hour(d_2026, 10, actual="10", forecast="11", plan="12")
    h_2027 = _make_hour(d_2027, 10, actual="10", forecast="11", plan="12")  # unpriced (no price)
    non_final_2027 = UsedRule(
        code="imbalance.formula",
        title="Formula",
        unit="text",
        value="plain",
        first_day=d_2027,
        decision_id=2,
        decision_title="2027",
        article="1",
        gazette_url="https://example.invalid",
        is_final=False,
    )
    m6_cost = evaluate_paired_costs(
        [h_2026, h_2027],
        timezone_name=MARKET_ZONE.key,
        first_day=d_2026,
        last_day=d_2027,
        regime_rows=(),
        capacity_rows=(),
        prices={h_2026.start: MarketHourPrice(Decimal("2000"), Decimal("2500"), Direction.SHORT)},
        rates_on=lambda d: ErrorCostDayRates(
            quarter_hour=False,
            formula="stepped",
            imbalance_terms={Direction.SHORT: STEPPED_SHORT},
            deviation_terms=DEV_2026,
            many_faults_threshold=30,
            many_faults_coefficient=Decimal("0.08"),
            used_rules=(non_final_2027,) if d == d_2027 else (),
        ),
    )
    assert m6_cost.priced_hours == 1
    assert m6_cost.any_rate_not_final is False

    # L2: DecimalField min_value accepts exact Decimal("0.01") and Decimal("0.001").
    form = TrialPackForm(
        data={
            "annual_price_tl": "0.01",
            "capacity_ac_mw_override": "0.001",
            "capacity_dc_mw_override": "0.001",
            "annual_yield_mwh_per_mw": "0.01",
            "annual_yield_basis": "ac",
            "annual_yield_source": "Test",
            "output_format": "json",
        }
    )
    assert form.is_valid(), form.errors


@pytest.mark.django_db(transaction=True)
def test_review_regressions_h1_h2_h7_l3_on_real_postgres(
    series_reads: SeriesReads,
) -> None:
    from pyracast.incidents.models import OutageEffect
    from pyracast.outreach.pack_evidence import _settlement_receipt_read, _undeclared_stops_count

    _, admin = verified_admin()
    plant_fixture = _setup_clean_october_plant(
        series_reads, settled=True, rechecked=True, with_prices=False
    )
    plant = plant_fixture.read.plant
    config = plant.current_configuration
    assert config is not None
    scope = PackScope(tenant_id=plant.region.tenant_id, plant_id=plant.pk)

    # H1: D-2 morning forecast alone is missing; D-2 + late D-1 is live_late.
    d_only_d2 = date(2026, 11, 2)
    d_d2_plus_late = date(2026, 11, 3)
    plant_fixture.issue(d_only_d2, energies(1), clock=time(8, 0), days_before=2)
    plant_fixture.issue(d_d2_plus_late, energies(1), clock=time(8, 0), days_before=2)
    plant_fixture.issue(d_d2_plus_late, energies(1), clock=time(15, 30), days_before=1)
    h1_days = kgup_forecast_days(plant, d_only_d2, d_d2_plus_late, REVIEW_NOW)
    assert h1_days[d_only_d2].status == "missing"
    assert h1_days[d_d2_plus_late].status == "live_late"

    # H2: Multi-month Sep-Oct where ONLY Oct has post-review receipt -> all_rechecked is False!
    _, rechecked_sep_oct = _settlement_receipt_read(
        plant, date(2026, 9, 15), date(2026, 10, 31), REVIEW_NOW
    )
    assert rechecked_sep_oct is False
    # Unknown calendar month inside receipt check also returns all_rechecked=False.
    _, rechecked_2028 = _settlement_receipt_read(
        plant,
        date(2027, 12, 1),
        date(2027, 12, 31),
        datetime(2028, 2, 1, 10, 0, tzinfo=MARKET_ZONE).astimezone(UTC),
    )
    assert rechecked_2028 is False

    # H7: Partial outage (REDUCED_CAPACITY leaving 9.9 MWp) does NOT explain a proven full stop!
    stop_at = datetime.combine(date(2026, 10, 15), time(10), MARKET_ZONE).astimezone(UTC)
    record_incident(
        plant_fixture.read.system,
        plant,
        stop_at,
        stop_at + timedelta(hours=2),
        effect=OutageEffect.REDUCED_CAPACITY,
        available_dc_mw=9.9,
    )
    StopDecision.objects.create(
        plant=plant,
        starts_at=stop_at,
        ends_at=stop_at + timedelta(hours=2),
        still_standing=False,
        verdict=StopVerdict.PRICE,
        engine_version=1,
        evidence={"proven": [stop_at.isoformat()]},
        decided_at=REVIEW_NOW - timedelta(days=5),
    )
    assert (
        _undeclared_stops_count(plant.pk, OCTOBER, DAYS[-1], REVIEW_NOW, config.measurement_basis)
        == 1
    )
    refused_h7 = build_evidence_pack(
        Platform(admin), scope, EvidenceRequest(month="2026-10"), now=REVIEW_NOW
    )
    assert isinstance(refused_h7, PackRefused)
    assert PackRefusalCode.UNDECLARED_STOP in {r.code for r in refused_h7.refusals}

    # L3: Evidence pack does NOT invoke _last_12_settled_energy.
    StopDecision.objects.filter(plant=plant).delete()
    with patch(
        "pyracast.outreach.pack_evidence._last_12_settled_energy",
        side_effect=AssertionError("Evidence pack must not read 12-month settled history"),
    ):
        ok_ev = build_evidence_pack(
            Platform(admin), scope, EvidenceRequest(month="2026-10"), now=REVIEW_NOW
        )
        assert isinstance(ok_ev, EvidencePack)

    # M5 via build_evidence_pack default period in unknown holiday year -> HOLIDAY_CALENDAR_UNKNOWN.
    future_default = build_evidence_pack(
        Platform(admin),
        scope,
        EvidenceRequest(),
        now=datetime(2029, 6, 1, 10, 0, tzinfo=MARKET_ZONE).astimezone(UTC),
    )
    assert isinstance(future_default, PackRefused)
    assert future_default.refusals[0].code == PackRefusalCode.HOLIDAY_CALENDAR_UNKNOWN


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("forecast", "plan", "forecast_tl", "plan_tl"),
    [
        ("8", "10", "1860.00", "611.25"),
        ("10", "8", "611.25", "1860.00"),
        ("10", "11", "611.25", "1222.50"),
    ],
)
def test_a_shortage_at_the_day_ahead_limit_is_priced_and_marked_open(
    forecast: str, plan: str, forecast_tl: str, plan_tl: str
) -> None:
    day = date(2027, 1, 1)
    hour = _make_hour(day, 9, actual="9", forecast=forecast, plan=plan)
    result = evaluate_paired_costs(
        [hour],
        timezone_name=MARKET_ZONE.key,
        first_day=day,
        last_day=day,
        regime_rows=(),
        capacity_rows=(),
        prices={hour.start: MarketHourPrice(Decimal(7500), Decimal(6000), Direction.SURPLUS)},
    )
    assert result.priced_hours == 1
    assert result.forecast
    assert result.plan
    assert (result.forecast.imbalance_tl, result.forecast.imbalance_open) == (
        Decimal(forecast_tl),
        Decimal(forecast) > 9,
    )
    assert (result.plan.imbalance_tl, result.plan.imbalance_open) == (
        Decimal(plan_tl),
        Decimal(plan) > 9,
    )
    assert result.any_rate_not_final is False


@pytest.mark.django_db
def test_an_hour_priced_above_the_limit_is_left_out_of_both_scenarios() -> None:
    day = date(2027, 1, 1)
    hour = _make_hour(day, 9, actual="9", forecast="10", plan="8")
    result = evaluate_paired_costs(
        [hour],
        timezone_name=MARKET_ZONE.key,
        first_day=day,
        last_day=day,
        regime_rows=(),
        capacity_rows=(),
        prices={hour.start: MarketHourPrice(Decimal(7501), Decimal(6000), Direction.SURPLUS)},
    )
    assert result.unpriced_by_reason == {"price_out_of_range": 1}
    assert (result.priced_hours, result.forecast, result.plan) == (0, None, None)


@pytest.mark.django_db(transaction=True)
def test_trial_without_plans_separates_unusable_forecasts_and_omits_plan_metrics(
    series_reads: SeriesReads,
) -> None:
    fixture = planned_plant(series_reads)
    plant = series_reads.plant
    # The fixture has plans only for October.
    for number in (1, 2, 3):
        day = date(2026, 11, number)
        fixture.measure(day, energies())
        at = datetime.combine(day - timedelta(days=1), time(11), MARKET_ZONE)
        issue = series_reads.issue(
            (day - NOW.date()).days, slot_at=at, issued_at=at, power_mw=20, damage=number == 2
        )
        if number == 3:
            stored_again(issue, diagnostics={"method": {"record_days": 13}})

    trial = build_trial_pack(
        Member(series_reads.system.member),
        PackScope(plant.region.tenant_id, plant.pk),
        TrialRequest(annual_price_tl=Decimal("84000"), month="2026-11"),
        now=datetime(2026, 12, 20, tzinfo=UTC),
    )
    assert isinstance(trial, TrialPack)
    assert trial.trial_run.paired_days == 1
    assert trial.trial_run.paired_plan_hours == 0
    assert trial.trial_run.missed_days == 29
    assert {(hour.day.day, hour.left_out_reason) for hour in trial.hours if hour.day.day <= 3} == {
        (1, None),
        (2, "invalid_forecast"),
        (3, "provisional_forecast"),
    }

    sheet = openpyxl.load_workbook(io.BytesIO(trial_pack_workbook(trial)))["Özet"]
    summary = {key: value for key, value in sheet.iter_rows(min_row=2, values_only=True)}
    assert summary["Ortalama saatlik hata, KGÜP tahmini (MWh)"] is not None
    assert "KGÜP" not in summary
    assert "KGÜP ile karşılaştırılan saat" not in summary
    assert "Aynı saatlerde ortalama hata, KGÜP (MWh)" not in summary
