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
from pyracast.plants.compared_hours import DisplayedComparedHour
from pyracast.plants.comparison_workbook import comparison_workbook
from pyracast.plants.display_units import display_units_for
from pyracast.plants.models import (
    LicenceKind,
    MeasurementBasis,
    ProductionObservation,
    RegimeOrigin,
    SellerKind,
)
from pyracast.plants.regime import InitialRegime, declare_initial_regime
from pyracast.regions.models import Region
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
            if endpoint == "production":
                body = _market_read(read, endpoint, language)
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
                results.append(body)
            else:
                for source in ("first_kgup", "company"):
                    body = _market_read(
                        read, endpoint, language, plan_mode="live", plan_source=source
                    )
                    result = json.loads(body)
                    assert result["display_units"]["energy"] == unit
                    plan = result["days"][0]["plan_comparison"]
                    assert plan["source"] == source
                    assert plan["hours"]
                    assert {"retrieved_at", "source_version"}.isdisjoint(plan)
                    assert (result["plan_comparison"]["financial_scenario"] is None) == (
                        user != read.system.member
                    )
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
                if cell.comment:
                    for stamp in wall_times:
                        assert stamp.strftime("%H:%M") not in cell.comment.text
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
def test_export_keeps_decision_and_forecast_times_only(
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
            for mode, source in (
                ("live", "first_kgup"),
                ("historical", "first_kgup"),
                ("automatic", "first_kgup"),
                ("live", "company"),
            ):
                data = _market_read(
                    read, "performance/export", language, plan_mode=mode, plan_source=source
                )
                workbook = load_workbook(BytesIO(data))
                try:
                    reports.append(_report_contents(workbook, data, private_times))
                    assert "ForecastBasis" in workbook.worksheets[-1].tables
                    if mode == "automatic":
                        assert len(workbook.worksheets) == 3
                        continue
                    daily, hourly, sheet, _basis = workbook.worksheets
                    assert daily.max_row > 1
                    assert hourly.max_row > 1
                    if source == "company":
                        assert sheet.max_column == (9 if user == read.system.member else 7)
                        continue
                    assert sheet.max_column == 7
                    assert sheet.tables["PlantPlanComparison"].ref == "A1:G25"
                    day = local_day(-2)
                    assert sheet["F14"].value == datetime.combine(day, time(12))
                    assert sheet["G14"].value == datetime.combine(
                        day, time(10 if mode == "historical" else 11)
                    )
                    if mode == "historical":
                        assert sheet["G2"].comment is not None
                    assert f"({unit})" in sheet["B1"].value
                    scale = 1000 if unit == "kWh" else 1
                    assert sheet["B14"].value == 12 * scale
                finally:
                    workbook.close()
        exports.append(reports)
    assert exports[0] == exports[1]


def _rows(sheet: Worksheet) -> list[tuple[Any, ...]]:
    return list(sheet.values)


def test_unlicensed_basis_keeps_fractional_kw_in_numeric_cells() -> None:
    day = NOW.date()
    content = comparison_workbook(
        {
            "tenant_id": 1,
            "workspace_name": "Delta",
            "region_id": 11,
            "plant_name": "Hill",
            "timezone": "UTC",
            "start_date": day,
            "end_date": day,
            "comparison_interval_minutes": 60,
            "display_units": display_units_for(0.5086, "unlicensed"),
            "days": [
                {
                    "date": day,
                    "forecast_id": 1,
                    "forecast_slot_at": NOW,
                    "forecast_basis": {
                        "panel_capacity_mwp": 0.5086,
                        "limit_mw": 0.5005,
                        "limit_kind": "export_limit",
                        "measurement_basis": "net_export",
                        "history_from": None,
                        "history_through": None,
                        "meter_days": None,
                        "simulated": False,
                    },
                    "measured_energy_mwh": None,
                    "predicted_energy_mwh": 0.25,
                    "error_mwh": None,
                    "hours": [DisplayedComparedHour(NOW, NOW + HOUR, None, 0.25, None, False)],
                }
            ],
        }
    )
    basis = _rows(load_workbook(BytesIO(content)).worksheets[-1])
    assert basis[6][4:6] == ("Panel capacity (kWp)", "Power limit (kW)")
    assert basis[7][4:6] == (508.6, 500.5)


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("language", ["en", "tr"])
def test_first_kgup_and_company_keep_their_labels_values_and_access_in_comparison_exports(
    series_reads: SeriesReads, language: str
) -> None:
    read = series_reads
    target = local_day(-1)
    read.issue(-1, issued_at=plan_day_start(read, -1) - 13 * HOUR, power_mw=9)
    read.meter(-1, 8)
    official_day(read, official_mapping(read, MeasurementBasis.NET_EXPORT), -1, energy={12: 12})
    company_plan(read, -1, {12: 14}, priced=True)
    viewer = User.objects.create_user("comparison-reader")
    Membership.objects.create(tenant=read.system.tenant, user=viewer)
    client = Client()
    client.force_login(viewer)
    headers = {"Accept-Language": language}
    noon = datetime.combine(target, time(12))
    dates = {"start_date": target.isoformat(), "end_date": target.isoformat()}

    answer = client.get(read.path("performance"), dates, headers=headers)
    assert answer.status_code == 200, answer.content
    assert answer.json()["plan_comparison"]["source"] == "first_kgup"

    for source, planned_mwh, title, heading in (
        (
            "first_kgup",
            12,
            "\u0130lk KGÜP" if language == "tr" else "First KGÜP",
            "\u0130lk KGÜP (MWh)" if language == "tr" else "First KGÜP (MWh)",
        ),
        (
            "company",
            14,
            "Bildirilen plan" if language == "tr" else "Submitted plan",
            "Santral plan\u0131 (MWh)" if language == "tr" else "Plant plan (MWh)",
        ),
    ):
        query = dates | {"plan_mode": "live", "plan_source": source}
        answer = client.get(read.path("performance"), query, headers=headers)
        assert answer.status_code == 200, answer.content
        comparison = answer.json()
        [day] = comparison["days"]
        assert comparison["plan_comparison"]["source"] == day["plan_comparison"]["source"] == source
        [hour] = [
            row
            for row in day["plan_comparison"]["hours"]
            if datetime.fromisoformat(row["start"]).astimezone(ZONE).hour == noon.hour
        ]
        assert (
            hour["planned_energy_mwh"],
            hour["actual_energy_mwh"],
            hour["forecast_energy_mwh"],
        ) == (
            planned_mwh,
            8,
            9,
        )
        assert (hour["plan_cost"], hour["pyracast_cost"], hour["savings"], hour["currency"]) == (
            None,
            None,
            None,
            None,
        )

        response = client.get(read.path("performance/export"), query, headers=headers)
        assert response.status_code == 200, response.content
        workbook = load_workbook(BytesIO(response.content))
        try:
            sheet = workbook[title]
            assert sheet["B1"].value == heading
            [row] = [row for row in _rows(sheet)[1:] if row[0] == noon]
            assert row[1:5] == (planned_mwh, 8, 9, planned_mwh - 9)
            assert sheet.max_column == 7
        finally:
            workbook.close()


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("language", ["en", "tr"])
def test_automatic_workbook_exports_both_measures_and_hourly_values(
    series_reads: SeriesReads, language: str
) -> None:
    read = series_reads
    target = local_day(-3)
    incomplete_day = local_day(-1)
    slot = datetime.combine(local_day(-4), time(8, 50), ZONE)
    closest_power_mw = 2
    fallback_power_mw = 5
    meter_hour_mwh = 1
    planned_hour_mwh = Decimal(3)
    fallback_slot = slot + timedelta(days=2, hours=1)
    read.issue(-3, issued_at=slot, power_mw=closest_power_mw)
    read.issue(-3, issued_at=slot + timedelta(hours=1), power_mw=6)
    read.issue(-2, issued_at=slot + timedelta(days=1), power_mw=4)
    read.issue(-1, issued_at=slot + timedelta(days=2), power_mw=2)
    read.issue(-1, issued_at=fallback_slot, power_mw=fallback_power_mw)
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
        {
            "start_date": target.isoformat(),
            "end_date": incomplete_day.isoformat(),
            "plan_mode": "automatic",
        },
        headers={"Accept-Language": language},
    )
    assert response.status_code == 200, response.content
    daily, hourly, _basis = load_workbook(BytesIO(response.content)).worksheets
    reference = slot.replace(tzinfo=None)
    daylight_hours = 11
    measured_mwh = 24 * meter_hour_mwh
    closest_mwh = daylight_hours * closest_power_mw
    daily_rows = _rows(daily)[1:]
    [incomplete_row] = [row for row in daily_rows if row[0].date() == incomplete_day]
    target_hours = [row for row in _rows(hourly)[1:] if row[0].date() == target]
    if language == "tr":
        date_heading, start, end, actual, plan_heading, difference, reference_heading = (
            "Tarih",
            "Başlang\u0131ç",
            "Bitiş",
            "Gerçekleşen (MWh)",
            "Santral plan\u0131 (KGÜP), MWh",
            "Pyracast \u2212 gerçekleşen (MWh)",
            "Tahmin saati",
        )
    else:
        date_heading, start, end, actual, plan_heading, difference, reference_heading = (
            "Date",
            "Start",
            "End",
            "Actual (MWh)",
            "Plant plan (KGÜP), MWh",
            "Pyracast \u2212 actual (MWh)",
            "Forecast time",
        )
    columns = (actual, "Pyracast (MWh)", plan_heading)
    plan_difference, forecast_error, plan_error, hours, provisional = (
        (
            "Plan \u2212 gerçekleşen (MWh)",
            "Pyracast ortalama saatlik hata (MW)",
            "Santral plan\u0131 ortalama saatlik hata (MW)",
            "Karş\u0131laşt\u0131r\u0131lan saat",
            "Geçici",
        )
        if language == "tr"
        else (
            "Plan \u2212 actual (MWh)",
            "Pyracast average hourly error (MW)",
            "Plant plan average hourly error (MW)",
            "Hours compared",
            "Provisional",
        )
    )
    assert _rows(daily)[0] == (
        date_heading,
        *columns,
        difference,
        plan_difference,
        forecast_error,
        plan_error,
        hours,
        provisional,
        reference_heading,
    )
    assert _rows(hourly)[0] == (
        start,
        end,
        *columns,
        difference,
        plan_difference,
        provisional,
        reference_heading,
    )
    assert daily["B2"].number_format == "#,##0.00"
    assert hourly["C2"].number_format == "#,##0.000"
    assert daily_rows[0] == (
        datetime.combine(target, time.min),
        measured_mwh,
        closest_mwh,
        None,
        closest_mwh - measured_mwh,
        None,
        1,
        2,
        1,
        None,
        reference,
    )
    assert incomplete_row == (
        datetime.combine(incomplete_day, time.min),
        None,
        daylight_hours * fallback_power_mw,
        None,
        None,
        None,
        4,
        None,
        10,
        None,
        fallback_slot.replace(tzinfo=None),
    )
    assert [row[3] for row in target_hours] == [closest_power_mw] * daylight_hours
    assert [(row[0], row[4]) for row in target_hours if row[4] is not None] == [
        (noon, planned_hour_mwh)
    ]
    assert [row[-1] for row in target_hours] == [reference] * daylight_hours
    [noon_row] = [row for row in target_hours if row[0] == noon]
    assert noon_row[5:8] == (1, 2, None)


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("historical", [False, True])
def test_imported_schedule_exports_only_its_selected_comparison(
    series_reads: SeriesReads, historical: bool
) -> None:
    read = series_reads
    day = local_day(-1)
    decision = datetime.combine(local_day(-2), time(12), ZONE)
    start = datetime.combine(day, time(12), ZONE)
    forecast = decision - timedelta(hours=2)
    read.issue(-1, issued_at=forecast, slot_at=forecast, power_mw=9)
    if historical:
        retrospective_plan_issue(read, -1, time(8, 50), power_mw=6)
    read.meter(-1, 8)
    response = read.client.post(
        read.path("production-plan"),
        {
            "plans": [
                {
                    "target_date": day.isoformat(),
                    "decision_at": decision.isoformat(),
                    "measurement_basis": "net_export",
                    "source_version": "desk-1",
                    "hours": [
                        {
                            "starts_at": start.isoformat(),
                            "energy_mwh": "12",
                            "shortfall_cost_per_mwh": "10",
                            "surplus_cost_per_mwh": "4",
                            "currency": "TRY",
                        }
                    ],
                }
            ]
        },
        content_type="application/json",
    )
    assert response.status_code == 200, response.content
    response = read.client.get(
        read.path("performance/export"),
        {"plan_mode": "historical" if historical else "live"},
        headers={"Accept-Language": "en"},
    )
    assert response.status_code == 200
    workbook = load_workbook(BytesIO(response.content))
    sheet = workbook["Plan simulation" if historical else "Submitted plan"]
    [header, row] = _rows(sheet)
    assert header[3] == ("Simulated forecast (MWh)" if historical else "Pyracast (MWh)")
    assert row[:6] == (
        start.replace(tzinfo=None),
        12,
        8,
        6 if historical else 9,
        2 if historical else 3,
        decision.replace(tzinfo=None),
    )
    assert row[-2:] == (32 if historical else 30, "TRY")
    assert sheet["H2"].data_type == "n"
    assert sheet.tables["PlantPlanComparison"].ref == "A1:I2"
    if historical:
        note = sheet["G2"].comment
        assert note is not None
        assert "Uses plant settings approved after the forecast time." in note.text
    else:
        assert sheet["G2"].comment is None


