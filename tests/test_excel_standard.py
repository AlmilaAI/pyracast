"""Conformance gate for every Excel workbook Pyracast writes (browser and server)."""

from __future__ import annotations

import gzip
import re
import shutil
from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from io import BytesIO
from pathlib import Path
from zipfile import ZipFile

import pytest
from django.utils import translation

from pyracast.accounts.management.commands.check_mail import sample_workbook
from pyracast.error_cost import Direction
from pyracast.languages import Language
from pyracast.notifications.workbook import build_workbook
from pyracast.outreach.comparison_table import comparison_table
from pyracast.outreach.figures import compare
from pyracast.outreach.pack_types import (
    AnnualEnergySource,
    BreakevenSummary,
    CostScenarioTotals,
    CostSummary,
    CoverageSummary,
    DayRankingRow,
    EvidencePack,
    ForecastOrigin,
    HourRankingRow,
    MeterStatus,
    PackHour,
    ProvenanceSummary,
    SettlementCalendar,
    TrialPack,
    TrialRunSummary,
)
from pyracast.outreach.pack_workbook import evidence_pack_workbook, trial_pack_workbook
from pyracast.plants.comparison_workbook import comparison_workbook
from pyracast.plants.display_units import display_units_for
from pyracast.plants.error_cost_month import (
    BillingSegment,
    CostPair,
    DayErrorCost,
    FaultSurchargeSegment,
    HourErrorCost,
    MonthErrorCost,
    MonthRateNote,
)
from pyracast.plants.error_cost_workbook import error_cost_workbook
from pyracast.plants.performance import ComparedInterval
from pyracast.plants.plant_export import (
    ExportCapacityStep,
    ExportDay,
    ExportInterval,
    ExportOutage,
    ExportRegimeStep,
    PlantExportData,
)
from pyracast.plants.plant_export_workbook import plant_export_workbook
from pyracast.plants.portfolio_types import (
    PortfolioDay,
    PortfolioForecastStatus,
    PortfolioHourValue,
    PortfolioOutageDetail,
    PortfolioOutageStatus,
    PortfolioPlantForecast,
)
from pyracast.plants.portfolio_workbook import portfolio_workbook
from pyracast.plants.refused_rows_workbook import refused_rows_workbook
from pyracast.xlsx.blind_trial import trial_workbook
from pyracast.xlsx.hourly_offer import hourly_offer_workbook
from tests.support.comparison_result import synthetic_result
from tests.support.domain import NOW
from tests.support.excel_standard import (
    ALLOWED_TRIAL_FORMULAS,
    MAX_CELL_CHARS,
    ROOT,
    Profile,
    evaluate_own_rules,
    rewrite_zip,
    run_sdk_validator,
)
from tests.support.figures import month
from tests.support.forecast_report import forecast_report

BROWSER_FIXTURES_DIR = ROOT / "tests" / "fixtures" / "browser_exports"

BROWSER_SAMPLES: dict[str, tuple[str, ...]] = {
    "browser:production": (
        "production-hourly-en.xlsx",
        "production-hourly-tr.xlsx",
        "production-quarter-en.xlsx",
        "production-quarter-tr.xlsx",
        "production-clock-change-en.xlsx",
        "production-clock-change-tr.xlsx",
    ),
    "browser:retrospective": ("retrospective-en.xlsx", "retrospective-tr.xlsx"),
    "browser:all_plants": ("all-plants-en.xlsx", "all-plants-tr.xlsx"),
    "browser:outages": ("outages-en.xlsx", "outages-tr.xlsx"),
    "browser:settings": ("settings-en.xlsx", "settings-tr.xlsx"),
    "browser:deviation": ("deviation-en.xlsx", "deviation-tr.xlsx"),
    "browser:home_example": ("home-example-en.xlsx", "home-example-tr.xlsx"),
}


def _build_server_comparison() -> bytes:
    start = datetime(2026, 8, 6, 5, tzinfo=UTC)
    hour = ComparedInterval(
        start=start,
        end=start + timedelta(hours=1),
        actual_energy_mwh=Decimal("10.000"),
        forecast_energy_mwh=Decimal("10.500"),
        planned_energy_mwh=None,
        forecast_error_mwh=Decimal("-0.500"),
        plan_error_mwh=None,
        lower_error=None,
        provisional_production=False,
        outage=False,
        curtailed=False,
        scored=True,
    )
    result = synthetic_result(
        day=date(2026, 8, 6),
        timezone_name="Europe/Istanbul",
        plant_name="Doğu",
        hours=(hour,),
        forecast_slot_at=datetime(2026, 8, 5, 9, tzinfo=UTC),
    )
    with translation.override("tr"):
        return comparison_workbook(result)


