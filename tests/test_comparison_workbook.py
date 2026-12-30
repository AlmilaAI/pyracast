import json
from dataclasses import replace
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from io import BytesIO
from pathlib import Path
from typing import Any
from zipfile import ZipFile
from zoneinfo import ZoneInfo

import pytest
from django.contrib.auth.models import User
from django.test import Client
from django.utils import translation
from openpyxl import Workbook, load_workbook
from openpyxl.worksheet.worksheet import Worksheet

from pyracast.accounts.models import Membership, Tenant, WorkspaceRole
from pyracast.metering.models import (
    EpiasConnection,
    OfficialScheduleHour,
    OfficialScheduleMapping,
    OfficialScheduleSnapshot,
    OfficialScheduleUnit,
)
from pyracast.metering.official_schedules import official_schedule_hours, production_plant_code
from pyracast.plants.comparison_workbook import comparison_workbook
from pyracast.plants.display_units import display_units_for
from pyracast.plants.models import (
    LicenceKind,
    MeasurementBasis,
    ProductionObservation,
    RegimeOrigin,
    SellerKind,
)
from pyracast.plants.performance import ComparedInterval, ComparisonResult
from pyracast.plants.plan_comparison import PlanForecastMatch
from pyracast.plants.regime import InitialRegime, declare_initial_regime
from pyracast.regions.models import Region
from tests.support.comparison_result import synthetic_result
from tests.support.domain import NOW
from tests.support.invariants import stored_again
from tests.support.method_issues import FACTS, enrol_capacity
from tests.support.official_schedule import stored_snapshot
from tests.support.production_changes import provider
from tests.support.provisional_measurements import acquisition
from tests.support.series_reads import (
    HOUR,
    SeriesReads,
    company_plan,
    local_day,
    official_day,
    official_mapping,
    plan_day_start,
    retrospective_plan_issue,
)
from tests.support.series_reads import series_reads_fixture as series_reads_fixture
from tests.support.workspace_isolation import record_plan_receipt

ZONE = ZoneInfo("Europe/Istanbul")
MIME = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


PRIVATE_MARKERS = (
    "91000000",
    "92000000",
    "private-meter-",
    "dispatch-sheet-1",
    *(str(i) * 64 for i in (1, 2, 4, 5)),
)


def _rows(sheet: Worksheet) -> list[tuple[Any, ...]]:
    return list(sheet.values)


def _days_table(sheet: Worksheet) -> tuple[int, tuple[Any, ...], list[tuple[Any, ...]]]:
    all_rows = _rows(sheet)
    return 1, all_rows[0], [row for row in all_rows[1:] if row and row[0] is not None]


def _about_facts(sheet: Worksheet) -> dict[str, Any]:
    return {str(row[0]): row[1] for row in _rows(sheet)[1:] if row and row[0] is not None}


@pytest.mark.parametrize(
    ("language", "interval_minutes", "error", "total", "average", "forecast_time", "production"),
    [
        (
            "tr",
            60,
            "saatlik hata",
            "toplam",
            "ortalama",
            "Tahmin saati",
            "Karş\u0131laşt\u0131r\u0131lan saatlerde üretim",
        ),
        (
            "tr",
            15,
            "15 dakikal\u0131k hata",
            "toplam",
            "ortalama",
            "Tahmin saati",
            "Karş\u0131laşt\u0131r\u0131lan çeyrek saatlerde üretim",
        ),
        (
            "en",
            60,
            "hourly error",
            "total",
            "average",
            "Forecast time",
            "Production in compared hours",
        ),
        (
            "en",
            15,
            "15-minute error",
            "total",
            "average",
            "Forecast time",
            "Production in compared quarter hours",
        ),
    ],
)
def test_summary_names_each_error_and_the_forecast_time_only_when_chosen(
    language: str,
    interval_minutes: int,
    error: str,
    total: str,
    average: str,
    forecast_time: str,
    production: str,
) -> None:
    start = datetime(2026, 11, 11, 9, tzinfo=UTC)
    third = Decimal(1) / Decimal(3)
    hour = ComparedInterval(
        start=start,
        end=start + timedelta(minutes=interval_minutes),
        actual_energy_mwh=Decimal(1),
        forecast_energy_mwh=Decimal(1) + third,
        planned_energy_mwh=Decimal(1),
        forecast_error_mwh=-third,
        plan_error_mwh=Decimal(0),
        lower_error="plan",
        provisional_production=False,
        outage=False,
        curtailed=False,
        scored=True,
    )
    single_day = synthetic_result(
        day=start.date(),
        timezone_name="Europe/Istanbul",
        interval_minutes=interval_minutes,
        hours=(hour,),
        forecast_slot_at=None,
    )
    result = replace(
        single_day,
        days=(replace(single_day.days[0], plan_state="paired"),),
        plan_state="paired",
        plan_error_total_mwh=Decimal(0),
        plan_error_average_mwh=Decimal(0),
    )

    def summary(data: ComparisonResult) -> dict[str, Any]:
        with translation.override(language):
            book = load_workbook(BytesIO(comparison_workbook(data)))
        try:
            days_sheet, _, about_sheet = book.worksheets
            assert about_sheet.column_dimensions["A"].width == 40
            assert f"{production} (MWh)" in _days_table(days_sheet)[1]
            return _about_facts(about_sheet)
        finally:
            book.close()

    automatic = summary(result)
    assert [label for label in automatic if error in label] == [
        f"{name} {error}, {figure} (MWh)"
        for name in (
            "Tahmin" if language == "tr" else "Forecast",
            "KGÜP" if language == "tr" else "KGÜP (production plan)",
        )
        for figure in (total, average)
    ]
    assert automatic[
        f"{'Tahmin' if language == 'tr' else 'Forecast'} {error}, {average} (MWh)"
    ] == pytest.approx(1 / 3, abs=1e-12)
    assert automatic[f"{production} (MWh)"] == 1
    assert not {forecast_time, "Unit", "Birim"} & automatic.keys()
    assert summary(replace(result, forecast_time="09:50"))[forecast_time] == "09:50"


@pytest.fixture(params=["MWh", "kWh"])
def market_day(
    series_reads: SeriesReads, request: pytest.FixtureRequest
) -> tuple[SeriesReads, str]:
    read = series_reads
    if request.param == "kWh":
        declare_initial_regime(
            read.system.member,
            read.plant,
            read.system.region,
            InitialRegime(
                licence_kind=LicenceKind.UNLICENSED,
                seller=SellerKind.INCUMBENT_SUPPLIER,
                feeds_consumer_at_connection_point=False,
            ),
            local_day(-10),
            origin=RegimeOrigin.WORKSPACE,
        )
    start = plan_day_start(read, -1)
    read.issue(-1, issued_at=start - 13 * HOUR, power_mw=9)
    retrospective_plan_issue(read, -1, time(10), power_mw=6)
    provider(read.system, read.plant)
    company_plan(read, -1, {12: 14}, priced=True)
    official_mapping(read, MeasurementBasis.NET_EXPORT)
    viewer = User.objects.create_user("plan-reader")
    Membership.objects.create(tenant=read.system.tenant, user=viewer)
    return read, request.param