@pytest.mark.django_db(transaction=True)
def test_unpriced_plan_export_distinguishes_simulated_and_unavailable_forecasts(
    series_reads: SeriesReads,
) -> None:
    read = series_reads
    retrospective_plan_issue(read, -2, time(8, 50), power_mw=6, assumed=False)
    days = (local_day(-2), local_day(-1))
    plans = [
        {
            "target_date": day.isoformat(),
            "decision_at": datetime.combine(day - timedelta(days=1), time(12), ZONE).isoformat(),
            "measurement_basis": "net_export",
            "source_version": "desk-1",
            "hours": [
                {"starts_at": datetime.combine(day, time(12), ZONE).isoformat(), "energy_mwh": 10}
            ],
        }
        for day in days
    ]
    imported = read.client.post(
        read.path("production-plan"), {"plans": plans}, content_type="application/json"
    )
    assert imported.status_code == 200, imported.content
    response = read.client.get(
        read.path("performance/export"),
        {
            "plan_mode": "historical",
            "start_date": days[0].isoformat(),
            "end_date": days[1].isoformat(),
        },
        headers={"Accept-Language": "en"},
    )
    assert response.status_code == 200, response.content
    sheet = load_workbook(BytesIO(response.content))["Plan simulation"]
    assert sheet.tables["PlantPlanComparison"].ref == "A1:G3"
    assert sheet["D2"].value == 6
    assert sheet["G2"].comment is not None
    assert "Simulation calculated on" in sheet["G2"].comment.text
    assert "settings approved after" not in sheet["G2"].comment.text
    assert sheet["D3"].value is None
    assert sheet["G3"].value is None
    assert sheet["G3"].comment is None


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    ("language", "titles", "labels", "kind"),
    [
        (
            "en",
            ("Daily comparison", "Hourly comparison"),
            (
                "Date",
                "Start",
                "End",
                "Actual (MWh)",
                "Pyracast (MWh)",
                "Pyracast \u2212 actual (MWh)",
                "Forecast time",
            ),
            "comparison",
        ),
        (
            "tr",
            ("Günlük karş\u0131laşt\u0131rma", "Saatlik karş\u0131laşt\u0131rma"),
            (
                "Tarih",
                "Başlang\u0131ç",
                "Bitiş",
                "Gerçekleşen (MWh)",
                "Pyracast (MWh)",
                "Pyracast \u2212 gerçekleşen (MWh)",
                "Tahmin saati",
            ),
            "karsilastirma",
        ),
    ],
)
def test_workbook_contains_daily_and_hourly_values_for_the_applied_range(
    series_reads: SeriesReads,
    language: str,
    titles: tuple[str, str],
    labels: tuple[str, str, str, str, str, str, str],
    kind: str,
    tmp_path: Path,
) -> None:
    read = series_reads
    plant_name = "=1+1 Çam"
    read.plant.name = plant_name
    read.plant.save(update_fields=["name"])
    slot = datetime.combine(local_day(-3), time(8, 50), ZONE)
    read.issue(-2, slot_at=slot, issued_at=slot, power_mw=8, missing_hour_energy=12)
    late_slot = slot.replace(hour=9)
    read.issue(-2, slot_at=late_slot, issued_at=late_slot, power_mw=2)
    read.meter(-2, 4, by_hour={12: 0, 13: 10})
    archived = read.retrospective(-3, time(8, 50), power_mw=5)
    archived_slot = datetime.combine(local_day(-4), time(8, 50))
    assert archived.issued_at.astimezone(ZONE).replace(tzinfo=None) != archived_slot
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
    assert workbook.sheetnames == [
        *titles,
        "Forecast basis" if language == "en" else "Tahmin temeli",
    ]
    daily, hourly, _basis = workbook.worksheets
    assert daily.freeze_panes == hourly.freeze_panes == "A2"
    assert daily.tables["DailyComparison"].ref == "A1:E4"
    hour_count = len(day["hours"]) + len(estimated["hours"])
    assert hourly.tables["HourlyComparison"].ref == f"A1:F{hour_count + 1}"
    assert daily["A2"].is_date
    assert daily["E2"].is_date
    assert daily["E3"].is_date
    assert hourly["A2"].is_date
    assert daily["B2"].data_type == daily["C2"].data_type == "n"
    assert daily["B2"].number_format == "#,##0.00"
    date_label, start, end, *measures = labels
    header, first, populated, blank = _rows(daily)
    assert header == (date_label, *measures)
    assert populated == (
        datetime.combine(local_day(-2), time.min),
        day["measured_energy_mwh"],
        day["predicted_energy_mwh"],
        day["error_mwh"],
        slot.replace(tzinfo=None),
    )
    assert estimated["status"] == "matched"
    assert first == (
        datetime.combine(local_day(-3), time.min),
        estimated["measured_energy_mwh"],
        estimated["predicted_energy_mwh"],
        estimated["error_mwh"],
        archived_slot,
    )
    assert missing["reason"] == "production_not_in_yet"
    assert blank[0] == datetime.combine(local_day(-1), time.min)
    assert blank[1:] == (None,) * 4
    header, *hours = _rows(hourly)
    assert header == (start, end, *measures)
    estimate_hours = hours[: len(estimated["hours"])]
    issued_hours = hours[len(estimate_hours) :]
    for row, expected in zip(issued_hours, day["hours"], strict=True):
        assert row == (
            datetime.fromisoformat(expected["start"]).astimezone(ZONE).replace(tzinfo=None),
            datetime.fromisoformat(expected["end"]).astimezone(ZONE).replace(tzinfo=None),
            expected["measured_energy_mwh"],
            expected["predicted_energy_mwh"],
            expected["error_mwh"],
            slot.replace(tzinfo=None),
        )
    assert any(row[2:5] == (0, None, None) for row in hours)
    assert any(row[4] == -2 for row in hours)
    assert all(row[5] == archived_slot for row in estimate_hours)
    assert [row[3] for row in estimate_hours] == [
        hour["predicted_energy_mwh"] for hour in estimated["hours"]
    ]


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
    daily, hourly, _basis = workbook.worksheets
    assert daily.max_row == 366
    assert daily["A2"].value == datetime.combine(local_day(-365), time.min)
    assert daily["A366"].value == datetime.combine(local_day(-1), time.min)
    assert not hourly.tables
    assert hourly.max_row == 1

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
    series_reads.retrospective(offset, time(8, 50), power_mw=5)
    series_reads.meter(offset, 2)

    response = series_reads.client.get(
        series_reads.path("performance/export"),
        {"start_date": "1899-12-31", "end_date": "1900-01-01"},
    )
    assert response.status_code == 200
    daily, hourly, _basis = load_workbook(BytesIO(response.content)).worksheets
    assert daily["A2"].value == "1899-12-31"
    assert daily["A3"].value == datetime(1900, 1, 1)
    assert daily["E3"].value == hourly["F2"].value == "1899-12-31T08:50:00"
    assert hourly["A2"].is_date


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
    hour = timedelta(hours=1)
    starts = [first_start + index * hour for index in range(3)]
    content = comparison_workbook(
        {
            "tenant_id": 1,
            "workspace_name": "Delta",
            "region_id": 11,
            "plant_name": "Berlin",
            "timezone": "Europe/Berlin",
            "start_date": day,
            "end_date": day,
            "comparison_interval_minutes": 60,
            "days": [
                {
                    "date": day,
                    "forecast_basis": None,
                    "forecast_id": None,
                    "forecast_slot_at": starts[-1],
                    "measured_energy_mwh": 3,
                    "predicted_energy_mwh": 6,
                    "error_mwh": 3,
                    "hours": [
                        DisplayedComparedHour(start, start + hour, 1, 2, 1, False)
                        for start in starts
                    ],
                }
            ],
        }
    )
    daily, hourly, _basis = load_workbook(BytesIO(content)).worksheets
    last_start_hour = boundaries[-2]
    assert daily["E2"].value == hourly["F2"].value == datetime.combine(day, time(last_start_hour))
    forecast_offset = offsets[-1][0]
    forecast_suffix = f'" (UTC{forecast_offset})"' if forecast_offset else ""
    assert (
        daily["E2"].number_format
        == hourly["F2"].number_format
        == f"yyyy-mm-dd hh:mm{forecast_suffix}"
    )
    for row_index, (start_hour, end_hour, offset_pair) in enumerate(
        zip(boundaries[:-1], boundaries[1:], offsets, strict=True), 2
    ):
        for column, wall_hour, offset in zip(
            ("A", "B"), (start_hour, end_hour), offset_pair, strict=True
        ):
            cell = hourly[f"{column}{row_index}"]
            assert cell.is_date
            assert cell.value == datetime.combine(day, time(wall_hour))
            suffix = f'" (UTC{offset})"' if offset else ""
            assert cell.number_format == f"yyyy-mm-dd hh:mm{suffix}"