def _build_server_error_cost() -> bytes:
    start = datetime(2026, 11, 10, 9, tzinfo=UTC)
    hour = HourErrorCost(
        start=start,
        end=start + timedelta(hours=1),
        group="compared",
        outage=False,
        reason=None,
        actual_mwh=Decimal("9.000"),
        plan_mwh=Decimal("10.000"),
        forecast_mwh=Decimal("9.500"),
        ptf=Decimal("2000.00"),
        smf=Decimal("2500.00"),
        direction=Direction.SHORT,
        plan_imbalance_tl=Decimal("650.00"),
        plan_kupst_tl=Decimal("25.00"),
        forecast_imbalance_tl=Decimal("325.00"),
        forecast_kupst_tl=Decimal("0.00"),
        provisional_production=False,
    )
    day_row = DayErrorCost(
        date=date(2026, 11, 10),
        compared_hours=1,
        outage_hours=0,
        no_forecast_hours=0,
        not_calculated_hours=0,
        not_calculated_by_reason={},
        compared_plan=CostPair(Decimal("650.00"), Decimal("25.00")),
        compared_forecast=CostPair(Decimal("325.00"), Decimal("0.00")),
        no_forecast_plan=None,
        forecast_slot_at=datetime(2026, 11, 9, 5, 40, tzinfo=UTC),
        forecast_calculated_afterwards=False,
        provisional_production=False,
        hours=(hour,),
    )
    data = MonthErrorCost(
        tenant_id=1,
        workspace_name="Güneş A.Ş.",
        region_id=1,
        plant_id=1,
        plant_name="Doğu",
        timezone="Europe/Istanbul",
        month="2026-11",
        start_date=date(2026, 11, 1),
        end_date=date(2026, 11, 30),
        month_end=date(2026, 11, 30),
        is_partial_month=False,
        evaluated_at=datetime(2026, 12, 1, 9, tzinfo=UTC),
        display_units=display_units_for(None, None),
        quarter_hour_unsupported=False,
        rates_missing_all=False,
        plan_mode="paired",
        production_basis="settled",
        compared_hours=1,
        compared_days=1,
        calculated_afterwards_days=0,
        compared_plan=CostPair(Decimal("650.00"), Decimal("25.00")),
        compared_forecast=CostPair(Decimal("325.00"), Decimal("0.00")),
        outage_hours=0,
        no_forecast_hours=0,
        no_forecast_plan=None,
        not_calculated_hours=0,
        not_calculated_by_reason={},
        billing_segments=(BillingSegment("self", None, date(2026, 11, 1), date(2026, 11, 30)),),
        has_fixed_support=True,
        compared_plan_imbalance_open=False,
        compared_forecast_imbalance_open=False,
        no_forecast_imbalance_open=False,
        any_rate_not_final=False,
        fault_surcharge_segments=(
            FaultSurchargeSegment(30, 60, date(2026, 11, 1), date(2026, 11, 30)),
        ),
        rates_used=(
            MonthRateNote(
                code="kupst.tolerance.licensed",
                title="Lisanslı güneş · sapma payı",  # noqa: RUF001
                unit="ratio",
                value=Decimal("0.08"),
                from_day=date(2026, 11, 1),
                to_day=date(2026, 11, 30),
                decision_first_day=date(2026, 11, 1),
                decision_title="14907 sayılı Kurul Kararı",  # noqa: RUF001
                article="Madde 2 ve 3",
                gazette_url="https://www.resmigazete.gov.tr/eskiler/2026/10/20261019-9.pdf",
                is_final=True,
            ),
        ),
        days=(day_row,),
    )
    with translation.override("tr"):
        return error_cost_workbook(data)


def _build_server_refused_rows() -> bytes:
    payload = gzip.compress(b"Sayfa1,2,2026-08-06 08:00,=1+1,bad_value\n", mtime=0)
    return refused_rows_workbook(
        payload,
        ("Sayfa", "Satır", "Zaman", "Değer", "Neden"),  # noqa: RUF001 -- Turkish heading.
        {"bad_value": "Geçersiz sayı"},  # noqa: RUF001 -- Turkish message.
    )


def _build_server_mail() -> bytes:
    with translation.override("tr"):
        return build_workbook(forecast_report())