def _publish_day(read: SeriesReads, index: int) -> tuple[datetime, ...]:
    config = read.plant.current_configuration
    assert config is not None
    connection = EpiasConnection.objects.get(plant=read.plant)
    start = plan_day_start(read, -1)
    collected = NOW - timedelta(hours=4 - index, minutes=17)
    meter = acquisition(
        (config, connection),
        day=local_day(-1),
        minute=index,
        pk=910000001 + index,
        values=["8"] * 24,
        collected_at=collected,
        available_at=collected + timedelta(minutes=2),
        raw_payload={"reference": f"private-meter-{index}"},
        content_sha256=str(index + 1) * 64,
    )
    mapping = OfficialScheduleMapping.objects.get(plant=read.plant)
    plan = OfficialScheduleSnapshot.objects.create(
        pk=920000001 + index,
        mapping=mapping,
        target_date=local_day(-1),
        retrieved_at=NOW - timedelta(hours=2 - index, minutes=9),
        content_sha256=str(index + 4) * 64,
    )
    OfficialScheduleHour.objects.bulk_create(
        OfficialScheduleHour(
            snapshot=plan,
            interval_start=start + hour * HOUR,
            planned_mwh=Decimal(12 if hour == 12 else 0),
        )
        for hour in range(24)
    )
    record_plan_receipt(plan)
    assert OfficialScheduleSnapshot.objects.filter(mapping=mapping).count() == index + 1
    assert {
        row.retrieved_at
        for row in official_schedule_hours(read.plant, start, start + 24 * HOUR, known_by=NOW)
    } == {plan.retrieved_at}
    return meter.collected_at, meter.available_at, plan.retrieved_at


def _market_read(read: SeriesReads, endpoint: str, language: str, **params: str) -> bytes:
    date_string = local_day(-1).isoformat()
    response = read.client.get(
        read.path(endpoint),
        {"start_date": date_string, "end_date": date_string, **params},
        headers={"Accept-Language": language},
    )
    assert response.status_code == 200, response.content[:200]
    assert response.headers["Cache-Control"] == "private, no-store"
    assert "ETag" not in response.headers
    assert "Last-Modified" not in response.headers
    for marker in PRIVATE_MARKERS:
        assert marker not in str(response.headers)
        assert marker.encode() not in response.content
    return response.content


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("language", ["en", "tr"])
@pytest.mark.parametrize("endpoint", ["production", "performance"])
def test_equal_meter_and_plan_publications_keep_customer_answers(
    market_day: tuple[SeriesReads, str], language: str, endpoint: str
) -> None:
    read, unit = market_day
    answers = []
    for index in range(2):
        _publish_day(read, index)
        results = []
        for user in (read.system.member, User.objects.get(username="plan-reader")):
            read.client.force_login(user)
            body = _market_read(read, endpoint, language)
            if endpoint == "production":
                intervals = json.loads(body)["intervals"]
                assert len(intervals) == 24
                for row in intervals:
                    assert row["provider_originals"] == [
                        {
                            "starts_at": row["starts_at"],
                            "ends_at": row["ends_at"],
                            "energy_mwh": 8,
                            "source_kind": "realtime_generation",
                            "quality": "valid",
                            "provisional": True,
                        }
                    ]
            else:
                result = json.loads(body)
                assert result["display_units"]["energy"] == unit
                assert result["plan_state"] == "paired"
                assert result["days"][0]["hours"]
                assert "retrieved_at" not in str(result)
                assert "financial_scenario" not in str(result)
            results.append(body)
        answers.append(results)
    assert answers[0] == answers[1]


def _report_contents(
    workbook: Workbook, data: bytes, private_times: tuple[datetime, ...]
) -> list[tuple[str, list[tuple[Any, ...]]]]:
    wall_times = {moment.astimezone(ZONE).replace(tzinfo=None) for moment in private_times}
    for sheet in workbook:
        for row in sheet:
            for cell in row:
                assert cell.value not in wall_times
                assert cell.comment is None
    with ZipFile(BytesIO(data)) as archive:
        xml = b"\n".join(archive.read(path) for path in archive.namelist()).decode()
        for marker in (
            "Plan retrieval time",
            "Plan\u0131n al\u0131nd\u0131ğ\u0131 zaman",
            *PRIVATE_MARKERS,
            *(moment.isoformat()[:16] for moment in private_times),
        ):
            assert marker not in xml
    return [(sheet.title, list(sheet.values)) for sheet in workbook]


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("language", ["en", "tr"])
def test_export_keeps_only_two_sheets_and_never_leaks_private_timestamps(
    market_day: tuple[SeriesReads, str], language: str
) -> None:
    read, unit = market_day
    exports = []
    private_times: tuple[datetime, ...] = ()
    for index in range(2):
        private_times += _publish_day(read, index)
        reports = []
        for user in (read.system.member, User.objects.get(username="plan-reader")):
            read.client.force_login(user)
            data = _market_read(read, "performance/export", language)
            workbook = load_workbook(BytesIO(data))
            try:
                reports.append(_report_contents(workbook, data, private_times))
                expected_sheets = (
                    ["Günler", "Saatler", "Bilgi"]
                    if language == "tr"
                    else ["Days", "Hours", "About"]
                )
                assert workbook.sheetnames == expected_sheets
                days_sheet, hours_sheet, about_sheet = workbook.worksheets
                assert not days_sheet.tables
                assert not hours_sheet.tables
                assert not about_sheet.tables
                headers = [str(cell.value or "") for cell in hours_sheet[1]]
                kgup_col = headers.index(f"KGÜP ({unit})")
                scale = 1000 if unit == "kWh" else 1
                noon_row = next(
                    row
                    for row in hours_sheet.iter_rows(min_row=2, values_only=True)
                    if row[1] == datetime.combine(local_day(-1), time(12))
                )
                assert noon_row[kgup_col] == 12 * scale
            finally:
                workbook.close()
        exports.append(reports)
    assert exports[0] == exports[1]