def test_workbook_preserves_the_offset_as_iso_text_at_a_historical_clock_change() -> None:
    day = date(1883, 11, 18)
    start = datetime(1883, 11, 18, 16, 59, tzinfo=UTC)
    content = comparison_workbook(
        {
            "tenant_id": 1,
            "workspace_name": "Delta",
            "region_id": 11,
            "plant_name": "New York",
            "timezone": "America/New_York",
            "start_date": day,
            "end_date": day,
            "comparison_interval_minutes": 60,
            "days": [
                {
                    "date": day,
                    "forecast_basis": None,
                    "forecast_id": None,
                    "forecast_slot_at": start,
                    "measured_energy_mwh": None,
                    "predicted_energy_mwh": 2,
                    "error_mwh": None,
                    "hours": [
                        DisplayedComparedHour(
                            start, start + timedelta(hours=1), None, 2, None, False
                        )
                    ],
                }
            ],
        }
    )
    daily, hourly, _basis = load_workbook(BytesIO(content)).worksheets
    assert (
        daily["E2"].value
        == hourly["A2"].value
        == hourly["F2"].value
        == "1883-11-18T12:02:58-04:56:02"
    )
    assert hourly["B2"].value == "1883-11-18T12:59:00-05:00"
    assert daily["E2"].data_type == hourly["A2"].data_type == hourly["B2"].data_type == "s"


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    "query",
    [{"start_date": "2026-11-06"}, {"forecast_time": "08:50"}, {"kind": "daily"}],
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
def test_forecast_basis_sheet_keeps_the_recorded_panel_capacity(series_reads: SeriesReads) -> None:
    read = series_reads
    issue = read.issue(-2)
    assert issue.payloads
    issue.payloads["60"]["configuration"]["dc_capacity_mw"] = 89.5
    stored_again(issue)
    read.meter(-2)
    day = issue.target_date.isoformat()
    response = read.client.get(
        read.path("performance/export"),
        {"start_date": day, "end_date": day},
        headers={"Accept-Language": "en"},
    )
    assert response.status_code == 200
    sheet = load_workbook(BytesIO(response.content))["Forecast basis"]
    assert sheet["A8"].value == datetime.combine(issue.target_date, time.min)
    assert sheet["E8"].value == 89.5