def _build_server_mail_variants() -> list[tuple[str, bytes]]:
    from dataclasses import replace

    from tests.support.forecast_report import TODAY, TOMORROW, report_day, report_interval

    outage_day = report_day(
        TOMORROW,
        outage_total=4.25,
        outage=True,
        status="estimated",
        intervals=(report_interval(10, 2.0, 1.0), report_interval(11, 3.0, None)),
    )
    dst_start = datetime(2026, 10, 25, 0, tzinfo=UTC)
    dst_rows = tuple(
        replace(
            report_interval(10, 1.0),
            start=dst_start + timedelta(hours=h),
            end=dst_start + timedelta(hours=h + 1),
        )
        for h in range(3)
    )
    dst_report = forecast_report(
        report_day(date(2026, 10, 25), intervals=dst_rows),
        report_day(TODAY),
    )
    outage_report = forecast_report(report_day(TODAY), outage_day)
    with translation.override("tr"):
        return [
            ("outage-tr", build_workbook(outage_report)),
            ("dst-tr", build_workbook(dst_report)),
        ]


def _build_server_offer_table() -> bytes:
    period = compare([month(date(2026, m, 1)) for m in (9, 10, 11)]).month
    return comparison_table("Doğu", [period], NOW, public=True)


def _build_server_plant_export() -> bytes:
    day1 = date(2026, 9, 28)
    start = datetime(2026, 9, 28, 7, tzinfo=UTC)
    interval = ExportInterval(
        day=day1,
        start=start,
        end=start + timedelta(hours=1),
        actual_mwh=Decimal("14.250"),
        forecast_mwh=Decimal("15.100"),
        plan_mwh=Decimal("14.800"),
        outage=True,
        curtailed=False,
        provisional=False,
        calculated_afterwards=False,
    )
    data = PlantExportData(
        tenant_id=1,
        workspace_name="Ege Güneş",
        region_id=11,
        plant_id=11,
        plant_name="Doğu",
        latitude=37.7,
        longitude=33.5,
        timezone="Europe/Istanbul",
        measurement_basis="net_export",
        production_start=date(2024, 1, 1),
        forecast_interval_minutes=60,
        market_code=None,
        display_units=display_units_for(None, None),
        evaluated_at=datetime(2026, 9, 29, 9, tzinfo=UTC),
        start_date=day1,
        end_date=day1,
        is_all_data=False,
        has_plan=True,
        has_quarter_intervals=False,
        quarter_hours_omitted=False,
        days=(
            ExportDay(
                date=day1,
                production_mwh=Decimal("14.250"),
                forecast_mwh=Decimal("15.100"),
                plan_mwh=Decimal("14.800"),
                has_production=True,
                has_forecast=True,
                has_outage=True,
                has_unknown_outage=False,
                provisional=False,
                calculated_afterwards=False,
                is_past=True,
                is_today=False,
                intervals=(interval,),
            ),
        ),
        outages=(
            ExportOutage(
                title="=SUM(A1:A2) Inverter",
                kind="planned",
                status="ended",
                starts_at=start,
                ends_at=start + timedelta(hours=1),
                effect="stations_out",
                stations_out=(1, 2),
                available_dc_mw=18.5,
                notes="+90 note",
            ),
        ),
        capacity_steps=(
            ExportCapacityStep(
                first_day=date(2024, 1, 1),
                dc_capacity_mw=20.0,
                inverter_capacity_mw=18.0,
                export_limit_mw=18.0,
                inverter_station_count=4,
                mounting="fixed",
            ),
        ),
        regime_steps=(
            ExportRegimeStep(
                first_day=date(2024, 1, 1),
                licence_kind="licensed",
                seller="epias",
                seller_other=None,
                scheme=None,
                scheme_ends_on=None,
            ),
        ),
    )
    with translation.override("tr"):
        return plant_export_workbook(data)