def test_unlicensed_kwh_workbook_scales_full_precision_decimal_cells() -> None:
    day = NOW.date()
    start = datetime.combine(day, time(10), tzinfo=UTC)
    units = display_units_for(0.5086, "unlicensed")
    result = synthetic_result(
        day=day,
        timezone_name="UTC",
        units=units,
        forecast_slot_at=NOW,
        hours=(
            ComparedInterval(
                start=start,
                end=start + HOUR,
                actual_energy_mwh=Decimal("0.2004"),
                forecast_energy_mwh=Decimal("0.2508"),
                planned_energy_mwh=None,
                forecast_error_mwh=Decimal("-0.0504"),
                plan_error_mwh=None,
                lower_error=None,
                provisional_production=False,
                outage=False,
                curtailed=False,
                scored=True,
            ),
        ),
    )
    wb = load_workbook(BytesIO(comparison_workbook(result)))
    try:
        assert wb.sheetnames == ["Days", "Hours", "About"]
        _days_sheet, hours_sheet, about_sheet = wb.worksheets
        assert "Forecast hourly error, total (kWh)" in _about_facts(about_sheet)
        assert hours_sheet["D2"].value == pytest.approx(200.4)
        assert hours_sheet["E2"].value == pytest.approx(250.8)
        assert hours_sheet["F2"].value == pytest.approx(-50.4)
        assert hours_sheet["D2"].number_format == units.excel_hourly_format
    finally:
        wb.close()


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("language", ["en", "tr"])
def test_automatic_workbook_exports_summary_days_and_hours_with_official_kgup(
    series_reads: SeriesReads, language: str
) -> None:
    read = series_reads
    target = local_day(-3)
    incomplete_day = local_day(-1)
    slot = datetime.combine(local_day(-4), time(8, 50), ZONE)
    closest_power_mw = 2
    meter_hour_mwh = 1
    planned_hour_mwh = Decimal(3)
    read.issue(-3, issued_at=slot, power_mw=closest_power_mw)
    read.issue(-3, issued_at=slot + timedelta(hours=1), power_mw=6)
    read.issue(-2, issued_at=slot + timedelta(days=1), power_mw=4)
    read.issue(-1, issued_at=slot + timedelta(days=2), power_mw=2)
    read.issue(-1, issued_at=slot + timedelta(days=2, hours=1), power_mw=5)
    for offset in (-3, -2, -1):
        read.meter(offset, energy_mwh=meter_hour_mwh)
    gap = datetime.combine(incomplete_day, time(12), ZONE)
    ProductionObservation.objects.filter(plant=read.plant, starts_at=gap).delete()
    mapping = OfficialScheduleMapping.objects.create(
        plant=read.plant,
        starts_on=target,
        measurement_basis=MeasurementBasis.NET_EXPORT,
        plant_eic=production_plant_code(read.plant.pk),
    )
    OfficialScheduleUnit.objects.create(
        mapping=mapping, organization_id=17, uevcb_id=29, uevcb_eic="40W0123456789ABC"
    )
    snapshot = stored_snapshot(mapping, target, NOW, digest="a" * 64)
    noon = datetime.combine(target, time(12))
    OfficialScheduleHour.objects.create(
        snapshot=snapshot, interval_start=noon.replace(tzinfo=ZONE), planned_mwh=planned_hour_mwh
    )

    response = read.client.get(
        read.path("performance/export"),
        {"start_date": target.isoformat(), "end_date": incomplete_day.isoformat()},
        headers={"Accept-Language": language},
    )
    assert response.status_code == 200, response.content
    wb = load_workbook(BytesIO(response.content))
    try:
        expected_sheets = (
            ["Günler", "Saatler", "Bilgi"] if language == "tr" else ["Days", "Hours", "About"]
        )
        assert wb.sheetnames == expected_sheets
        daily, hourly, about = wb.worksheets
        header_row_num, day_header, daily_rows = _days_table(daily)
        if language == "tr":
            expected_day_headers = (
                "Tarih",
                "Tahmin saati",
                "Karş\u0131laşt\u0131r\u0131lan saat",
                "Sonuç",
                "Karş\u0131laşt\u0131r\u0131lan saatlerde üretim (MWh)",
                "Tahmin saatlik hata, toplam (MWh)",
                "KGÜP saatlik hata, toplam (MWh)",
                "Tahmin Hata / üretim (%)",
                "KGÜP Hata / üretim (%)",
                "En büyük tahmin fark\u0131",
                "En büyük KGÜP fark\u0131",
                "Geçici",
                "Durum",
            )
            expected_hour_headers = (
                "Tarih",
                "Başlang\u0131ç",
                "Bitiş",
                "Üretim (MWh)",
                "Tahmin (MWh)",
                "Üretim \u2212 tahmin (MWh)",
                "KGÜP (MWh)",
                "Üretim \u2212 KGÜP (MWh)",
                "Durum",
                "Geçici",
                "Tahmin saati",
            )
        else:
            expected_day_headers = (
                "Date",
                "Forecast time",
                "Compared hours",
                "Result",
                "Production in compared hours (MWh)",
                "Forecast hourly error, total (MWh)",
                "KGÜP hourly error, total (MWh)",
                "Forecast Error / production (%)",
                "KGÜP Error / production (%)",
                "Largest forecast difference",
                "Largest KGÜP difference",
                "Provisional",
                "Status",
            )
            expected_hour_headers = (
                "Date",
                "Start",
                "End",
                "Output (MWh)",
                "Forecast (MWh)",
                "Output \u2212 forecast (MWh)",
                "KGÜP (MWh)",
                "Output \u2212 KGÜP (MWh)",
                "Status",
                "Provisional",
                "Forecast time",
            )
        assert day_header == expected_day_headers
        assert _rows(hourly)[0] == expected_hour_headers
        assert daily.cell(header_row_num + 1, 5).number_format == "#,##0.00"
        assert hourly["D2"].number_format == "#,##0.000"
        assert daily.freeze_panes == "A2"
        assert hourly.freeze_panes == "A2"
        assert about.freeze_panes == "A2"

        # Target day (-3) is paired only on noon (1h): fc 2 vs actual 1 => err 1, KGÜP 3 => err 2
        assert daily_rows[0] == (
            datetime.combine(target, time.min),
            slot.replace(tzinfo=None),
            1,
            "Tahmin 1,00 MWh daha yak\u0131n."
            if language == "tr"
            else "Forecast is closer by 1.00 MWh.",
            meter_hour_mwh,
            1,
            2,
            100,
            200,
            "12:00 · \u22121,000 MWh" if language == "tr" else "12:00 · \u22121.000 MWh",
            "12:00 · \u22122,000 MWh" if language == "tr" else "12:00 · \u22122.000 MWh",
            None,
            None,
        )
        # Day -1 has a meter gap at 12:00 -> 10 compared hours, closest is 08:50 (err 10)
        assert daily_rows[2][0] == datetime.combine(incomplete_day, time.min)
        assert daily_rows[2][2] == 10
        assert daily_rows[2][4] == 10 * meter_hour_mwh
        assert daily_rows[2][5] == 10
        assert daily_rows[2][6] is None
        assert daily_rows[2][8] is None

        target_hours = [row for row in _rows(hourly)[1:] if row[0].date() == target]
        [noon_row] = [row for row in target_hours if row[1] == noon]
        assert noon_row[:8] == (
            datetime.combine(target, time.min),
            noon,
            noon + HOUR,
            1,
            2,
            -1,
            3,
            -2,
        )
    finally:
        wb.close()


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    ("language", "titles", "kind", "afterwards"),
    [
        ("en", ["Days", "Hours", "About"], "comparison", "Model forecast"),
        ("tr", ["Günler", "Saatler", "Bilgi"], "karsilastirma", "Model tahmini"),
    ],
)
def test_workbook_contains_daily_and_hourly_values_for_the_applied_range(
    series_reads: SeriesReads,
    language: str,
    titles: list[str],
    kind: str,
    afterwards: str,
    tmp_path: Path,
) -> None:
    read = series_reads
    read.plant.name = "=1+1 Çam"
    read.plant.save(update_fields=["name"])
    slot = datetime.combine(local_day(-3), time(8, 50), ZONE)
    read.issue(-2, slot_at=slot, issued_at=slot, power_mw=8)
    late_slot = slot.replace(hour=9)
    read.issue(-2, slot_at=late_slot, issued_at=late_slot, power_mw=2)
    read.meter(-2, 4, by_hour={12: 0, 13: 10})
    read.retrospective(-3, time(8, 50), power_mw=5)
    read.meter(-3, 2)
    query = {
        "start_date": local_day(-3).isoformat(),
        "end_date": local_day(-1).isoformat(),
        "forecast_time": "08:50",
    }
    [estimated, day, missing] = read.read("performance", **query)["days"]

    response = read.client.get(
        read.path("performance/export"),
        query,
        headers={"Accept": f"{MIME};q=0.9", "Accept-Language": language},
    )
    assert response.status_code == 200
    assert response.headers["Content-Type"] == MIME
    assert response.headers["Content-Language"] == language
    assert "no-store" in response.headers["Cache-Control"]
    assert response.headers["Content-Disposition"] == (
        f'attachment; filename="pyracast-w{read.system.tenant.pk}-tenant-'
        f'p{read.plant.region_id}-1-1-cam-{local_day(-3)}-{local_day(-1)}-{kind}.xlsx"'
    )

    file = tmp_path / f"comparison-{language}.xlsx"
    file.write_bytes(response.content)
    workbook = load_workbook(file)
    try:
        assert workbook.sheetnames == titles
        daily, hourly, about = workbook.worksheets
        header_row_num, _day_header, daily_rows = _days_table(daily)
        assert daily.freeze_panes == "A2"
        assert hourly.freeze_panes == "A2"
        assert about.freeze_panes == "A2"
        assert not daily.tables
        assert not hourly.tables
        assert about["B3"].data_type == "s"
        assert about["B3"].value == "=1+1 Çam"
        assert about["B4"].is_date
        assert about["B5"].is_date
        assert about["B6"].value == (
            "Türkiye saati (UTC+3)" if language == "tr" else "Türkiye time (UTC+3)"
        )
        assert about["B7"].value == "08:50"
        prepared_cell = about.cell(about.max_row, 2)
        assert isinstance(prepared_cell.value, datetime)
        about_rows = dict(_rows(about)[1:])
        assert about_rows[afterwards] == (
            "Modelimiz o gün çalışsaydı ne tahmin ederdi? "  # noqa: RUF001 -- Turkish copy.
            "Bir gün önceki hava tahminleriyle hesaplandı."  # noqa: RUF001 -- Turkish copy.
            if language == "tr"
            else "What would our model have forecast that day? "
            "Calculated with the previous day's weather forecasts."
        )
        assert isinstance(daily.cell(header_row_num + 1, 1).value, datetime)
        assert isinstance(daily.cell(header_row_num + 2, 2).value, datetime)
        assert hourly["A2"].is_date
        assert hourly["B2"].is_date
        assert hourly["C2"].is_date

        first_row, second_row, third_row = daily_rows
        assert first_row[0] == datetime.combine(local_day(-3), time.min)
        assert first_row[1] == afterwards
        assert first_row[2] == estimated["compared_intervals"]
        assert first_row[4] == pytest.approx(estimated["forecast_error_total_mwh"])
        assert second_row[0] == datetime.combine(local_day(-2), time.min)
        assert second_row[1] == slot.replace(tzinfo=None)
        assert second_row[2] == day["compared_intervals"]
        assert second_row[4] == pytest.approx(day["forecast_error_total_mwh"])
        assert missing["reason"] == "production_not_in_yet"
        assert third_row[0] == datetime.combine(local_day(-1), time.min)
        assert third_row[2] == 0
        assert third_row[3] is None
        assert third_row[4] is None
        assert third_row[-1] == (
            "Üretim henüz gelmedi" if language == "tr" else "Production not in yet"
        )

        hours = _rows(hourly)[1:]
        assert len(hours) == len(estimated["hours"]) + len(day["hours"])
        assert any(row[5] == 2 for row in hours)
        assert {row[-1] for row in hours} == {afterwards, slot.replace(tzinfo=None)}
    finally:
        workbook.close()