@pytest.mark.django_db(transaction=True)
def test_comparison_identifies_the_workspace_and_each_selected_issue(
    series_reads: SeriesReads,
) -> None:
    from django.db import connection
    from django.test.utils import CaptureQueriesContext

    read = series_reads
    tenant = read.system.tenant
    tenant.name = "=Delta\u202e"
    tenant.save(update_fields=["name"])
    read.plant.name = "=1+1 Çam\x01"
    read.plant.save(update_fields=["name"])
    first, last = local_day(-2), local_day(-1)
    read.retrospective(-2, time(8, 50))
    read.meter(-2)
    plan = company_plan(read, -1, {12: 18}, priced=True)
    read.issue(-1, issued_at=plan.decision_at, power_mw=10)
    read.meter(-1, 8)
    retrospective_plan_issue(read, -1, time(8, 50))
    query = dict(
        start_date=str(first), end_date=str(last), plan_mode="historical", plan_source="company"
    )
    with CaptureQueriesContext(connection) as queries:
        data = read.read("performance", **query)
    assert data["workspace_name"] == tenant.name
    assert data["tenant_id"] == tenant.pk
    assert data["region_id"] == read.plant.region_id
    assert (
        sum(
            'FROM "plants_methodissue"' in q["sql"] and 'AS "pinned_rows"' in q["sql"]
            for q in queries
        )
        == 1
    )
    day = data["days"][1]
    assert not day["forecast_basis"]["simulated"]
    assert day["plan_comparison"]["forecast_basis"]["configuration_assumed"]
    for language, title, kind, model, limit in [
        ("en", "Forecast basis", "comparison", "Model forecast", "Power limit (MW)"),
        ("tr", "Tahmin temeli", "karsilastirma", "Model tahmini", "Güç s\u0131n\u0131r\u0131 (MW)"),
    ]:
        response = read.client.get(
            read.path("performance/export"), query, headers={"Accept-Language": language}
        )
        stem = f"pyracast-w{tenant.pk}-delta-p{read.plant.region_id}-1-1-cam"
        assert (
            response["Content-Disposition"]
            == f'attachment; filename="{stem}-{first}-{last}-{kind}.xlsx"'
        )
        book = load_workbook(BytesIO(response.content))
        sheet = book.worksheets[-1]
        assert sheet.title == title
        assert sheet["B1"].value == f"=Delta (#{tenant.pk})"
        assert sheet["B2"].value == f"=1+1 Çam (#{read.plant.region_id})"
        assert sheet["B1"].data_type == sheet["B2"].data_type == "s"
        assert sheet["B1"].value in str(book.properties.title)
        assert sheet["B2"].value in str(book.properties.title)
        assert sheet["F7"].value == limit
        assert sheet.tables["ForecastBasis"].ref == "A7:K10"
        assert sheet["D8"].value == model
        assert str(sheet["D10"].value).startswith(model + " (")
        assert sheet["F10"].value == 76


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("language", ["en", "tr"])
def test_comparison_exports_keep_a_complete_day_until_its_correction(
    series_reads: SeriesReads, language: str
) -> None:
    from tests.support.production_changes import provider
    from tests.support.provisional_measurements import acquisition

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
            daily, hourly, basis = workbook.worksheets
            assert "ForecastBasis" in basis.tables
            assert daily["B2"].value == expected * 24
            assert [row[2] for row in _rows(hourly)[1:]] == [expected] * 11
            content = str([_rows(daily), _rows(hourly), _rows(basis)]).lower()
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
            workbook.close()


@pytest.mark.django_db(transaction=True)
def test_comparison_workbook_uses_hourly_decimals_on_hourly_and_plan_sheets(
    series_reads: SeriesReads,
) -> None:
    read = series_reads
    mapping = official_mapping(read, MeasurementBasis.NET_EXPORT)
    target = local_day(-1)
    read.meter(-1, 0, by_hour={12: 1.234})
    read.issue(-1, issued_at=plan_day_start(read, -1) - 13 * HOUR, power_mw=0, by_hour={12: 1.240})
    official_day(read, mapping, -1, energy={12: Decimal("1.230")})
    noon = datetime.combine(target, time(12))

    auto_response = read.client.get(
        read.path("performance/export"),
        {
            "start_date": target.isoformat(),
            "end_date": target.isoformat(),
            "plan_mode": "automatic",
        },
        headers={"Accept-Language": "en"},
    )
    assert auto_response.status_code == 200, auto_response.content
    auto_book = load_workbook(BytesIO(auto_response.content))
    try:
        daily, hourly, _basis = auto_book.worksheets
        assert daily["B2"].number_format == "#,##0.00"
        hourly_rows = list(hourly.iter_rows(min_row=2))
        [noon_cells] = [cells for cells in hourly_rows if cells[0].value == noon]
        assert [cell.value for cell in noon_cells[2:7]] == [1.234, 1.24, 1.23, 0.006, -0.004]
        assert {cell.number_format for cell in noon_cells[2:7]} == {"#,##0.000"}
    finally:
        auto_book.close()

    live_response = read.client.get(
        read.path("performance/export"),
        {
            "start_date": target.isoformat(),
            "end_date": target.isoformat(),
            "plan_mode": "live",
        },
        headers={"Accept-Language": "en"},
    )
    assert live_response.status_code == 200, live_response.content
    live_book = load_workbook(BytesIO(live_response.content))
    try:
        plan_sheet = live_book["First KGÜP"]
        plan_rows = list(plan_sheet.iter_rows(min_row=2))
        [plan_cells] = [cells for cells in plan_rows if cells[0].value == noon]
        assert [cell.value for cell in plan_cells[1:5]] == [1.23, 1.234, 1.24, -0.002]
        assert {cell.number_format for cell in plan_cells[1:5]} == {"#,##0.000"}
    finally:
        live_book.close()