def _build_server_portfolio() -> bytes:
    from pyracast.plants.models import MeasurementBasis

    h8 = datetime(2026, 11, 10, 5, tzinfo=UTC)
    h9 = datetime(2026, 11, 10, 6, tzinfo=UTC)
    plant_a = PortfolioPlantForecast(
        plant_id=101,
        region_id=11,
        name="=SUM(A1:A2) Doğu",
        display_name="=SUM(A1:A2) Doğu",
        eic="40W000000000101A",
        measurement_basis=MeasurementBasis.NET_EXPORT,
        status=PortfolioForecastStatus.READY,
        outage_status=PortfolioOutageStatus.LIMITED,
        provisional_record_days=None,
        issued_at=datetime(2026, 11, 9, 6, tzinfo=UTC),
        daylight_hours=(h8, h9),
        hours={
            h8: PortfolioHourValue(h8, h8 + timedelta(hours=1), 10.25, 12.0, 1.75),
            h9: PortfolioHourValue(h9, h9 + timedelta(hours=1), 14.5, 16.0, 1.5),
        },
        daily_forecast_mwh=24.75,
        daily_outage_impact_mwh=3.25,
        active_outages=(
            PortfolioOutageDetail(
                plant_id=101,
                plant_label="=SUM(A1:A2) Doğu",
                starts_at=h8,
                ends_at=h9 + timedelta(hours=1),
                effect="grid_limit",
                grid_limit_mw=15.0,
                available_dc_mw=None,
            ),
        ),
    )
    plant_b = PortfolioPlantForecast(
        plant_id=102,
        region_id=12,
        name="Bat\u0131",
        display_name="Bat\u0131",
        eic="",
        measurement_basis=MeasurementBasis.NET_EXPORT,
        status=PortfolioForecastStatus.MISSING,
        outage_status=PortfolioOutageStatus.NONE,
        provisional_record_days=None,
        issued_at=None,
        daylight_hours=(h8, h9),
        hours={},
        daily_forecast_mwh=None,
        daily_outage_impact_mwh=None,
        active_outages=(),
    )
    portfolio = PortfolioDay(
        tenant_id=1,
        workspace_name="Ege Güneş",
        delivery_date=date(2026, 11, 10),
        timezone="Europe/Istanbul",
        prepared_at=datetime(2026, 11, 9, 9, tzinfo=UTC),
        plants=(plant_a, plant_b),
        daylight_hours=(h8, h9),
        latest_issued_at=datetime(2026, 11, 9, 6, tzinfo=UTC),
        etag="sample-etag",
    )
    with translation.override("tr"):
        return portfolio_workbook(portfolio)


def _build_server_evidence_pack() -> bytes:
    start = datetime(2026, 11, 1, 7, tzinfo=UTC)
    hour = PackHour(
        day=date(2026, 11, 1),
        start=start,
        end=start + timedelta(hours=1),
        actual_mwh=Decimal("10.000"),
        plan_mwh=Decimal("11.000"),
        forecast_mwh=Decimal("10.400"),
        forecast_available_at=datetime(2026, 10, 31, 6, tzinfo=UTC),
        forecast_origin=ForecastOrigin.LIVE_ON_TIME,
        meter_status=MeterStatus.SETTLEMENT_RECHECKED,
        declared_stop=False,
        power_out_mwp=None,
        power_out_unknown=False,
        curtailed=False,
        dispatch=False,
        false_zero=False,
        clock_shifted=False,
        left_out_reason=None,
    )
    row = DayRankingRow(
        day=date(2026, 11, 1),
        hours=8,
        actual_mwh=Decimal("80.000"),
        plan_total_error_mwh=Decimal("8.000"),
        forecast_total_error_mwh=Decimal("3.200"),
        lead_mwh=Decimal("4.800"),
        plan_mae_mwh=Decimal("1.000"),
        forecast_mae_mwh=Decimal("0.400"),
    )
    pack = EvidencePack(
        tenant_id=1,
        workspace_name="Ege Güneş",
        region_id=2,
        plant_id=3,
        plant_name="Doğu GES",
        is_internal=True,
        first_day=date(2026, 11, 1),
        last_day=date(2026, 11, 30),
        generated_at=NOW,
        settlement=SettlementCalendar(
            production_month=date(2026, 11, 1),
            preliminary_due=date(2026, 12, 11),
            final_due=date(2026, 12, 15),
            review_on=date(2026, 12, 16),
        ),
        provenance=ProvenanceSummary(
            meter_status=MeterStatus.SETTLEMENT_RECHECKED,
            meter_last_read_at=NOW,
            rechecked_after_review=True,
            final_confirmation_ref=None,
            live_on_time_days=30,
            live_late_days=0,
            recalculated_days=0,
            missing_forecast_days=0,
        ),
        coverage=CoverageSummary(
            period_days=30,
            expected_hours=240,
            paired_days=30,
            paired_hours=240,
            coverage_percent=Decimal("100.0"),
            declared_stop_hours=0,
            declared_stop_percent=Decimal("0.0"),
            left_out_counts={},
        ),
        forecast_mae_mwh=Decimal("0.400"),
        kgup_mae_mwh=Decimal("1.000"),
        mae_lead_mwh=Decimal("0.600"),
        verdict_code="closer",
        costs=CostSummary(
            eligible=True,
            priced_hours=240,
            total_paired_hours=240,
            unpriced_by_reason={},
            forecast=CostScenarioTotals(Decimal("1200.00"), Decimal("100.00"), Decimal("1300.00")),
            plan=CostScenarioTotals(Decimal("2500.00"), Decimal("300.00"), Decimal("2800.00")),
            delta_tl=Decimal("-1500.00"),
            any_rate_not_final=False,
            quarter_hour_unsupported=False,
            has_fixed_support=False,
        ),
        strongest_days=(row,),
        worst_days=(row,),
        worst_hours=(
            HourRankingRow(
                day=date(2026, 11, 1),
                start=start,
                actual_mwh=Decimal("10.000"),
                plan_mwh=Decimal("11.000"),
                forecast_mwh=Decimal("10.400"),
                plan_error_mwh=Decimal("1.000"),
                forecast_error_mwh=Decimal("0.400"),
            ),
        ),
        hours=(hour,),
    )
    return evidence_pack_workbook(pack)