@pytest.mark.django_db(transaction=True)
def test_viewer_can_export_the_full_past_year_and_other_tenants_cannot(
    series_reads: SeriesReads,
) -> None:
    read = series_reads
    viewer = User.objects.create_user("viewer")
    Membership.objects.create(tenant=read.system.tenant, user=viewer, role=WorkspaceRole.VIEWER)
    client = Client()
    endpoint = read.path("performance/export")
    anonymous = client.get(endpoint, headers={"Accept": MIME})
    assert anonymous.status_code == 401
    assert anonymous.json()["code"] == "not_authenticated"
    assert "Content-Disposition" not in anonymous.headers
    client.force_login(viewer)
    response = client.get(
        endpoint, {"start_date": local_day(-365).isoformat(), "end_date": local_day(-1).isoformat()}
    )
    assert response.status_code == 200
    workbook = load_workbook(BytesIO(response.content))
    try:
        daily, hourly, _about = workbook.worksheets
        _, _, daily_rows = _days_table(daily)
        assert len(daily_rows) == 365
        assert daily_rows[0][0] == datetime.combine(local_day(-365), time.min)
        assert daily_rows[-1][0] == datetime.combine(local_day(-1), time.min)
        assert not hourly.tables
        assert hourly.max_row == 1
    finally:
        workbook.close()

    other_tenant = Tenant.objects.create(name="Other")
    other_region = Region.objects.create(
        tenant=other_tenant, name="Foreign", latitude=0, longitude=0, timezone="UTC"
    )
    foreign = endpoint.replace(f"/regions/{read.system.region.pk}/", f"/regions/{other_region.pk}/")
    absent = client.get(foreign, headers={"Accept": MIME})
    assert absent.status_code == 404
    assert absent.json()["code"] == "not_found"
    other_member = User.objects.create_user("other")
    Membership.objects.create(tenant=other_tenant, user=other_member, role=WorkspaceRole.ADMIN)
    client.force_login(other_member)
    forbidden = client.get(endpoint, headers={"Accept": MIME})
    assert forbidden.status_code == 403
    assert forbidden.json()["code"] == "membership_required"
    assert "Content-Disposition" not in forbidden.headers


@pytest.mark.django_db(transaction=True)
def test_workbook_keeps_dates_earlier_than_excels_epoch_readable(series_reads: SeriesReads) -> None:
    first_excel_day = date(1900, 1, 1)
    earliest = replace(FACTS[0], first_day=first_excel_day - timedelta(days=1))
    enrol_capacity(series_reads.plant, series_reads.system.admin, NOW, (earliest, *FACTS[1:]))
    offset = (first_excel_day - local_day(0)).days
    slot = datetime.combine(first_excel_day - timedelta(days=1), time(8, 50), ZONE)
    series_reads.issue(offset, slot_at=slot, issued_at=slot, power_mw=5)
    series_reads.meter(offset, 2)

    response = series_reads.client.get(
        series_reads.path("performance/export"),
        {"start_date": "1899-12-31", "end_date": "1900-01-01"},
        headers={"Accept-Language": "en"},
    )
    assert response.status_code == 200
    wb = load_workbook(BytesIO(response.content))
    try:
        daily, hourly, _about = wb.worksheets
        _, _, daily_rows = _days_table(daily)
        assert daily_rows[0][0] == "1899-12-31"
        assert daily_rows[1][0] == datetime(1900, 1, 1)
        assert daily_rows[1][1] == "1899-12-31T08:50:00"
        assert hourly["A2"].is_date
        assert hourly["B2"].is_date
        assert hourly.cell(2, hourly.max_column).value == "1899-12-31T08:50:00"
    finally:
        wb.close()


@pytest.mark.parametrize(
    ("day", "first_start", "boundaries", "offsets"),
    [
        (
            date(2026, 10, 25),
            datetime(2026, 10, 24, 23, tzinfo=UTC),
            (1, 2, 2, 3),
            ((None, "+02:00"), ("+02:00", "+01:00"), ("+01:00", None)),
        ),
        (
            date(2026, 3, 29),
            datetime(2026, 3, 28, 23, tzinfo=UTC),
            (0, 1, 3, 4),
            ((None, None), ("+01:00", "+02:00"), (None, None)),
        ),
    ],
)
def test_workbook_displays_offsets_at_clock_changes_with_native_dates(
    day: date,
    first_start: datetime,
    boundaries: tuple[int, ...],
    offsets: tuple[tuple[str | None, str | None], ...],
) -> None:
    starts = [first_start + index * HOUR for index in range(3)]
    result = synthetic_result(
        day=day,
        timezone_name="Europe/Berlin",
        plant_name="Berlin",
        forecast_slot_at=starts[-1],
        hours=tuple(
            ComparedInterval(
                start=s,
                end=s + HOUR,
                actual_energy_mwh=Decimal("1"),
                forecast_energy_mwh=Decimal("2"),
                planned_energy_mwh=None,
                forecast_error_mwh=Decimal("-1"),
                plan_error_mwh=None,
                lower_error=None,
                provisional_production=False,
                outage=False,
                curtailed=False,
                scored=True,
            )
            for s in starts
        ),
    )
    wb = load_workbook(BytesIO(comparison_workbook(result)))
    try:
        daily, hourly, about = wb.worksheets
        assert _about_facts(about)["Time zone"] in {"UTC+2 / UTC+1", "UTC+1 / UTC+2"}
        header_row_num, _, _ = _days_table(daily)
        slot_cell = daily.cell(header_row_num + 1, 2)
        hour_slot_cell = hourly.cell(2, hourly.max_column)
        last_start_hour = boundaries[-2]
        assert (
            slot_cell.value == hour_slot_cell.value == datetime.combine(day, time(last_start_hour))
        )
        forecast_offset = offsets[-1][0]
        forecast_suffix = f'" (UTC{forecast_offset})"' if forecast_offset else ""
        assert (
            slot_cell.number_format
            == hour_slot_cell.number_format
            == f"dd mmm yyyy hh:mm{forecast_suffix}"
        )
        for row_index, (start_hour, end_hour, offset_pair) in enumerate(
            zip(boundaries[:-1], boundaries[1:], offsets, strict=True), 2
        ):
            assert hourly[f"A{row_index}"].is_date
            assert hourly[f"A{row_index}"].value == datetime.combine(day, time.min)
            assert hourly[f"A{row_index}"].number_format == "dd mmm yyyy"
            for column, wall_hour, offset in zip(
                ("B", "C"), (start_hour, end_hour), offset_pair, strict=True
            ):
                cell = hourly[f"{column}{row_index}"]
                assert cell.is_date
                assert cell.value == datetime.combine(day, time(wall_hour))
                suffix = f'" (UTC{offset})"' if offset else ""
                assert cell.number_format == f"hh:mm{suffix}"
    finally:
        wb.close()