def _seed_quarter_day_for_workbook(
    read: SeriesReads,
    offset: int,
    *,
    meter_quarter_mwh: Decimal = Decimal("1.000000"),
    forecast_quarter_mwh: float = 1.25,
    by_hour_meter: dict[int, Decimal] | None = None,
    by_hour_forecast: dict[int, float] | None = None,
    retrospective: bool = False,
) -> Any:
    from copy import deepcopy

    from pyracast.irradiance import local_day_bounds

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
            offset,
            issued_at=start - 13 * HOUR,
            power_mw=0,
            by_hour=by_hour_forecast,
        )
    elif retrospective:
        issue = retrospective_plan_issue(
            read, offset, time(9, 50), power_mw=forecast_quarter_mwh * 4
        )
    else:
        issue = read.issue(
            offset,
            issued_at=start - 13 * HOUR,
            power_mw=forecast_quarter_mwh * 4,
        )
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
def test_quarter_plant_workbook_matches_screen_and_keeps_plan_table_at_hours(
    series_reads: SeriesReads,
) -> None:
    from pyracast.accounts.authorization import Member
    from pyracast.plants.compared_hours import DisplayedComparedHour, rounded_mwh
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

    # Day -1 uses the unrounded 1.234 / 1.236 / 1.227 fixture across daylight hours 7..17
    # (0.3085 actual vs 0.309 forecast per quarter -> +0.0005 MWh -> rounds half-up to +0.001 MWh).
    daylight_hours = range(7, 18)
    _seed_quarter_day_for_workbook(
        read,
        -1,
        by_hour_meter={h: Decimal("1.234") for h in daylight_hours},
        by_hour_forecast={h: 1.236 for h in daylight_hours},
        retrospective=False,
    )

    # (0) Export without a plan (automatic mode before official mapping exists)
    api_no_plan = read.read(
        "performance",
        start_date=local_day(-1).isoformat(),
        end_date=local_day(-1).isoformat(),
        plan_mode="automatic",
    )
    no_plan_resp = read.client.get(
        read.path("performance/export"),
        {
            "start_date": local_day(-1).isoformat(),
            "end_date": local_day(-1).isoformat(),
            "plan_mode": "automatic",
        },
        headers={"Accept-Language": "en"},
    )
    assert no_plan_resp.status_code == 200
    no_plan_book = load_workbook(BytesIO(no_plan_resp.content))
    try:
        assert no_plan_book.sheetnames == [
            "Daily comparison",
            "15-minute comparison",
            "Forecast basis",
        ]
        [np_day] = api_no_plan["days"]
        np_daily_row = next(no_plan_book["Daily comparison"].iter_rows(min_row=2, max_row=2))
        assert [cell.value for cell in np_daily_row[:6]] == [
            datetime.combine(local_day(-1), time()),
            np_day["measured_energy_mwh"],
            np_day["predicted_energy_mwh"],
            np_day["error_mwh"],
            np_day["interval_mae_mw"],
            np_day["matched_intervals"],
        ]
        assert [cell.value for cell in np_daily_row[1:5]] == [13.57, 13.60, 0.02, 0.0]
        for idx in range(1, 5):
            assert np_daily_row[idx].number_format == "#,##0.00"
        assert np_daily_row[5].number_format == "0"
        np_q_rows = list(no_plan_book["15-minute comparison"].iter_rows(min_row=2))
        assert len(np_q_rows) == len(np_day["hours"])
        for wb_row, api_row in zip(np_q_rows, np_day["hours"], strict=True):
            start_local = datetime.fromisoformat(api_row["start"]).astimezone(ZONE)
            end_local = datetime.fromisoformat(api_row["end"]).astimezone(ZONE)
            in_daylight = start_local.hour in daylight_hours
            expected_actual = 0.309 if in_daylight else 0.0
            expected_forecast = 0.309 if in_daylight else 0.0
            expected_error = 0.001 if in_daylight else 0.0
            assert wb_row[0].value == start_local.replace(tzinfo=None)
            assert wb_row[1].value == end_local.replace(tzinfo=None)
            assert [wb_row[2].value, wb_row[3].value, wb_row[4].value] == [
                api_row["measured_energy_mwh"],
                api_row["predicted_energy_mwh"],
                api_row["error_mwh"],
            ]
            assert [wb_row[2].value, wb_row[3].value, wb_row[4].value] == [
                expected_actual,
                expected_forecast,
                expected_error,
            ]
            for idx in (2, 3, 4):
                assert wb_row[idx].number_format == "#,##0.000"
    finally:
        no_plan_book.close()

    # (a) Istanbul automatic with retro day (-2, assumed) and live day (-1, 1.234/1.236/1.227)
    mapping = official_mapping(read, MeasurementBasis.NET_EXPORT)
    retro_issue = _seed_quarter_day_for_workbook(read, -2, retrospective=True)
    # Force forecast_configuration_assumed=True by moving configuration effective date after slot
    config = read.plant.current_configuration
    assert config is not None
    assert retro_issue.slot_at is not None
    stored_again(config, created_at=retro_issue.slot_at + timedelta(hours=2))
    official_day(read, mapping, -2, energy=dict.fromkeys(range(24), Decimal("4.5")))
    official_day(read, mapping, -1, energy={h: Decimal("1.227") for h in daylight_hours})

    api_auto = read.read(
        "performance",
        start_date=local_day(-2).isoformat(),
        end_date=local_day(-1).isoformat(),
        plan_mode="automatic",
    )
    assert all(
        datetime.fromisoformat(r["end"]) - datetime.fromisoformat(r["start"])
        == timedelta(minutes=15)
        for d in api_auto["days"]
        for r in d["hours"]
    )
    assert api_auto["comparison_interval_minutes"] == 15

    for lang, expected_sheets in (
        ("en", ["Daily comparison", "15-minute comparison", "First KGÜP", "Forecast basis"]),
        (
            "tr",
            [
                "G\u00fcnl\u00fck kar\u015f\u0131la\u015ft\u0131rma",
                "15 dakikal\u0131k kar\u015f\u0131la\u015ft\u0131rma",
                "\u0130lk KG\u00dcP",
                "Tahmin temeli",
            ],
        ),
    ):
        resp = read.client.get(
            read.path("performance/export"),
            {
                "start_date": local_day(-2).isoformat(),
                "end_date": local_day(-1).isoformat(),
                "plan_mode": "automatic",
            },
            headers={"Accept-Language": lang},
        )
        assert resp.status_code == 200
        book = load_workbook(BytesIO(resp.content))
        try:
            assert book.sheetnames == expected_sheets
            if lang == "en":
                daily_sheet = book["Daily comparison"]
                daily_headers = next(daily_sheet.iter_rows(min_row=1, max_row=1, values_only=True))
                assert daily_headers == (
                    "Date",
                    "Actual (MWh)",
                    "Pyracast (MWh)",
                    "Plant plan (KGÜP), MWh",
                    "Pyracast \u2212 actual (MWh)",
                    "Plan \u2212 actual (MWh)",
                    "Pyracast average 15-minute error (MW)",
                    "Quarter hours compared",
                    "Pyracast average hourly error (MW)",
                    "Plant plan average hourly error (MW)",
                    "Hours compared",
                    "Provisional",
                    "Forecast time",
                )
                daily_rows = list(daily_sheet.iter_rows(min_row=2))
                assert len(daily_rows) == 2
                for wb_row, api_day in zip(daily_rows, api_auto["days"], strict=True):
                    plan_day = api_day["plan_comparison"]
                    assert [cell.value for cell in wb_row[:11]] == [
                        datetime.combine(date.fromisoformat(api_day["date"]), time()),
                        api_day["measured_energy_mwh"],
                        api_day["predicted_energy_mwh"],
                        plan_day["planned_energy_mwh"],
                        api_day["error_mwh"],
                        plan_day["plan_error_mwh"],
                        api_day["interval_mae_mw"],
                        api_day["matched_intervals"],
                        plan_day["forecast_hourly_mae_mwh"],
                        plan_day["plan_hourly_mae_mwh"],
                        plan_day["matched_hours"],
                    ]
                    for idx in (1, 2, 3, 4, 5, 6, 8, 9):
                        assert wb_row[idx].number_format == "#,##0.00"
                    for idx in (7, 10):
                        assert wb_row[idx].number_format == "0"
                # Independent numerical assertions for both days:
                # Day -2 retro: 96 actual, 55 predicted (11h*5), 108 plan (24h*4.5)
                # Day -1 live: 11 daylight hours of 1.234/1.236/1.227
                assert [cell.value for cell in daily_rows[0][1:7]] == [
                    96.0,
                    55.0,
                    108.0,
                    -41.0,
                    12.0,
                    1.0,
                ]
                assert [cell.value for cell in daily_rows[0][8:10]] == [1.0, 0.5]
                assert [cell.value for cell in daily_rows[1][1:7]] == [
                    13.57,
                    13.60,
                    13.50,
                    0.02,
                    -0.08,
                    0.0,
                ]
                assert [cell.value for cell in daily_rows[1][8:11]] == [0.0, 0.01, 11]

                q_sheet = book["15-minute comparison"]
                q_rows = list(q_sheet.iter_rows(min_row=2))
                api_q_rows = [row for d in api_auto["days"] for row in d["hours"]]
                assert len(q_rows) == len(api_q_rows)
                for wb_row, api_row in zip(q_rows, api_q_rows, strict=True):
                    start_local = datetime.fromisoformat(api_row["start"]).astimezone(ZONE)
                    end_local = datetime.fromisoformat(api_row["end"]).astimezone(ZONE)
                    assert isinstance(wb_row[0].value, datetime)
                    assert isinstance(wb_row[1].value, datetime)
                    assert wb_row[0].value == start_local.replace(tzinfo=None)
                    assert wb_row[1].value == end_local.replace(tzinfo=None)
                    assert wb_row[1].value - wb_row[0].value == timedelta(minutes=15)
                    assert [wb_row[2].value, wb_row[3].value, wb_row[4].value] == [
                        api_row["measured_energy_mwh"],
                        api_row["predicted_energy_mwh"],
                        api_row["error_mwh"],
                    ]
                    if start_local.date() == local_day(-2):
                        assert [wb_row[2].value, wb_row[3].value, wb_row[4].value] == [
                            1.0,
                            1.25,
                            0.25,
                        ]
                    else:
                        in_dl = start_local.hour in daylight_hours
                        assert [wb_row[2].value, wb_row[3].value, wb_row[4].value] == (
                            [0.309, 0.309, 0.001] if in_dl else [0.0, 0.0, 0.0]
                        )
                    for idx in (2, 3, 4):
                        assert wb_row[idx].number_format == "#,##0.000"

                plan_sheet = book["First KGÜP"]
                plan_headers = next(plan_sheet.iter_rows(min_row=1, max_row=1, values_only=True))
                assert plan_headers == (
                    "Hour starting",
                    "First KGÜP (MWh)",
                    "Actual (MWh)",
                    "Pyracast (MWh)",
                    "Reduction in deviation (MWh)",
                    "Comparison cutoff",
                    "Forecast type",
                    "Forecast publication time",
                    "Forecast time",
                    "Calculation time",
                )
                plan_rows = list(plan_sheet.iter_rows(min_row=2))
                api_plan_rows = [
                    (date.fromisoformat(d["date"]), row)
                    for d in api_auto["days"]
                    for row in d["plan_comparison"]["hours"]
                ]
                assert len(plan_rows) == len(api_plan_rows)
                for wb_row, (plan_day_date, api_row) in zip(plan_rows, api_plan_rows, strict=True):
                    start_local = datetime.fromisoformat(api_row["start"]).astimezone(ZONE)
                    assert wb_row[0].value == start_local.replace(tzinfo=None)
                    assert [wb_row[1].value, wb_row[2].value, wb_row[3].value] == [
                        api_row["planned_energy_mwh"],
                        api_row["actual_energy_mwh"],
                        api_row["forecast_energy_mwh"],
                    ]
                    if plan_day_date == local_day(-2):
                        expected_reduction = float(
                            abs(Decimal("4.5") - Decimal("4.0"))
                            - abs(Decimal("5.0") - Decimal("4.0"))
                        )
                        assert wb_row[4].value == expected_reduction
                    else:
                        in_dl = start_local.hour in daylight_hours
                        expected_reduction = (
                            rounded_mwh(
                                abs(Decimal("1.227") - Decimal("1.234"))
                                - abs(Decimal("1.236") - Decimal("1.234")),
                                quantum=Decimal("0.001"),
                            )
                            if in_dl
                            else 0.0
                        )
                        assert wb_row[4].value == expected_reduction
                    for idx in (1, 2, 3, 4):
                        assert wb_row[idx].number_format == "#,##0.000"

                retro_count = len(api_auto["days"][0]["plan_comparison"]["hours"])
                assert retro_count > 0
                # Retrospective day (-2): no publication time, has calculation time & comment
                first_retro = plan_rows[0]
                assert first_retro[6].value == "Model forecast (settings assumed)"
                assert first_retro[7].value is None
                assert first_retro[8].value is not None
                assert first_retro[9].value is not None
                assert first_retro[8].comment is not None
                assert "Uses plant settings approved after the forecast time." in (
                    first_retro[8].comment.text
                )
                # Live day (-1): Issued, has publication time, no calculation time, no comment
                first_live = plan_rows[retro_count]
                assert first_live[6].value == "Issued"
                assert first_live[7].value is not None
                assert first_live[9].value is None
                assert first_live[8].comment is None
        finally:
            book.close()

    # Automatic quarter day whose plan has no pre-cutoff forecast leaves provenance cells blank
    late_issue = _seed_quarter_day_for_workbook(read, -3, retrospective=False)
    stored_again(late_issue, issued_at=plan_day_start(read, -3) - timedelta(hours=1))
    official_day(read, mapping, -3, energy=dict.fromkeys(range(24), Decimal("4.5")))
    late_resp = read.client.get(
        read.path("performance/export"),
        {
            "start_date": local_day(-3).isoformat(),
            "end_date": local_day(-3).isoformat(),
            "plan_mode": "automatic",
        },
        headers={"Accept-Language": "en"},
    )
    assert late_resp.status_code == 200
    late_book = load_workbook(BytesIO(late_resp.content))
    try:
        first_unpaired = next(late_book["First KGÜP"].iter_rows(min_row=2, values_only=True))
        assert first_unpaired[6:10] == (None, None, None, None)
    finally:
        late_book.close()

    # (b) Live priced company plan (plan_source=company)
    company_plan(read, -1, {12: 6}, priced=True)
    api_live = read.read(
        "performance",
        start_date=local_day(-1).isoformat(),
        end_date=local_day(-1).isoformat(),
        plan_mode="live",
        plan_source="company",
    )
    for lang, expected_sheets in (
        ("en", ["Daily comparison", "15-minute comparison", "Submitted plan", "Forecast basis"]),
        (
            "tr",
            [
                "G\u00fcnl\u00fck kar\u015f\u0131la\u015ft\u0131rma",
                "15 dakikal\u0131k kar\u015f\u0131la\u015ft\u0131rma",
                "Bildirilen plan",
                "Tahmin temeli",
            ],
        ),
    ):
        resp = read.client.get(
            read.path("performance/export"),
            {
                "start_date": local_day(-1).isoformat(),
                "end_date": local_day(-1).isoformat(),
                "plan_mode": "live",
                "plan_source": "company",
            },
            headers={"Accept-Language": lang},
        )
        assert resp.status_code == 200
        book = load_workbook(BytesIO(resp.content))
        try:
            assert book.sheetnames == expected_sheets
            plan_sheet = book[expected_sheets[2]]
            assert plan_sheet.max_column == 9
            if lang == "en":
                [live_day] = api_live["days"]
                live_daily = next(book["Daily comparison"].iter_rows(min_row=2, max_row=2))
                assert [cell.value for cell in live_daily[:4]] == [
                    datetime.combine(local_day(-1), time()),
                    live_day["measured_energy_mwh"],
                    live_day["predicted_energy_mwh"],
                    live_day["error_mwh"],
                ]
                assert [cell.value for cell in live_daily[1:4]] == [13.57, 13.60, 0.02]
                for idx in (1, 2, 3):
                    assert live_daily[idx].number_format == "#,##0.00"
                live_q_rows = list(book["15-minute comparison"].iter_rows(min_row=2))
                assert len(live_q_rows) == len(live_day["hours"])
                for wb_row, api_row in zip(live_q_rows, live_day["hours"], strict=True):
                    assert [wb_row[2].value, wb_row[3].value, wb_row[4].value] == [
                        api_row["measured_energy_mwh"],
                        api_row["predicted_energy_mwh"],
                        api_row["error_mwh"],
                    ]
                    for idx in (2, 3, 4):
                        assert wb_row[idx].number_format == "#,##0.000"
                [live_plan_row] = list(plan_sheet.iter_rows(min_row=2))
                [api_plan_hour] = live_day["plan_comparison"]["hours"]
                expected_live_reduction = rounded_mwh(
                    abs(Decimal("6") - Decimal("1.234")) - abs(Decimal("1.236") - Decimal("1.234")),
                    quantum=Decimal("0.001"),
                )
                assert [cell.value for cell in live_plan_row[:5]] == [
                    datetime.combine(local_day(-1), time(12)),
                    api_plan_hour["planned_energy_mwh"],
                    api_plan_hour["actual_energy_mwh"],
                    api_plan_hour["forecast_energy_mwh"],
                    expected_live_reduction,
                ]
                assert [cell.value for cell in live_plan_row[1:5]] == [6.0, 1.234, 1.236, 4.764]
                for idx in (1, 2, 3, 4):
                    assert live_plan_row[idx].number_format == "#,##0.000"
                assert Decimal(str(live_plan_row[7].value)) == Decimal(api_plan_hour["savings"])
                assert live_plan_row[8].value == api_plan_hour["currency"]
        finally:
            book.close()

    # (c) Synthetic Berlin DST quarter workbook preserving UTC offset on both Start and End
    for dst_day, utc_start in (
        (date(2026, 3, 29), datetime(2026, 3, 29, 0, 45, tzinfo=UTC)),
        (date(2026, 10, 25), datetime(2026, 10, 25, 0, 45, tzinfo=UTC)),
    ):
        step = timedelta(minutes=15)
        rows = [
            DisplayedComparedHour(
                utc_start + idx * step,
                utc_start + (idx + 1) * step,
                1.0,
                1.25,
                0.25,
                False,
            )
            for idx in range(4)
        ]
        wb_bytes = comparison_workbook(
            {
                "tenant_id": 1,
                "workspace_name": "Delta",
                "region_id": 11,
                "plant_name": "Berlin",
                "timezone": "Europe/Berlin",
                "start_date": dst_day,
                "end_date": dst_day,
                "comparison_interval_minutes": 15,
                "days": [
                    {
                        "date": dst_day,
                        "forecast_basis": None,
                        "forecast_id": None,
                        "forecast_slot_at": utc_start,
                        "measured_energy_mwh": 4.0,
                        "predicted_energy_mwh": 5.0,
                        "error_mwh": 1.0,
                        "hours": rows,
                    }
                ],
            }
        )
        dst_book = load_workbook(BytesIO(wb_bytes))
        try:
            q_sheet = dst_book["15-minute comparison"]
            crossing_start = q_sheet["A2"]
            crossing_end = q_sheet["B2"]
            assert "UTC" in crossing_start.number_format
            assert "UTC" in crossing_end.number_format
        finally:
            dst_book.close()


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
    company_plan(read, -1, {12: 6}, priced=True)

    viewer = User.objects.create_user("quarter-viewer")
    Membership.objects.create(tenant=read.system.tenant, user=viewer)
    other_tenant = Tenant.objects.create(name="Foreign")
    other_user = User.objects.create_user("foreign-member")
    Membership.objects.create(tenant=other_tenant, user=other_user, role=WorkspaceRole.ADMIN)

    query = {
        "start_date": local_day(-1).isoformat(),
        "end_date": local_day(-1).isoformat(),
        "plan_mode": "live",
        "plan_source": "company",
    }

    # Admin sees quarter comparison + costs
    admin_json = read.read("performance", **query)
    assert all(
        datetime.fromisoformat(r["end"]) - datetime.fromisoformat(r["start"])
        == timedelta(minutes=15)
        for r in admin_json["days"][0]["hours"]
    )
    assert admin_json["comparison_interval_minutes"] == 15
    assert admin_json["plan_comparison"]["financial_scenario"] is not None
    admin_xlsx = read.client.get(
        read.path("performance/export"), query, headers={"Accept-Language": "en"}
    )
    assert admin_xlsx.status_code == 200
    admin_book = load_workbook(BytesIO(admin_xlsx.content))
    try:
        assert "15-minute comparison" in admin_book.sheetnames
        assert admin_book["Submitted plan"].max_column == 9
    finally:
        admin_book.close()

    # Viewer sees quarter comparison without costs
    viewer_client = Client()
    viewer_client.force_login(viewer)
    viewer_resp = viewer_client.get(read.path("performance"), query)
    assert viewer_resp.status_code == 200
    viewer_body = viewer_resp.json()
    assert viewer_body["comparison_interval_minutes"] == 15
    assert viewer_body["plan_comparison"]["financial_scenario"] is None
    viewer_xlsx = viewer_client.get(
        read.path("performance/export"), query, headers={"Accept-Language": "en"}
    )
    assert viewer_xlsx.status_code == 200
    viewer_book = load_workbook(BytesIO(viewer_xlsx.content))
    try:
        assert "15-minute comparison" in viewer_book.sheetnames
        assert viewer_book["Submitted plan"].max_column == 7
    finally:
        viewer_book.close()

    # Confidentiality check: no weather source / model / method names in JSON or XLSX XML
    forbidden = ("solcast", "open-meteo", "open_blend", "icon_eu", "ecmwf", "gfs")
    lower_json = json.dumps(viewer_body).lower()
    for word in forbidden:
        assert word not in lower_json
    with ZipFile(BytesIO(viewer_xlsx.content)) as archive:
        lower_xml = b"\n".join(archive.read(name) for name in archive.namelist()).decode().lower()
    for word in forbidden:
        assert word not in lower_xml

    # Unauthenticated => 401
    anon = Client()
    assert anon.get(read.path("performance"), query).status_code == 401
    assert anon.get(read.path("performance/export"), query).status_code == 401

    # Foreign tenant => 403 or 404
    foreign = Client()
    foreign.force_login(other_user)
    assert foreign.get(read.path("performance"), query).status_code in (403, 404)
    assert foreign.get(read.path("performance/export"), query).status_code in (403, 404)


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("interval_minutes", [60, 15])
@pytest.mark.parametrize("language", ["en", "tr"])
def test_licensed_automatic_workbook_separates_plan_gates_at_60m_and_15m(
    series_reads: SeriesReads,
    interval_minutes: int,
    language: str,
) -> None:
    from copy import deepcopy

    from pyracast.accounts.authorization import Member
    from pyracast.plants.operations import set_plant_forecast_interval

    read = series_reads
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
    if interval_minutes == 15:
        set_plant_forecast_interval(
            Member(read.system.member),
            read.system.tenant.pk,
            read.system.region.pk,
            read.plant.pk,
            15,
        )
        read.plant.refresh_from_db()

    day = local_day(-1)
    prev = day - timedelta(days=1)
    start = plan_day_start(read, -1)
    daylight_hours = range(7, 18)

    if interval_minutes == 15:
        config = read.plant.current_configuration
        assert config is not None
        step = timedelta(minutes=15)
        ProductionObservation.objects.bulk_create(
            ProductionObservation(
                plant=read.plant,
                configuration=config,
                measurement_basis=config.measurement_basis,
                code_run=config.code_run,
                starts_at=start + idx * step,
                ends_at=start + (idx + 1) * step,
                energy_mwh=Decimal("5.0") if (idx // 4) in daylight_hours else Decimal("0"),
                quality="valid",
                source="meter",
                recorded_by=read.system.member,
            )
            for idx in range(96)
        )
    else:
        read.meter(-1, energy_mwh=0, by_hour=dict.fromkeys(daylight_hours, 20.0))

    mapping = official_mapping(read, MeasurementBasis.NET_EXPORT)
    official_day(read, mapping, -1, energy=dict.fromkeys(daylight_hours, Decimal("23")))

    # Sale gate (09:00 -> 28 MW), Plan gate (14:00 -> 25 MW), Late closest-pick (18:00 -> 21 MW).
    sale_slot = datetime.combine(prev, time(9, 0), ZONE).astimezone(UTC)
    plan_slot = datetime.combine(prev, time(14, 0), ZONE).astimezone(UTC)
    late_slot = datetime.combine(prev, time(18, 0), ZONE).astimezone(UTC)
    sale_issue = read.issue(-1, slot_at=sale_slot, issued_at=sale_slot, power_mw=28)
    plan_issue = read.issue(-1, slot_at=plan_slot, issued_at=plan_slot, power_mw=25)
    late_issue = read.issue(-1, slot_at=late_slot, issued_at=late_slot, power_mw=21)
    if interval_minutes == 15:
        step = timedelta(minutes=15)
        for iss in (sale_issue, plan_issue, late_issue):
            assert iss.payloads is not None
            hourly = deepcopy(iss.payloads["60"])
            q_payload = deepcopy(hourly)
            q_payload["resolution_minutes"] = 15
            q_payload["intervals"] = [
                {
                    "start": (datetime.fromisoformat(row["start"]) + q * step).isoformat(),
                    "end": (datetime.fromisoformat(row["start"]) + (q + 1) * step).isoformat(),
                    "mean_power_mw": row["mean_power_mw"],
                    "energy_mwh": row["energy_mwh"] / 4.0,
                    "partial_energy_mwh": row["energy_mwh"] / 4.0,
                    "coverage_fraction": 1.0,
                    "complete": True,
                    "quality_flags": [],
                }
                for row in hourly["intervals"]
                for q in range(4)
            ]
            stored_again(
                iss,
                payloads={"15": q_payload, "60": hourly},
                outage_scenarios={"15": None, "60": None},
            )

    query = {
        "start_date": day.isoformat(),
        "end_date": day.isoformat(),
        "plan_mode": "automatic",
    }
    api = read.read("performance", **query)
    [api_day] = api["days"]
    assert api_day["predicted_energy_mwh"] == pytest.approx(231.0)
    assert api_day["error_mwh"] == pytest.approx(11.0)
    api_plan = api_day["plan_comparison"]
    assert api_plan["forecast_energy_mwh"] == pytest.approx(275.0)
    assert api_plan["forecast_error_mwh"] == pytest.approx(55.0)
    assert api_plan["plan_error_mwh"] == pytest.approx(33.0)
    assert api_plan["daily_verdict"]["closer"] == "plan"

    # P5(b): confidentiality — no private fields on counted_forecasts.
    forbidden_keys = {
        "forecast_id",
        "issue_id",
        "version_id",
        "committed_at",
        "incident_revision_ids",
        "overlay_revision_ids",
        "retrieved_at",
        "forecast_basis",
    }
    counted = api_day["counted_forecasts"]
    assert set(counted) == {"sale", "plan"}
    for gate_name in ("sale", "plan"):
        assert set(counted[gate_name]).isdisjoint(forbidden_keys)

    resp = read.client.get(
        read.path("performance/export"), query, headers={"Accept-Language": language}
    )
    assert resp.status_code == 200
    wb = load_workbook(BytesIO(resp.content))
    try:
        if language == "tr":
            daily_name = "Günlük karş\u0131laşt\u0131rma"
            intervals_name = (
                "15 dakikal\u0131k karş\u0131laşt\u0131rma"
                if interval_minutes == 15
                else "Saatlik karş\u0131laşt\u0131rma"
            )
            plan_name = "İlk KGÜP"
            basis_name = "Tahmin temeli"
            sale_col_label = "GÖP tahmini · 12:30 (MWh)"
            sale_time_label = "GÖP tahmin zaman\u0131"
            plan_col_label = "Plan bildirimi tahmini · 15:30 (MWh)"
            plan_time_label = "Plan bildirimi tahmin zaman\u0131"
            first_plan_label = "İlk plan (KGÜP) (MWh)"
            sale_basis_label = "GÖP tahmini · 12:30"
            plan_basis_label = "Plan bildirimi tahmini · 15:30"
        else:
            daily_name = "Daily comparison"
            intervals_name = (
                "15-minute comparison" if interval_minutes == 15 else "Hourly comparison"
            )
            plan_name = "First KGÜP"
            basis_name = "Forecast basis"
            sale_col_label = "Forecast at sale · 12:30 (MWh)"
            sale_time_label = "Sale forecast time"
            plan_col_label = "Forecast at plan submission · 15:30 (MWh)"
            plan_time_label = "Plan submission forecast time"
            first_plan_label = "First plan (KGÜP) (MWh)"
            sale_basis_label = "Forecast at sale · 12:30"
            plan_basis_label = "Forecast at plan submission · 15:30"

        # Separate First KGÜP sheet at BOTH 60-min and 15-min resolutions!
        assert wb.sheetnames == [daily_name, intervals_name, plan_name, basis_name]

        # Hourly / 15-minute comparison is purely ordinary Pyracast (21 MW), no plan column.
        intervals_headers = _rows(wb[intervals_name])[0]
        assert first_plan_label not in intervals_headers
        assert all("KGÜP" not in str(h) for h in intervals_headers)
        intervals_rows = _rows(wb[intervals_name])[1:]
        pyracast_expected = 21.0 / 4.0 if interval_minutes == 15 else 21.0
        assert any(row[3] == pytest.approx(pyracast_expected) for row in intervals_rows)

        # First KGÜP sheet carries both counted gates and both forecast_slot_at source times.
        plan_headers = _rows(wb[plan_name])[0]
        assert first_plan_label in plan_headers
        assert sale_col_label in plan_headers
        assert plan_col_label in plan_headers
        assert sale_time_label in plan_headers
        assert plan_time_label in plan_headers
        plan_rows = _rows(wb[plan_name])[1:]
        assert len(plan_rows) == 11
        sale_idx = plan_headers.index(sale_col_label)
        plan_idx = plan_headers.index(plan_col_label)
        first_plan_idx = plan_headers.index(first_plan_label)
        sale_time_idx = plan_headers.index(sale_time_label)
        plan_time_idx = plan_headers.index(plan_time_label)
        assert plan_rows[0][first_plan_idx] == pytest.approx(23.0)
        assert plan_rows[0][sale_idx] == pytest.approx(28.0)
        assert plan_rows[0][plan_idx] == pytest.approx(25.0)
        assert plan_rows[0][sale_time_idx] == sale_slot.astimezone(ZONE).replace(tzinfo=None)
        assert plan_rows[0][plan_time_idx] == plan_slot.astimezone(ZONE).replace(tzinfo=None)

        # Daily comparison keeps ordinary Pyracast MAE (1.0) distinct from Plan-gate MAE (5.0).
        daily_headers = _rows(wb[daily_name])[0]
        daily_row = _rows(wb[daily_name])[1]
        assert sale_col_label in daily_headers
        assert plan_col_label in daily_headers
        assert daily_row[daily_headers.index(sale_col_label)] == pytest.approx(308.0)
        assert daily_row[daily_headers.index(plan_col_label)] == pytest.approx(275.0)
        assert daily_row[2] == pytest.approx(231.0)
        # Ordinary MAE is 1.0 MW, paired plan-gate MAE is 5.0 MW, KGÜP MAE is 3.0 MW.
        assert 1.0 in daily_row
        assert 5.0 in daily_row
        assert 3.0 in daily_row
        if language == "tr":
            assert all("Sat\u0131ş" not in str(h) for h in daily_headers)
            assert all("Sat\u0131ş" not in str(h) for h in plan_headers)

        # Forecast basis records distinct entries for Daily comparison, Sale gate, and Plan gate.
        basis_rows = list(wb[basis_name].iter_rows(min_row=8, values_only=True))
        applies_to = [row[1] for row in basis_rows]
        assert daily_name in applies_to
        assert sale_basis_label in applies_to
        assert plan_basis_label in applies_to
    finally:
        wb.close()


@pytest.mark.django_db(transaction=True)
def test_licensed_automatic_workbook_omits_duplicate_gate_basis_when_issue_matches_ordinary(
    series_reads: SeriesReads,
) -> None:
    read = series_reads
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
    read.meter(-1, energy_mwh=20)
    mapping = official_mapping(read, MeasurementBasis.NET_EXPORT)
    official_day(read, mapping, -1, energy=dict.fromkeys(range(7, 18), Decimal("23")))
    # Single pre-12:25 issue serves ordinary Daily comparison AND both gates identically.
    read.issue(
        -1,
        slot_at=datetime.combine(prev, time(9, 50), ZONE).astimezone(UTC),
        issued_at=datetime.combine(prev, time(9, 55), ZONE).astimezone(UTC),
        power_mw=21,
    )
    response = read.client.get(
        read.path("performance/export"),
        {
            "start_date": day.isoformat(),
            "end_date": day.isoformat(),
            "plan_mode": "automatic",
        },
        headers={"Accept-Language": "en"},
    )
    assert response.status_code == 200
    wb = load_workbook(BytesIO(response.content))
    try:
        basis_rows = list(wb["Forecast basis"].iter_rows(min_row=8, values_only=True))
        assert [row[1] for row in basis_rows] == ["Daily comparison"]
    finally:
        wb.close()