def _build_server_trial_pack() -> bytes:
    start = datetime(2026, 11, 1, 7, tzinfo=UTC)
    hour = PackHour(
        day=date(2026, 11, 1),
        start=start,
        end=start + timedelta(hours=1),
        actual_mwh=Decimal("10.000"),
        plan_mwh=Decimal("11.000"),
        forecast_mwh=Decimal("10.400"),
        forecast_available_at=datetime(2026, 10, 31, 6, tzinfo=UTC),
        forecast_origin=ForecastOrigin.LIVE_ON_TIME,
        meter_status=MeterStatus.SETTLEMENT_PRELIMINARY,
        declared_stop=False,
        power_out_mwp=None,
        power_out_unknown=False,
        curtailed=False,
        dispatch=False,
        false_zero=False,
        clock_shifted=False,
        left_out_reason=None,
    )
    pack = TrialPack(
        tenant_id=1,
        workspace_name="Ege Güneş",
        region_id=2,
        plant_id=3,
        plant_name="Doğu GES",
        is_internal=False,
        first_day=date(2026, 11, 1),
        last_day=date(2026, 11, 30),
        generated_at=NOW,
        settlement=SettlementCalendar(
            production_month=date(2026, 11, 1),
            preliminary_due=date(2026, 12, 11),
            final_due=date(2026, 12, 15),
            review_on=date(2026, 12, 16),
        ),
        is_review_day_reached=True,
        provenance=ProvenanceSummary(
            meter_status=MeterStatus.SETTLEMENT_PRELIMINARY,
            meter_last_read_at=NOW,
            rechecked_after_review=False,
            final_confirmation_ref=None,
            live_on_time_days=30,
            live_late_days=0,
            recalculated_days=0,
            missing_forecast_days=0,
        ),
        breakeven=BreakevenSummary(
            annual_price_tl=Decimal("120000.00"),
            vat_included=False,
            capacity_ac_mw=Decimal("10.000"),
            capacity_dc_mw=Decimal("12.000"),
            capacity_source="Santral kapasite kaydı",  # noqa: RUF001
            energy_source=AnnualEnergySource.LAST_12_SETTLED_MONTHS,
            annual_energy_mwh=Decimal("18000.000"),
            breakeven_tl_per_mwh=Decimal("6.67"),
            energy_period_label="1 Aralık 2025 – 30 Kasım 2026",  # noqa: RUF001
            measured_days=None,
            yield_mwh_per_mw=None,
            yield_basis=None,
            yield_source=None,
        ),
        trial_run=TrialRunSummary(
            expected_days=30,
            on_time_days=30,
            late_days=0,
            missed_days=0,
            recalculated_days=0,
            declared_stop_hours=0,
            paired_days=30,
            paired_hours=240,
            expected_hours=240,
            coverage_percent=Decimal("100.0"),
            forecast_mae_mwh=Decimal("0.400"),
            paired_plan_hours=240,
            paired_forecast_mae_mwh=Decimal("0.400"),
            kgup_mae_mwh=Decimal("1.000"),
            worst_day=None,
        ),
        costs=CostSummary(
            eligible=True,
            priced_hours=0,
            total_paired_hours=240,
            unpriced_by_reason={"missing_price": 240},
            forecast=None,
            plan=None,
            delta_tl=None,
            any_rate_not_final=False,
            quarter_hour_unsupported=False,
            has_fixed_support=False,
        ),
        hours=(hour,),
    )
    return trial_pack_workbook(pack)