def test_workbook_preserves_the_offset_as_iso_text_at_a_historical_clock_change() -> None:
    day = date(1883, 11, 18)
    start = datetime(1883, 11, 18, 16, 59, tzinfo=UTC)
    result = synthetic_result(
        day=day,
        timezone_name="America/New_York",
        plant_name="New York",
        forecast_slot_at=start,
        hours=(
            ComparedInterval(
                start=start,
                end=start + HOUR,
                actual_energy_mwh=None,
                forecast_energy_mwh=Decimal("2"),
                planned_energy_mwh=None,
                forecast_error_mwh=None,
                plan_error_mwh=None,
                lower_error=None,
                provisional_production=False,
                outage=False,
                curtailed=False,
                scored=False,
            ),
        ),
    )
    wb = load_workbook(BytesIO(comparison_workbook(result)))
    try:
        daily, hourly, _about = wb.worksheets
        header_row_num, _, _ = _days_table(daily)
        slot_cell = daily.cell(header_row_num + 1, 2)
        hour_slot_cell = hourly.cell(2, hourly.max_column)
        assert hourly["A2"].value == "1883-11-18"
        assert (
            slot_cell.value
            == hourly["B2"].value
            == hour_slot_cell.value
            == "1883-11-18T12:02:58-04:56:02"
        )
        assert hourly["C2"].value == "1883-11-18T12:59:00-05:00"
        assert slot_cell.data_type == hourly["B2"].data_type == hourly["C2"].data_type == "s"
    finally:
        wb.close()


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    "query",
    [
        {"start_date": "2026-11-06"},
        {"forecast_time": "08:50"},
        {"kind": "daily"},
        {"plan_mode": "automatic"},
        {"plan_source": "company"},
    ],
)
def test_workbook_applies_comparison_request_validation(
    series_reads: SeriesReads, query: dict[str, str]
) -> None:
    response = series_reads.client.get(
        series_reads.path("performance/export"), query, headers={"Accept": MIME}
    )
    assert response.status_code == 400
    assert response.json()["code"] == "invalid_request"
    assert "Content-Disposition" not in response.headers


@pytest.mark.django_db(transaction=True)
def test_comparison_identifies_the_workspace_and_sanitizes_formula_text(
    series_reads: SeriesReads,
) -> None:
    read = series_reads
    tenant = read.system.tenant
    tenant.name = "=Delta\u202e"
    tenant.save(update_fields=["name"])
    read.plant.name = "=1+1 Çam\x01"
    read.plant.save(update_fields=["name"])
    first, last = local_day(-2), local_day(-1)
    read.retrospective(-2, time(8, 50))
    read.meter(-2)
    read.issue(-1, issued_at=plan_day_start(read, -1) - 12 * HOUR, power_mw=10)
    read.meter(-1, 8)
    query = {"start_date": str(first), "end_date": str(last)}
    data = read.read("performance", **query)
    assert data["workspace_name"] == tenant.name
    assert data["tenant_id"] == tenant.pk
    assert data["region_id"] == read.plant.region_id
    for language, kind in [("en", "comparison"), ("tr", "karsilastirma")]:
        response = read.client.get(
            read.path("performance/export"), query, headers={"Accept-Language": language}
        )
        stem = f"pyracast-w{tenant.pk}-delta-p{read.plant.region_id}-1-1-cam"
        assert (
            response["Content-Disposition"]
            == f'attachment; filename="{stem}-{first}-{last}-{kind}.xlsx"'
        )
        book = load_workbook(BytesIO(response.content))
        try:
            assert len(book.worksheets) == 3
            about = book.worksheets[2]
            assert about["B2"].value == "=Delta"
            assert about["B3"].value == "=1+1 Çam"
            assert about["B2"].data_type == about["B3"].data_type == "s"
            assert about["B2"].value in str(book.properties.title)
            assert about["B3"].value in str(book.properties.title)
            assert f"(#{tenant.pk})" not in str(book.properties.title)
            assert f"(#{read.plant.region_id})" not in str(book.properties.title)
        finally:
            book.close()


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("language", ["en", "tr"])
def test_comparison_exports_keep_a_complete_day_until_its_correction(
    series_reads: SeriesReads, language: str
) -> None:
    read = series_reads
    config = read.plant.current_configuration
    assert config is not None
    pair = config, provider(read.system, read.plant)
    target = local_day(-2)
    read.issue(-2, issued_at=plan_day_start(read, -2) - 13 * HOUR, power_mw=9)
    dates = {"start_date": target.isoformat(), "end_date": target.isoformat()}
    viewer = User.objects.create_user("comparison-reader")
    Membership.objects.create(tenant=read.system.tenant, user=viewer)
    client = Client()
    client.force_login(viewer)
    for minute, values in enumerate((["1.5"] * 24, ["0"], [], ["2.25"] * 24)):
        acquisition(
            pair,
            "settlement_injection",
            day=target,
            minute=minute,
            complete=len(values) == 24,
            values=list(values),
        )
        expected = 2.25 if minute == 3 else 1.5
        for reader in (client, read.client):
            response = reader.get(
                read.path("performance/export"), dates, headers={"Accept-Language": language}
            )
            assert response.status_code == 200
            workbook = load_workbook(BytesIO(response.content))
            try:
                assert len(workbook.worksheets) == 3
                daily, hourly, about = workbook.worksheets
                assert [row[3] for row in _rows(hourly)[1:]] == [expected] * 11
                content = str([_rows(daily), _rows(hourly), _rows(about)]).lower()
                assert all(
                    term not in content
                    for term in (
                        "epias",
                        "solcast",
                        "open-blend",
                        "settlement_injection",
                        "manual-over",
                    )
                )
            finally:
                workbook.close()


@pytest.mark.django_db(transaction=True)
def test_comparison_workbook_uses_hourly_decimals_and_full_precision(
    series_reads: SeriesReads,
) -> None:
    read = series_reads
    mapping = official_mapping(read, MeasurementBasis.NET_EXPORT)
    target = local_day(-1)
    read.meter(-1, 0, by_hour={12: 1.234})
    read.issue(-1, issued_at=plan_day_start(read, -1) - 13 * HOUR, power_mw=0, by_hour={12: 1.240})
    official_day(read, mapping, -1, energy={12: Decimal("1.230")})
    noon = datetime.combine(target, time(12))

    response = read.client.get(
        read.path("performance/export"),
        {"start_date": target.isoformat(), "end_date": target.isoformat()},
        headers={"Accept-Language": "en"},
    )
    assert response.status_code == 200, response.content
    book = load_workbook(BytesIO(response.content))
    try:
        assert book.sheetnames == ["Days", "Hours", "About"]
        daily, hourly, _about = book.worksheets
        header_row_num, _, _ = _days_table(daily)
        assert daily.cell(header_row_num + 1, 5).number_format == "#,##0.00"
        hourly_rows = list(hourly.iter_rows(min_row=2))
        [noon_cells] = [cells for cells in hourly_rows if cells[1].value == noon]
        assert [cell.value for cell in noon_cells[3:8]] == [
            pytest.approx(1.234),
            pytest.approx(1.24),
            pytest.approx(-0.006),
            pytest.approx(1.23),
            pytest.approx(0.004),
        ]
        assert {cell.number_format for cell in (noon_cells[3], noon_cells[4], noon_cells[6])} == {
            "#,##0.000"
        }
        assert {cell.number_format for cell in noon_cells[5:8:2]} == {
            "+#,##0.000;-#,##0.000;#,##0.000"
        }
        assert [cell.hyperlink.location for cell in daily[2] if cell.hyperlink] == [
            f"'Hours'!F{noon_cells[0].row}",
            f"'Hours'!H{noon_cells[0].row}",
        ]
    finally:
        book.close()