SERVER_BUILDERS: dict[str, tuple[str, Callable[[], bytes], Profile]] = {
    "server:hourly_offer": (
        "src/pyracast/notifications/forecast_export.py",
        lambda: hourly_offer_workbook([0, 273.61, 273.62, 7500], [[0, 0, -15, -15]] * 24),
        Profile(header_sheets=frozenset(), repeat_header_sheets=frozenset()),
    ),
    "server:comparison": (
        "src/pyracast/plants/comparison_workbook.py",
        _build_server_comparison,
        Profile(allow_filter=True),
    ),
    "server:error_cost": (
        "src/pyracast/plants/error_cost_workbook.py",
        _build_server_error_cost,
        Profile(allow_filter=True),
    ),
    "server:plant_export": (
        "src/pyracast/plants/plant_export_workbook.py",
        _build_server_plant_export,
        Profile(allow_filter=True),
    ),
    "server:portfolio": (
        "src/pyracast/plants/portfolio_workbook.py",
        _build_server_portfolio,
        Profile(),
    ),
    "server:refused_rows": (
        "src/pyracast/plants/refused_rows_workbook.py",
        _build_server_refused_rows,
        Profile(),
    ),
    "server:mail": (
        "src/pyracast/notifications/workbook.py",
        _build_server_mail,
        Profile(
            font_sizes=frozenset({11.0, 12.0, 14.0}),
            header_sheets=frozenset(),
            repeat_header_sheets=frozenset(),
        ),
    ),
    "server:offer_table": (
        "src/pyracast/outreach/comparison_table.py",
        _build_server_offer_table,
        Profile(allow_filter=True),
    ),
    "server:evidence_pack": (
        "src/pyracast/outreach/pack_workbook.py",
        _build_server_evidence_pack,
        Profile(allow_filter=True),
    ),
    "server:trial_pack": (
        "src/pyracast/outreach/pack_workbook.py",
        _build_server_trial_pack,
        Profile(allow_filter=True),
    ),
    "server:mail_probe": (
        "src/pyracast/accounts/management/commands/check_mail.py",
        sample_workbook,
        Profile(),
    ),
}


@pytest.fixture(scope="module")
def all_workbooks(
    tmp_path_factory: pytest.TempPathFactory,
) -> tuple[list[tuple[str, str, Path, Profile]], dict[Path, list[str]]]:
    work_dir = tmp_path_factory.mktemp("excel_gate")
    entries: list[tuple[str, str, Path, Profile]] = [
        (kind, filename, BROWSER_FIXTURES_DIR / filename, Profile())
        for kind, filenames in BROWSER_SAMPLES.items()
        for filename in filenames
    ]
    for kind, (_, builder, profile) in SERVER_BUILDERS.items():
        path = work_dir / f"{kind.replace(':', '_')}.xlsx"
        path.write_bytes(builder())
        entries.append((kind, path.name, path, profile))
    for language, sample_path in TRIAL_SAMPLES:
        entries.append((f"static:trial:{language}", sample_path.name, sample_path, TRIAL_PROFILE))
    return entries, run_sdk_validator([e[2] for e in entries], work_dir / "validator")


def test_every_browser_fixture_and_server_writer_is_registered_in_the_gate() -> None:
    assert {p.name for p in BROWSER_FIXTURES_DIR.glob("*.xlsx")} == {
        name for names in BROWSER_SAMPLES.values() for name in names
    }
    writer_pattern = re.compile(r"\bWorkbook\(|import xlsxwriter\b|\bhourly_offer_workbook\(")
    found = {
        rel
        for p in (ROOT / "src" / "pyracast").rglob("*.py")
        if not (rel := p.relative_to(ROOT).as_posix()).startswith("src/pyracast/xlsx/")
        and writer_pattern.search(p.read_text(encoding="utf-8"))
    }
    assert found == {module for module, _, _ in SERVER_BUILDERS.values()}


def test_every_workbook_passes_the_sdk_validator_and_standard_rules(
    all_workbooks: tuple[list[tuple[str, str, Path, Profile]], dict[Path, list[str]]],
) -> None:
    entries, sdk_errors = all_workbooks
    for kind, label, path, profile in entries:
        faults = evaluate_own_rules(path.read_bytes(), profile)
        if sdk_errors[path]:
            faults["sdk"] = sdk_errors[path]
        assert not faults, f"{kind} ({label}) faults: {dict(faults)}"


type Patch = tuple[str, str] | bytes

FORECAST = "retrospective-tr.xlsx"
OUTAGES = "outages-tr.xlsx"
SHEET1 = "xl/worksheets/sheet1.xml"
STYLES = "xl/styles.xml"
BROKEN_CASES: list[tuple[str, str, str, Patch, str]] = [
    (
        "pane_and_selection",
        FORECAST,
        SHEET1,
        (
            r'ySplit="1"[^>]*/>(?:<selection[^>]*/>)?',
            'xSplit="0" ySplit="1" topLeftCell="A2" activePane="bottomRight" state="frozen"/>',
        ),
        "activePane",
    ),
    (
        "fonts",
        FORECAST,
        STYLES,
        (r'<family val="2"/>', '<family val="2"/><scheme val="minor"/>'),
        "<scheme>",
    ),
    ("fonts", FORECAST, STYLES, (r'val="Arial"', 'val="Calibri"'), "Calibri"),
    ("normal_style", FORECAST, STYLES, (r"<cellStyles[^>]*>.*?</cellStyles>", ""), "Normal"),
    ("no_nan_or_infinity", FORECAST, SHEET1, (r"<v>0\.425</v>", "<v>NaN</v>"), "NaN"),
    (
        "text_length",
        FORECAST,
        "xl/sharedStrings.xml",
        (r"<t>Doğu</t>", f"<t>{'x' * (MAX_CELL_CHARS + 1)}</t>"),
        str(MAX_CELL_CHARS),
    ),
    (
        "text_cells_are_text",
        OUTAGES,
        SHEET1,
        (r'<c r="A2"[^>]*>.*?</c>', '<c r="A2" s="2"><f>1+1</f><v>2</v></c>'),
        "formula",
    ),
    ("text_cells_are_text", OUTAGES, SHEET1, (r'(<c r="A2" )s="\d+"', r'\1s="0"'), "lacks '@'"),
    ("header_style", FORECAST, STYLES, (r'rgb="FF09383A"', 'rgb="FF123456"'), "header fill"),
    (
        "number_formats",
        FORECAST,
        STYLES,
        (r'formatCode="dd mmm yyyy"', 'formatCode="[$-tr-TR]dd mmm yyyy"'),
        "locale tag",
    ),
    (
        "date_once_per_row",
        FORECAST,
        STYLES,
        (r'formatCode="hh:mm"', 'formatCode="dd mmm yyyy hh:mm"'),
        "repeats the date",
    ),
    ("column_widths", FORECAST, SHEET1, (r'width="[\d.]+"', 'width="5"'), "outside"),
    (
        "column_widths",
        FORECAST,
        SHEET1,
        (r'width="[\d.]+"', 'width="8"'),
        "narrower than shown value",
    ),
    ("no_table_or_filter", FORECAST, "xl/tables/table1.xml", b"<table/>", "table part"),
    (
        "print_setup",
        FORECAST,
        "xl/workbook.xml",
        (r"<definedNames>.*?</definedNames>", ""),
        "Print_Titles",
    ),
]


@pytest.mark.parametrize(
    ("rule", "sample", "part", "patch", "needle"),
    BROKEN_CASES,
    ids=[f"{c[0]}-{c[4]}" for c in BROKEN_CASES],
)
def test_each_own_rule_rejects_a_broken_workbook(
    rule: str, sample: str, part: str, patch: Patch, needle: str
) -> None:
    data = (BROWSER_FIXTURES_DIR / sample).read_bytes()
    assert evaluate_own_rules(data) == {}
    if isinstance(patch, bytes):
        broken = rewrite_zip(data, {part: patch})
    else:
        pattern, repl = patch
        with ZipFile(BytesIO(data)) as z:
            broken = rewrite_zip(
                data, {part: re.sub(pattern, repl, z.read(part).decode(), count=1).encode()}
            )
    faults = evaluate_own_rules(broken)
    assert rule in faults
    assert any(needle in msg for msg in faults[rule])