def _seed_quarter_day_for_workbook(
    read: SeriesReads,
    offset: int,
    *,
    meter_quarter_mwh: Decimal = Decimal("1.000000"),
    forecast_quarter_mwh: float = 1.25,
    by_hour_meter: dict[int, Decimal] | None = None,
    by_hour_forecast: dict[int, float] | None = None,
) -> Any:
    from copy import deepcopy

    from pyracast.local_time import local_day_bounds

    config = read.plant.current_configuration
    assert config is not None
    start, end = local_day_bounds(local_day(offset), config.timezone)
    step = timedelta(minutes=15)
    count = int((end - start) // step)
    ProductionObservation.objects.bulk_create(
        ProductionObservation(
            plant=read.plant,
            configuration=config,
            measurement_basis=config.measurement_basis,
            code_run=config.code_run,
            starts_at=start + idx * step,
            ends_at=start + (idx + 1) * step,
            energy_mwh=(
                by_hour_meter.get(idx // 4, Decimal("0.000000")) / Decimal(4)
                if by_hour_meter is not None
                else meter_quarter_mwh
            ),
            quality="valid",
            source="meter",
            recorded_by=read.system.member,
        )
        for idx in range(count)
    )
    if by_hour_forecast is not None:
        issue = read.issue(
            offset, issued_at=start - 13 * HOUR, power_mw=0, by_hour=by_hour_forecast
        )
    else:
        issue = read.issue(offset, issued_at=start - 13 * HOUR, power_mw=forecast_quarter_mwh * 4)
    assert issue.payloads is not None
    hourly = deepcopy(issue.payloads["60"])
    quarter_payload = deepcopy(hourly)
    quarter_payload["resolution_minutes"] = 15
    quarter_payload["intervals"] = [
        {
            "start": (start + idx * step).isoformat(),
            "end": (start + (idx + 1) * step).isoformat(),
            "mean_power_mw": (
                by_hour_forecast.get(idx // 4, 0.0)
                if by_hour_forecast is not None
                else forecast_quarter_mwh * 4.0
            ),
            "energy_mwh": (
                by_hour_forecast.get(idx // 4, 0.0) / 4.0
                if by_hour_forecast is not None
                else forecast_quarter_mwh
            ),
            "partial_energy_mwh": (
                by_hour_forecast.get(idx // 4, 0.0) / 4.0
                if by_hour_forecast is not None
                else forecast_quarter_mwh
            ),
            "coverage_fraction": 1.0,
            "complete": True,
            "quality_flags": [],
        }
        for idx in range(count)
    ]
    stored_again(
        issue,
        payloads={"15": quarter_payload, "60": hourly},
        outage_scenarios={"15": None, "60": None},
    )
    return issue


@pytest.mark.django_db(transaction=True)
def test_quarter_plant_workbook_uses_15_minutes_without_plan_and_hours_with_plan(
    series_reads: SeriesReads,
) -> None:
    from pyracast.accounts.authorization import Member
    from pyracast.plants.operations import set_plant_forecast_interval

    read = series_reads
    set_plant_forecast_interval(
        Member(read.system.member),
        read.system.tenant.pk,
        read.system.region.pk,
        read.plant.pk,
        15,
    )
    read.plant.refresh_from_db()

    daylight_hours = range(7, 18)
    _seed_quarter_day_for_workbook(
        read,
        -1,
        by_hour_meter={h: Decimal("1.234") for h in daylight_hours},
        by_hour_forecast={h: 1.248 if h == 10 else 1.236 for h in daylight_hours},
    )

    # Without an official KGÜP link -> 15-minute workbook ("Days", "15 minutes", "About")
    for lang, expected_sheets in (
        ("en", ["Days", "15 minutes", "About"]),
        ("tr", ["Günler", "15 dakika", "Bilgi"]),
    ):
        resp = read.client.get(
            read.path("performance/export"),
            {"start_date": local_day(-1).isoformat(), "end_date": local_day(-1).isoformat()},
            headers={"Accept-Language": lang},
        )
        assert resp.status_code == 200
        book = load_workbook(BytesIO(resp.content))
        try:
            assert book.sheetnames == expected_sheets
            q_sheet = book.worksheets[1]
            q_rows = list(q_sheet.iter_rows(min_row=2, values_only=True))
            assert len(q_rows) == 42
            assert q_rows[0][3:6] == (0.3085, 0.309, 0)
            peaks = [idx for idx, row in enumerate(q_rows, start=2) if row[5] == -0.003]
            assert len(peaks) == 4
            [link] = [c.hyperlink for c in book.worksheets[0][2] if c.hyperlink]
            assert link.location == f"'{expected_sheets[1]}'!F{peaks[0]}"
        finally:
            book.close()

    # With an official KGÜP link -> hourly workbook ("Days", "Hours", "About") with KGÜP columns
    mapping = official_mapping(read, MeasurementBasis.NET_EXPORT)
    official_day(read, mapping, -1, energy={h: Decimal("1.227") for h in daylight_hours})
    resp = read.client.get(
        read.path("performance/export"),
        {"start_date": local_day(-1).isoformat(), "end_date": local_day(-1).isoformat()},
        headers={"Accept-Language": "en"},
    )
    assert resp.status_code == 200
    book = load_workbook(BytesIO(resp.content))
    try:
        assert book.sheetnames == ["Days", "Hours", "About"]
        hours_sheet = book["Hours"]
        assert "KGÜP (MWh)" in [str(c.value or "") for c in hours_sheet[1]]
        assert hours_sheet.max_row == 12
    finally:
        book.close()

    # Synthetic Berlin DST quarter workbook preserving UTC offset on both Start and End
    for dst_day, utc_start in (
        (date(2026, 3, 29), datetime(2026, 3, 29, 0, 45, tzinfo=UTC)),
        (date(2026, 10, 25), datetime(2026, 10, 25, 0, 45, tzinfo=UTC)),
    ):
        step = timedelta(minutes=15)
        result = synthetic_result(
            day=dst_day,
            timezone_name="Europe/Berlin",
            plant_name="Berlin",
            interval_minutes=15,
            forecast_slot_at=utc_start,
            hours=tuple(
                ComparedInterval(
                    start=utc_start + idx * step,
                    end=utc_start + (idx + 1) * step,
                    actual_energy_mwh=Decimal("1"),
                    forecast_energy_mwh=Decimal("1.25"),
                    planned_energy_mwh=None,
                    forecast_error_mwh=Decimal("-0.25"),
                    plan_error_mwh=None,
                    lower_error=None,
                    provisional_production=False,
                    outage=False,
                    curtailed=False,
                    scored=True,
                )
                for idx in range(4)
            ),
        )
        dst_book = load_workbook(BytesIO(comparison_workbook(result)))
        try:
            q_sheet = dst_book["15 minutes"]
            assert "UTC" in q_sheet["B2"].number_format
            assert "UTC" in q_sheet["C2"].number_format
        finally:
            dst_book.close()


@pytest.mark.django_db(transaction=True)
def test_a_quarter_hour_plant_copies_its_plan_from_the_hours_of_the_forecast(
    series_reads: SeriesReads,
) -> None:
    from pyracast.accounts.authorization import Member
    from pyracast.plants.operations import set_plant_forecast_interval

    read = series_reads
    set_plant_forecast_interval(
        Member(read.system.member),
        read.system.tenant.pk,
        read.system.region.pk,
        read.plant.pk,
        15,
    )
    daylight_hours = range(7, 18)
    for offset in (-2, -1):
        _seed_quarter_day_for_workbook(
            read,
            offset,
            by_hour_meter=dict.fromkeys(daylight_hours, Decimal("1.2")),
            by_hour_forecast=dict.fromkeys(daylight_hours, 1.236),
        )
    ProductionObservation.objects.filter(
        plant=read.plant, starts_at=plan_day_start(read, -1) + 12 * HOUR
    ).delete()
    query = {"start_date": local_day(-2).isoformat(), "end_date": local_day(-1).isoformat()}

    def summary() -> dict[str, Any]:
        response = read.client.get(
            read.path("performance/export"), query, headers={"Accept-Language": "en"}
        )
        book = load_workbook(BytesIO(response.content))
        try:
            return _about_facts(book.worksheets[2])
        finally:
            book.close()

    answer = read.read("performance", **query)
    assert answer["comparison_interval_minutes"] == 15
    assert summary()["Not counted"] == "1 quarter hour (missing data 1)"

    mapping = official_mapping(read, MeasurementBasis.NET_EXPORT)
    for offset in (-2, -1):
        official_day(read, mapping, offset, energy=dict.fromkeys(daylight_hours, Decimal("1.24")))
    answer = read.read("performance", **query)
    assert answer["comparison_interval_minutes"] == 60
    assert answer["forecast_error_total_mwh"] < answer["plan_error_total_mwh"]
    assert answer["lower_error"] is None
    copied = summary()
    assert copied["Forecast Error / production (%)"] == pytest.approx(
        answer["forecast_error_share"] * 100
    )
    assert copied["KGÜP (production plan) Error / production (%)"] == pytest.approx(
        answer["plan_error_share"] * 100
    )
    assert copied["Not counted"] == "1 hour (missing data 1)"


@pytest.mark.django_db(transaction=True)
def test_quarter_comparison_and_export_enforce_roles_and_confidentiality(
    series_reads: SeriesReads,
) -> None:
    from pyracast.accounts.authorization import Member
    from pyracast.plants.operations import set_plant_forecast_interval

    read = series_reads
    set_plant_forecast_interval(
        Member(read.system.member),
        read.system.tenant.pk,
        read.system.region.pk,
        read.plant.pk,
        15,
    )
    read.plant.refresh_from_db()
    _seed_quarter_day_for_workbook(read, -1)

    viewer = User.objects.create_user("quarter-viewer")
    Membership.objects.create(tenant=read.system.tenant, user=viewer)
    other_tenant = Tenant.objects.create(name="Foreign")
    other_user = User.objects.create_user("foreign-member")
    Membership.objects.create(tenant=other_tenant, user=other_user, role=WorkspaceRole.ADMIN)

    query = {"start_date": local_day(-1).isoformat(), "end_date": local_day(-1).isoformat()}

    admin_json = read.read("performance", **query)
    assert admin_json["comparison_interval_minutes"] == 15
    viewer_client = Client()
    viewer_client.force_login(viewer)
    viewer_resp = viewer_client.get(read.path("performance"), query)
    assert viewer_resp.status_code == 200
    viewer_body = viewer_resp.json()
    assert viewer_body["comparison_interval_minutes"] == 15
    viewer_xlsx = viewer_client.get(
        read.path("performance/export"), query, headers={"Accept-Language": "en"}
    )
    assert viewer_xlsx.status_code == 200
    viewer_book = load_workbook(BytesIO(viewer_xlsx.content))
    try:
        assert viewer_book.sheetnames == ["Days", "15 minutes", "About"]
    finally:
        viewer_book.close()

    forbidden = ("solcast", "open-meteo", "open_blend", "icon_eu", "ecmwf", "gfs")
    lower_json = json.dumps(viewer_body).lower()
    for word in forbidden:
        assert word not in lower_json
    with ZipFile(BytesIO(viewer_xlsx.content)) as archive:
        lower_xml = b"\n".join(archive.read(name) for name in archive.namelist()).decode().lower()
    for word in forbidden:
        assert word not in lower_xml

    anon = Client()
    assert anon.get(read.path("performance"), query).status_code == 401
    assert anon.get(read.path("performance/export"), query).status_code == 401

    foreign = Client()
    foreign.force_login(other_user)
    assert foreign.get(read.path("performance"), query).status_code in (403, 404)
    assert foreign.get(read.path("performance/export"), query).status_code in (403, 404)


def test_comparison_workbook_covers_outage_status_late_plan_and_partial_copied_plan() -> None:
    day1 = date(2026, 9, 28)
    day2 = date(2026, 9, 29)
    start1 = datetime(2026, 9, 28, 7, tzinfo=UTC)
    start2 = datetime(2026, 9, 29, 7, tzinfo=UTC)
    outage_hour = ComparedInterval(
        start=start1,
        end=start1 + HOUR,
        actual_energy_mwh=Decimal("1.0"),
        forecast_energy_mwh=Decimal("2.0"),
        planned_energy_mwh=Decimal("2.0"),
        forecast_error_mwh=Decimal("-1.0"),
        plan_error_mwh=Decimal("-1.0"),
        lower_error=None,
        provisional_production=False,
        outage=True,
        curtailed=False,
        scored=False,
    )
    normal_hour = ComparedInterval(
        start=start2,
        end=start2 + HOUR,
        actual_energy_mwh=Decimal("1.0"),
        forecast_energy_mwh=Decimal("1.5"),
        planned_energy_mwh=Decimal("1.2"),
        forecast_error_mwh=Decimal("-0.5"),
        plan_error_mwh=Decimal("-0.2"),
        lower_error="plan",
        provisional_production=False,
        outage=False,
        curtailed=False,
        scored=True,
    )
    base = synthetic_result(
        day=day1,
        timezone_name="Europe/Istanbul",
        hours=(outage_hour,),
        forecast_slot_at=start1 - HOUR,
    )
    late = replace(base, plan_state="late", days=(replace(base.days[0], plan_state="late"),))
    with translation.override("en"):
        late_wb = load_workbook(BytesIO(comparison_workbook(late)))
    try:
        hours_sheet, about_sheet = late_wb["Hours"], late_wb["About"]
        assert hours_sheet["G2"].value == "Outage"
        facts = _about_facts(about_sheet)
        assert facts["KGÜP (production plan) hourly error, total (MWh)"] == "After 15:30"
        assert facts["KGÜP (production plan) hourly error, average (MWh)"] == "After 15:30"
    finally:
        late_wb.close()

    missing_plan = replace(
        base, plan_state="missing", days=(replace(base.days[0], plan_state="missing"),)
    )
    with translation.override("en"):
        missing_wb = load_workbook(BytesIO(comparison_workbook(missing_plan)))
    try:
        missing_facts = _about_facts(missing_wb["About"])
        assert missing_facts["KGÜP (production plan) hourly error, total (MWh)"] is None
        assert missing_facts["KGÜP (production plan) hourly error, average (MWh)"] is None
    finally:
        missing_wb.close()

    day1_row = replace(
        base.days[0],
        plan_state="paired",
        compared_intervals=1,
        plan_matches_forecast=PlanForecastMatch(kind="compared"),
        hours=(normal_hour,),
    )
    day2_row = replace(
        base.days[0],
        date=day2,
        plan_state="paired",
        compared_intervals=1,
        plan_matches_forecast=None,
        hours=(normal_hour,),
    )
    partial_copy = replace(
        base,
        end_date=day2,
        requested_days=2,
        counted_days=(day1_row, day2_row),
        daylight_intervals=2,
        compared_intervals=2,
        plan_state="paired",
        plan_error_total_mwh=Decimal("0.2"),
        plan_error_average_mwh=Decimal("0.1"),
        days=(day1_row, day2_row),
    )
    with translation.override("en"):
        partial_wb = load_workbook(BytesIO(comparison_workbook(partial_copy)))
    try:
        facts = _about_facts(partial_wb["About"])
        assert facts["KGÜP"] == (
            "The first version filed for the day. KGÜP matches the rounded forecast on 1 of 2 days."
        )
    finally:
        partial_wb.close()


@pytest.mark.django_db(transaction=True)
def test_plan_only_workbook_counts_production_and_rounds_percentage_points(
    series_reads: SeriesReads,
) -> None:
    read = series_reads
    mapping = official_mapping(read, MeasurementBasis.NET_EXPORT)
    read.meter(-1, 8)
    official_day(read, mapping, -1, energy=dict.fromkeys(range(24), Decimal("6.996")))
    response = read.client.get(read.path("performance/export"), headers={"Accept-Language": "en"})
    assert response.status_code == 200
    book = load_workbook(BytesIO(response.content))
    try:
        daily, hourly, about = book.worksheets
        header, labels, [row] = _days_table(daily)
        assert row[2:7] == (11, None, 88, None, 11.044)
        [peak] = [cell for cell in daily[2] if cell.hyperlink]
        assert peak.hyperlink is not None
        assert peak.hyperlink.location == "'Hours'!H2"
        assert peak.value == "07:00 · +1.004 MWh (+10 tied)"
        assert row[labels.index("Forecast Error / production (%)")] is None
        plan = labels.index("KGÜP Error / production (%)")
        assert row[plan] == 12.6
        assert daily.cell(header + 1, plan + 1).number_format == "#,##0.0"
        _, *hours = hourly.values
        assert [hour[4:8] for hour in hours] == [(None, None, 6.996, 1.004)] * 11
        facts = _about_facts(about)
        assert facts["KGÜP (production plan) Error / production (%)"] == 12.6
        assert facts["Production in compared hours (MWh)"] == 88
    finally:
        book.close()


@pytest.mark.django_db(transaction=True)
def test_comparison_links_each_signed_peak_to_the_same_scored_cell(
    series_reads: SeriesReads,
) -> None:
    read = series_reads
    mapping = official_mapping(read, MeasurementBasis.NET_EXPORT)
    start = plan_day_start(read, -1)
    read.meter(-1, 0, by_hour={8: 7, 9: 12, 10: 15, 11: 20})
    ProductionObservation.objects.filter(
        plant=read.plant, starts_at__gte=start + 12 * HOUR
    ).delete()
    read.issue(
        -1, issued_at=start - 14 * HOUR, power_mw=0, by_hour={7: 1, 8: 6, 9: 12, 10: 18, 11: 22}
    )
    official_day(
        read, mapping, -1, energy={7: Decimal("0.27"), 8: Decimal("5.5"), 9: 14, 10: 19, 11: 25}
    )
    params = dict.fromkeys(("start_date", "end_date"), local_day(-1).isoformat())
    answer = read.read("performance", **params)
    [day] = answer["days"]
    assert answer["compared_intervals"] == 5
    assert answer["lower_error"] == "forecast"
    assert (day["forecast_error_total_mwh"], day["plan_error_total_mwh"]) == (7, 12.77)
    assert answer["evidence"]["gap_mwh"] == day["evidence"]["gap_mwh"] == 5.77
    assert day["worst_forecast"] == {"start": day["hours"][3]["start"], "ties": 0}
    assert day["worst_plan"] == {"start": day["hours"][4]["start"], "ties": 0}
    assert [(hour["forecast_error_mwh"], hour["plan_error_mwh"]) for hour in day["hours"][1:5]] == [
        (1, 1.5),
        (0, -2),
        (-3, -4),
        (-2, -5),
    ]
    for language, sheet, result, text in (
        ("tr", "Saatler", "Sonuç", "Tahmin 5,77 MWh daha yak\u0131n."),
        ("en", "Hours", "Result", "Forecast is closer by 5.77 MWh."),
    ):
        response = read.client.get(
            read.path("performance/export"), params, headers={"Accept-Language": language}
        )
        with ZipFile(BytesIO(response.content)) as archive:
            xml = archive.read("xl/worksheets/sheet1.xml").decode()
            assert "<f>" not in xml
            assert "xl/worksheets/_rels/sheet1.xml.rels" not in archive.namelist()
        book = load_workbook(BytesIO(response.content))
        try:
            daily, hourly, about = book.worksheets
            assert _about_facts(about)[result] == daily["D2"].value == text
            forecast, plan = [cell for cell in daily[2] if cell.hyperlink]
            assert forecast.hyperlink is not None
            assert forecast.hyperlink.location == f"'{sheet}'!F5"
            assert plan.hyperlink is not None
            assert plan.hyperlink.location == f"'{sheet}'!H6"
            assert forecast.alignment.indent == 1
            assert plan.alignment.indent == 0
            for cell in (forecast, plan):
                assert cell.alignment.vertical == "top"
                assert cell.alignment.wrap_text
            assert (hourly["F5"].value, hourly["H5"].value, hourly["H6"].value) == (-3, -4, -5)
        finally:
            book.close()


@pytest.mark.django_db(transaction=True)
def test_plan_lead_uses_the_two_displayed_totals(series_reads: SeriesReads) -> None:
    read = series_reads
    mapping = official_mapping(read, MeasurementBasis.NET_EXPORT)
    for offset in (-2, -1):
        read.meter(offset, 0)
        values = dict.fromkeys(range(24), 10.9)
        plans = dict.fromkeys(range(24), Decimal("10.37"))
        if offset == -2:
            values[12] = 10.99
            plans[12] = Decimal("10.52")
        read.issue(
            offset, issued_at=plan_day_start(read, offset) - 14 * HOUR, power_mw=0, by_hour=values
        )
        official_day(read, mapping, offset, energy=plans)
    answer = read.read(
        "performance", start_date=local_day(-2).isoformat(), end_date=local_day(-1).isoformat()
    )
    assert answer["compared_intervals"] == 22
    assert (answer["forecast_error_total_mwh"], answer["plan_error_total_mwh"]) == (239.89, 228.29)
    assert answer["lower_error"] == "plan"
    assert answer["evidence"]["gap_mwh"] == 11.60
    day = next(d for d in answer["days"] if d["date"] == local_day(-1).isoformat())
    assert day["worst_plan"] == {"start": day["hours"][0]["start"], "ties": 10}


@pytest.mark.django_db(transaction=True)
def test_zero_only_forecast_has_no_target_and_plan_keeps_the_negative_peak(
    series_reads: SeriesReads,
) -> None:
    read = series_reads
    mapping = official_mapping(read, MeasurementBasis.NET_EXPORT)
    read.meter(-1, 0)
    read.issue(-1, issued_at=plan_day_start(read, -1) - 14 * HOUR, power_mw=0)
    official_day(read, mapping, -1, energy={12: 22})
    params = dict.fromkeys(("start_date", "end_date"), local_day(-1).isoformat())
    [day] = read.read("performance", **params)["days"]
    assert day["worst_forecast"] is None
    [peak] = [hour for hour in day["hours"] if hour["plan_error_mwh"] == -22]
    assert day["worst_plan"] == {"start": peak["start"], "ties": 0}
    assert day["evidence"]["gap_mwh"] == 22
    assert day["lower_error"] == "forecast"


@pytest.mark.django_db(transaction=True)
def test_download_groups_large_verdict_and_peak_amounts(series_reads: SeriesReads) -> None:
    read = series_reads
    mapping = official_mapping(read, MeasurementBasis.NET_EXPORT)
    read.meter(-1, 0)
    read.issue(-1, issued_at=plan_day_start(read, -1) - 14 * HOUR, power_mw=0)
    official_day(read, mapping, -1, energy={12: Decimal("1111.11")})
    for lang, gap in (("en", "1,111.11"), ("tr", "1.111,11")):
        response = read.client.get(
            read.path("performance/export"), headers={"Accept-Language": lang}
        )
        book = load_workbook(BytesIO(response.content))
        try:
            daily, _, about = book.worksheets
            assert gap in str(daily["D2"].value)
            label = "Result" if lang == "en" else "Sonuç"
            assert _about_facts(about)[label] == daily["D2"].value
            [link] = [c for c in daily[2] if c.hyperlink]
            assert f"\u2212{gap}0 MWh" in str(link.value)
        finally:
            book.close()