def test_missing_dotnet_skips_locally_and_fails_in_ci(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(shutil, "which", lambda _: None)
    monkeypatch.delenv("CI", raising=False)
    with pytest.raises(pytest.skip.Exception):
        run_sdk_validator([], tmp_path)
    monkeypatch.setenv("CI", "true")
    with pytest.raises(pytest.fail.Exception):
        run_sdk_validator([], tmp_path)


def _build_interactive_mail_variants() -> list[tuple[str, bytes]]:
    from dataclasses import replace

    from pyracast.method_forecasts.other_figure import (
        Assumption,
        OpenOutageItem,
        ReturnHourStates,
    )
    from pyracast.notifications.presentation import OtherDay
    from tests.support.forecast_report import TODAY, TOMORROW, report_day, report_interval

    h9 = report_interval(9, 10.0)
    h10 = report_interval(10, 12.0)
    h11 = report_interval(11, 8.0)
    k9, k10, k11 = (
        h9.start.astimezone(UTC).isoformat(),
        h10.start.astimezone(UTC).isoformat(),
        h11.start.astimezone(UTC).isoformat(),
    )
    other_day = OtherDay(
        Assumption.OUTAGE_OVER,
        report_day(
            TOMORROW,
            total=36.0,
            intervals=(
                report_interval(9, 12.0),
                report_interval(10, 14.0),
                report_interval(11, 10.0),
            ),
        ),
    )
    one_states = ReturnHourStates(
        outages=(OpenOutageItem(effect="stations_out", stations_out=(1,)),),
        hourly_states=({k9: 12.0, k10: 14.0, k11: 10.0}, {k9: 10.0, k10: 12.0, k11: 8.0}),
    )
    three_states = ReturnHourStates(
        outages=(
            OpenOutageItem(effect="stations_out", stations_out=(1, 2, 3, 4, 5, 6, 7, 8)),
            OpenOutageItem(effect="stations_out", stations_out=(1, 2, 3, 4, 5, 6, 7, 8)),
            OpenOutageItem(effect="plant_stopped"),
        ),
        hourly_states=tuple({k9: 12.0 - m, k10: 14.0 - m, k11: 10.0 - m} for m in range(8)),
    )
    one_day = replace(
        report_day(TOMORROW, total=30.0, intervals=(h9, h10, h11)),
        other=other_day,
        return_hours=one_states,
    )
    three_day = replace(one_day, return_hours=three_states)
    with translation.override("tr"):
        return [
            ("interactive-1-tr", build_workbook(forecast_report(report_day(TODAY), one_day))),
            (
                "interactive-3-long-tr",
                build_workbook(forecast_report(report_day(TODAY), three_day)),
            ),
        ]


def test_mail_outage_and_clock_change_variants_pass_the_standard_rules(tmp_path: Path) -> None:
    from dataclasses import replace

    profile = SERVER_BUILDERS["server:mail"][2]
    interactive_profile = replace(profile, allow_formulas=True)
    paths: list[Path] = []
    for label, raw in _build_server_mail_variants():
        assert evaluate_own_rules(raw, profile) == {}, label
        path = tmp_path / f"mail_{label}.xlsx"
        path.write_bytes(raw)
        paths.append(path)
    for label, raw in _build_interactive_mail_variants():
        assert evaluate_own_rules(raw, interactive_profile) == {}, label
        with ZipFile(BytesIO(raw)) as archive:
            wb_xml = archive.read("xl/workbook.xml").decode()
            assert 'state="veryHidden"' in wb_xml
        path = tmp_path / f"mail_{label}.xlsx"
        path.write_bytes(raw)
        paths.append(path)
    sdk_errors = run_sdk_validator(paths, tmp_path / "validator")
    assert all(not errs for errs in sdk_errors.values()), sdk_errors


TRIAL_SAMPLES: tuple[tuple[Language, Path], ...] = (
    ("en", ROOT / "web" / "public" / "samples" / "pyracast-30-day-trial.xlsx"),
    ("tr", ROOT / "web" / "public" / "samples" / "pyracast-30-gun-deneme.xlsx"),
)
TRIAL_PROFILE = Profile(
    font_sizes=frozenset({11.0, 12.0, 14.0}),
    header_sheets=frozenset({1}),
    repeat_header_sheets=frozenset({1}),
    allow_formulas=True,
    allowed_formulas=ALLOWED_TRIAL_FORMULAS,
)


def test_published_trial_workbooks_match_generator_and_pass_gate() -> None:
    for language, sample_path in TRIAL_SAMPLES:
        assert sample_path.is_file(), f"Missing published trial file: {sample_path}"
        published = sample_path.read_bytes()
        generated = trial_workbook(language)
        assert published == generated, f"{sample_path.name} differs from trial_workbook"
        assert evaluate_own_rules(published, TRIAL_PROFILE) == {}, sample_path.name
        # The narrow return-hour formula profile must reject trial formulas.
        return_hour_only = Profile(
            font_sizes=frozenset({11.0, 12.0, 14.0}),
            header_sheets=frozenset({1}),
            repeat_header_sheets=frozenset({1}),
            allow_formulas=True,
        )
        assert "text_cells_are_text" in evaluate_own_rules(published, return_hour_only)

    # Disallowed formulas (volatile / IFERROR) and missing caches fail the trial profile.
    en_bytes = TRIAL_SAMPLES[0][1].read_bytes()
    with ZipFile(BytesIO(en_bytes)) as archive:
        sheet1 = archive.read("xl/worksheets/sheet1.xml").decode()
    volatile = rewrite_zip(
        en_bytes,
        {
            "xl/worksheets/sheet1.xml": re.sub(
                r"<f>\$K\$4</f>", "<f>TODAY()</f>", sheet1, count=1
            ).encode()
        },
    )
    assert "text_cells_are_text" in evaluate_own_rules(volatile, TRIAL_PROFILE)
    missing_cache = rewrite_zip(
        en_bytes,
        {
            "xl/worksheets/sheet1.xml": re.sub(
                r"<f>\$K\$4</f><v>0</v>", "<f>$K$4</f><v/>", sheet1, count=1
            ).encode()
        },
    )
    assert "text_cells_are_text" in evaluate_own_rules(missing_cache, TRIAL_PROFILE)
