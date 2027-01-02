import time
from collections.abc import Mapping
from copy import deepcopy
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from datetime import time as clock_time
from decimal import Decimal
from io import BytesIO
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from django.contrib.auth.models import User
from django.test import Client
from django.utils import timezone as django_timezone
from openpyxl import load_workbook

from pyracast.accounts.authorization import Member
from pyracast.accounts.models import Membership, Tenant, WorkspaceRole
from pyracast.incidents.models import (
    IncidentKind,
    OutageCandidate,
    OutageCandidateKind,
    OutageEffect,
    OutageReviewStatus,
    PlantIncident,
    StopDecision,
)
from pyracast.incidents.operations import finish_incident, save_incident
from pyracast.local_time import local_day_bounds
from pyracast.metering.models import EpiasConnection
from pyracast.method_forecasts.capacity_save import save_capacity
from pyracast.plants import api as plants_api
from pyracast.plants.capacity import Add, CapacityArray, Row
from pyracast.plants.comparison_figure import Figure, parse_figure_intervals
from pyracast.plants.display_units import display_units_for
from pyracast.plants.measurements import production_date_bounds
from pyracast.plants.models import (
    LicenceKind,
    MeasurementBasis,
    MountKind,
    Plant,
    PlantConfiguration,
    ProductionObservation,
    RegimeOrigin,
    SellerKind,
)
from pyracast.plants.plant_export import (
    ExportCapacityStep,
    ExportDay,
    ExportInterval,
    ExportOutage,
    ExportRegimeStep,
    PlantExportData,
    _mounting_of,
)
from pyracast.plants.plant_export_workbook import (
    plant_export_workbook,
    write_plant_export_workbook,
)
from pyracast.plants.regime import InitialRegime, declare_initial_regime
from pyracast.regions.models import Region
from pyracast.xlsx import (
    XLSX_MIME,
    Column,
    ColumnKind,
    TableSheet,
    Workbook,
    day,
    moment,
    number,
    render,
)
from tests.support.domain import NOW
from tests.support.immutable_rows import replace_rows
from tests.support.invariants import stored_again
from tests.support.meter_periods import meter_source
from tests.support.series_reads import (
    HOUR,
    SeriesReads,
    company_plan,
    local_day,
    official_day,
    official_mapping,
    plan_day_start,
)
from tests.support.series_reads import series_reads_fixture as series_reads_fixture
from tests.support.settlement_snapshots import settlement
from tests.support.support_visits import operator_in_visit, support_headers

pytestmark = pytest.mark.django_db(transaction=True, databases=["default", "auth_cache"])

ZONE = ZoneInfo("Europe/Istanbul")


def _load(response_bytes: bytes) -> dict[str, list[list[object]]]:
    wb = load_workbook(BytesIO(response_bytes))
    return {
        sheet.title: [list(row) for row in sheet.iter_rows(values_only=True)]
        for sheet in wb.worksheets
    }


def test_plant_export_covers_capacity_step_outage_missing_days_and_no_plan(
    series_reads: SeriesReads,
) -> None:
    # Add a second capacity step in the record so Plant facts carry both steps.
    revision = series_reads.plant.capacity_revisions.order_by("-revision").first()
    assert revision is not None
    save_capacity(
        Member(series_reads.system.member),
        series_reads.system.tenant.pk,
        series_reads.system.region.pk,
        series_reads.plant.pk,
        revision.revision,
        Add(Row(0, local_day(-3), 76.0, 96.0, 4)),
    )
    declare_initial_regime(
        series_reads.system.member,
        series_reads.plant,
        series_reads.system.region,
        InitialRegime(licence_kind=LicenceKind.LICENSED, seller=SellerKind.SELF),
        local_day(-30),
        origin=RegimeOrigin.WORKSPACE,
    )

    # Day -5: full production + morning forecast
    # Day -4: missing day (no readings, no forecast)
    # Day -3: partial production (2 daylight hours) + morning forecast + full outage 11:00-13:00
    # Day -2: retrospective forecast only (no readings)
    # Day +1: forward live forecast
    series_reads.meter(-5, energy_mwh=0.0, by_hour={9: 40, 10: 55, 11: 60, 12: 58, 13: 50, 14: 35})
    series_reads.issue(-5, power_mw=50.0)
    day_m3 = plan_day_start(series_reads, -3)
    cfg = series_reads.plant.current_configuration
    assert cfg is not None
    ProductionObservation.objects.bulk_create(
        ProductionObservation(
            plant=series_reads.plant,
            configuration=cfg,
            measurement_basis=cfg.measurement_basis,
            code_run=cfg.code_run,
            starts_at=day_m3 + hour * HOUR,
            ends_at=day_m3 + (hour + 1) * HOUR,
            energy_mwh=Decimal(val),
            recorded_by=series_reads.system.member,
            source="meter",
        )
        for hour, val in ((9, 38), (10, 42))
    )
    series_reads.issue(-3, power_mw=45.0)
    series_reads.retrospective(-2, clock_time(9, 0), power_mw=40.0)
    series_reads.issue(1, power_mw=52.0)

    outage_day_start = plan_day_start(series_reads, -3)
    save_incident(
        Member(series_reads.system.member),
        series_reads.system.tenant.pk,
        series_reads.system.region.pk,
        series_reads.plant.pk,
        kind=IncidentKind.INVERTER,
        title="=SUM(A1:A2) inverter trip",
        notes="+49 123 check breaker",
        starts_at=outage_day_start + 11 * HOUR,
        ends_at=outage_day_start + 13 * HOUR,
        effect=OutageEffect.PLANT_STOPPED,
        stations_out=[],
        available_dc_mw=None,
    )
    # Outage outside explicit range is excluded there, but included in all-data.
    outside_start = plan_day_start(series_reads, -20)
    save_incident(
        Member(series_reads.system.member),
        series_reads.system.tenant.pk,
        series_reads.system.region.pk,
        series_reads.plant.pk,
        kind=IncidentKind.MAINTENANCE,
        title="Earlier wash",
        notes="",
        starts_at=outside_start + 8 * HOUR,
        ends_at=outside_start + 10 * HOUR,
        effect=OutageEffect.UNKNOWN,
        stations_out=[],
        available_dc_mw=None,
    )

    query = {"start_date": local_day(-5).isoformat(), "end_date": local_day(1).isoformat()}
    response = series_reads.client.get(
        series_reads.path("export"), query, headers={"Accept-Language": "en"}
    )
    assert response.status_code == 200
    assert response["Content-Type"] == XLSX_MIME
    assert response["Cache-Control"] == "private, no-store"
    assert ".xlsx" in response["Content-Disposition"]

    wb = load_workbook(BytesIO(response.getvalue()))
    assert wb.sheetnames == ["Hours", "Daily", "Outages", "Plant"]

    hours = wb["Hours"]
    assert hours.freeze_panes == "A2"
    hour_headers = [hours.cell(1, col).value for col in range(1, hours.max_column + 1)]
    assert hour_headers == [
        "Date",
        "Start",
        "End",
        "Production (MWh)",
        "Forecast (MWh)",
        "Note",
    ]
    # No plan held => Plan column omitted.
    assert not any("Plan" in str(h) for h in hour_headers)
    # Real Excel date/time and numeric types.
    assert hours["A2"].is_date
    assert hours["B2"].is_date
    assert hours["C2"].is_date
    assert hours["D2"].data_type == "n"
    assert hours["E2"].data_type == "n"

    # Daylight only: no night hours (00:00..04:00 or 21:00..23:00).
    hour_rows: list[list[Any]] = [list(row) for row in hours.iter_rows(min_row=2, values_only=True)]
    assert all(isinstance(row[1], datetime) and 5 <= row[1].hour <= 19 for row in hour_rows)
    # Missing day (-4) emits no blank rows on Hours sheet.
    hour_dates = {row[0].date() for row in hour_rows if isinstance(row[0], datetime)}
    assert local_day(-4) not in hour_dates
    assert local_day(-5) in hour_dates
    assert local_day(-3) in hour_dates
    assert local_day(-2) in hour_dates
    assert local_day(1) in hour_dates

    # Daily sheet has every calendar day in range and reconciles with Hours sheet.
    daily = wb["Daily"]
    daily_rows: list[list[Any]] = [
        list(row) for row in daily.iter_rows(min_row=2, values_only=True)
    ]
    assert [row[0].date() for row in daily_rows] == [
        local_day(-5) + timedelta(days=offset) for offset in range(7)
    ]
    by_day = {row[0].date(): row for row in daily_rows}
    assert by_day[local_day(-4)][1] is None
    assert by_day[local_day(-4)][2] is None
    assert by_day[local_day(-4)][3] == "No data"
    # Day -3 has partial production (only 2 daylight hours) => Daily Production is empty.
    assert by_day[local_day(-3)][1] is None
    assert "Incomplete production" in str(by_day[local_day(-3)][3])
    assert "Outage" in str(by_day[local_day(-3)][3])
    assert "Model forecast" in str(by_day[local_day(-2)][3])

    # Exact sum reconciliation between Hours and Daily for every complete day.
    for target in hour_dates:
        day_hours = [row for row in hour_rows if row[0].date() == target]
        prod_sum = sum(Decimal(str(r[3])) for r in day_hours if r[3] is not None)
        fc_sum = sum(Decimal(str(r[4])) for r in day_hours if r[4] is not None)
        if by_day[target][1] is not None:
            assert Decimal(str(by_day[target][1])) == prod_sum
        if by_day[target][2] is not None:
            assert Decimal(str(by_day[target][2])) == fc_sum

    # Outages sheet has only the overlapping outage and keeps formula-like text safe.
    outages = wb["Outages"]
    assert outages.max_row == 2
    assert outages["A2"].value == "=SUM(A1:A2) inverter trip"
    assert outages["A2"].data_type == "s"
    assert outages["A2"].number_format == "@"
    assert outages["I1"].value == "Grid limit (MW AC)"
    assert outages["I2"].value is None
    assert outages["J2"].value == "+49 123 check breaker"
    assert outages["J2"].data_type == "s"

    # Plant sheet carries facts, forecast note, capacity steps, and licence/sales history.
    plant_sheet = wb["Plant"]
    assert plant_sheet.freeze_panes == "A2"
    assert [plant_sheet["A1"].value, plant_sheet["B1"].value] == ["Detail", "Value"]
    plant_rows = [list(row) for row in plant_sheet.iter_rows(values_only=True)]
    flat_text = [str(cell) for row in plant_rows for cell in row if cell is not None]
    assert any("day-ahead forecast" in cell for cell in flat_text)
    assert any("What would our model have forecast that day?" in cell for cell in flat_text)
    assert "Türkiye time (UTC+3)" in flat_text
    assert "Capacity history" in flat_text
    assert "Licence and sales" in flat_text
    assert "Licensed" in flat_text
    # First day, Last day, and Prepared on are real Excel dates without internal (#id) tags.
    assert plant_sheet["B4"].is_date
    assert plant_sheet["B5"].is_date
    assert plant_sheet["B6"].is_date
    assert "(#" not in str(plant_sheet["B2"].value)
    assert "(#" not in str(plant_sheet["B3"].value)
    # Capacity step 96.0 MWp on local_day(-3) appears.
    assert any(
        row[0] and getattr(row[0], "date", lambda: None)() == local_day(-3) and row[1] == 96.0
        for row in plant_rows
    )

    # All-data export (no dates) includes both outages and spans full history.
    all_response = series_reads.client.get(
        series_reads.path("export"), headers={"Accept-Language": "tr"}
    )
    assert all_response.status_code == 200
    tr_wb = load_workbook(BytesIO(all_response.getvalue()))
    assert tr_wb.sheetnames == ["Saatler", "Günlük", "Kesintiler", "Santral"]
    assert tr_wb["Kesintiler"].max_row == 3


def test_plant_export_includes_official_plan_only_and_connection_states(
    series_reads: SeriesReads,
) -> None:
    mapping = official_mapping(series_reads, MeasurementBasis.NET_EXPORT)
    official_day(series_reads, mapping, -3, energy={10: 44, 11: 50, 12: 52})
    # Company plan without official KGUP is ignored (matching Comparison).
    company_plan(series_reads, -2, {10: 30, 11: 35, 12: 38})
    series_reads.meter(-3, by_hour={10: 43, 11: 49, 12: 51})
    series_reads.issue(-3, power_mw=48.0)
    series_reads.meter(-2, by_hour={10: 31, 11: 34, 12: 39})
    series_reads.issue(-2, power_mw=36.0)

    conn, _ = EpiasConnection.objects.update_or_create(
        plant=series_reads.plant,
        defaults={
            "provider_plant_id": 99,
            "eic": "40W0000000000099",
            "name": "Test Plant EIC",
            "enabled": True,
        },
    )

    response = series_reads.client.get(
        series_reads.path("export"),
        {"start_date": local_day(-3).isoformat(), "end_date": local_day(-2).isoformat()},
        headers={"Accept-Language": "en"},
    )
    assert response.status_code == 200
    sheets = _load(response.getvalue())
    assert "Plan (MWh)" in sheets["Hours"][0]
    assert "Plan (MWh)" in sheets["Daily"][0]
    plan_col = sheets["Daily"][0].index("Plan (MWh)")
    # Day -3 has official plan (44+50+52 = 146); Day -2 has company plan only => empty.
    assert sheets["Daily"][1][plan_col] == pytest.approx(146.0)
    assert sheets["Daily"][2][plan_col] is None
    plant_text = "\n".join(str(cell) for row in sheets["Plant"] for cell in row if cell is not None)
    assert "40W0000000000099" in plant_text

    # Disabled connection without operator hold omits market code; operator hold keeps it.
    conn.enabled = False
    conn.reconnect_required = False
    conn.save(update_fields=["enabled", "reconnect_required"])
    disabled_sheets = _load(
        series_reads.client.get(
            series_reads.path("export"),
            {"start_date": local_day(-3).isoformat(), "end_date": local_day(-3).isoformat()},
        ).getvalue()
    )
    disabled_text = "\n".join(
        str(cell) for row in disabled_sheets["Plant"] for cell in row if cell is not None
    )
    assert "40W0000000000099" not in disabled_text

    conn.reconnect_required = True
    conn.save(update_fields=["reconnect_required"])
    held_sheets = _load(
        series_reads.client.get(
            series_reads.path("export"),
            {"start_date": local_day(-3).isoformat(), "end_date": local_day(-3).isoformat()},
        ).getvalue()
    )
    held_text = "\n".join(
        str(cell) for row in held_sheets["Plant"] for cell in row if cell is not None
    )
    assert "40W0000000000099" in held_text


def test_plant_export_enforces_tenancy_support_visit_validation_and_lock(
    series_reads: SeriesReads,
) -> None:
    url = series_reads.path("export")
    # Anonymous refused.
    assert Client().get(url).status_code == 401

    # Outsider refused.
    outsider = User.objects.create_user(username="outsider@example.test", email="o@example.test")
    other_tenant = Tenant.objects.create(name="Other Firm")
    Membership.objects.create(tenant=other_tenant, user=outsider, role=WorkspaceRole.ADMIN)
    other_client = Client()
    other_client.force_login(outsider)
    assert other_client.get(url).status_code in (403, 404)

    # Support visit allowed as read-only.
    visitor, visit = operator_in_visit(series_reads.system.tenant)
    support_resp = visitor.get(url, headers=support_headers(visitor, visit))
    assert support_resp.status_code == 200
    assert support_resp["Content-Type"] == XLSX_MIME

    # Validation errors.
    assert (
        series_reads.client.get(url, {"start_date": local_day(-2).isoformat()}).status_code == 400
    )
    assert (
        series_reads.client.get(
            url,
            {"start_date": local_day(-1).isoformat(), "end_date": local_day(-3).isoformat()},
        ).status_code
        == 400
    )
    assert (
        series_reads.client.get(
            url, {"start_date": "1999-01-01", "end_date": "1999-01-02"}
        ).status_code
        == 400
    )
    assert (
        series_reads.client.get(
            url, {"start_date": "2010-01-01", "end_date": "2025-01-01"}
        ).status_code
        == 400
    )

    # Non-blocking single-export lock leaves the other gunicorn thread free.
    assert plants_api._plant_export.acquire(blocking=False)
    try:
        busy = series_reads.client.get(url)
        assert busy.status_code == 429
        assert "Retry-After" in busy
    finally:
        plants_api._plant_export.release()


def test_plant_export_respects_delivery_off_and_empty_plant(
    series_reads: SeriesReads,
) -> None:
    series_reads.issue(1, power_mw=52.0)
    Region.objects.filter(pk=series_reads.system.region.pk).update(
        delivery_ends_at=local_day_bounds(local_day(-2), series_reads.system.region.timezone)[0]
    )
    response = series_reads.client.get(
        series_reads.path("export"),
        {"start_date": local_day(1).isoformat(), "end_date": local_day(1).isoformat()},
    )
    assert response.status_code == 200
    sheets = _load(response.getvalue())
    # Tomorrow's forecast is hidden while delivery is off (header row only).
    assert len(sheets["Hours"]) == 1
    assert sheets["Daily"][1][2] is None
    # "Everything" also hides tomorrow's forecast when delivery is off.
    all_resp = series_reads.client.get(series_reads.path("export"))
    assert all_resp.status_code == 200
    assert len(_load(all_resp.getvalue())["Hours"]) == 1


def test_plant_export_dst_fold_and_quarter_hour_resolution(
    series_reads: SeriesReads,
) -> None:
    # Switch region/config to Europe/Berlin for DST fold check (2026-10-25).
    Region.objects.filter(pk=series_reads.system.region.pk).update(
        timezone="Europe/Berlin", latitude=52.5, longitude=13.4
    )
    cfg = series_reads.plant.current_configuration
    assert cfg is not None
    replace_rows(
        PlantConfiguration.objects.filter(pk=cfg.pk),
        timezone="Europe/Berlin",
        latitude=52.5,
        longitude=13.4,
    )
    cfg.refresh_from_db()
    series_reads.plant.forecast_interval_minutes = 15
    series_reads.plant.save(update_fields=["forecast_interval_minutes"])
    series_reads.plant.refresh_from_db()

    dst_day = date(2026, 10, 25)
    start_utc, _ = local_day_bounds(dst_day, "Europe/Berlin")
    ProductionObservation.objects.bulk_create(
        ProductionObservation(
            plant=series_reads.plant,
            configuration=cfg,
            measurement_basis=MeasurementBasis.NET_EXPORT,
            starts_at=start_utc + timedelta(minutes=15 * i),
            ends_at=start_utc + timedelta(minutes=15 * (i + 1)),
            energy_mwh=Decimal("1.250"),
            quality="valid",
            source="meter",
            recorded_by=series_reads.system.member,
            code_run=cfg.code_run,
        )
        for i in range(4 * 10, 4 * 14)
    )

    response = series_reads.client.get(
        series_reads.path("export"),
        {"start_date": dst_day.isoformat(), "end_date": dst_day.isoformat()},
        headers={"Accept-Language": "en"},
    )
    assert response.status_code == 200
    wb = load_workbook(BytesIO(response.getvalue()))
    assert wb.sheetnames[:2] == ["Hours", "15 minutes"]
    sheet = wb["15 minutes"]
    assert sheet.max_row > 20

    # Ranges over 366 days omit "15 minutes" and note the cap on the Plant sheet.
    long_resp = series_reads.client.get(
        series_reads.path("export"),
        {"start_date": "2025-10-01", "end_date": "2026-10-25"},
        headers={"Accept-Language": "en"},
    )
    assert long_resp.status_code == 200
    long_wb = load_workbook(BytesIO(long_resp.getvalue()))
    assert "15 minutes" not in long_wb.sheetnames
    plant_values = [
        str(cell)
        for row in long_wb["Plant"].iter_rows(values_only=True)
        for cell in row
        if cell is not None
    ]
    assert any("366 days" in value for value in plant_values)

    # Verify DST fold formatting directly via shared xlsx helper.
    fold0 = datetime(2026, 10, 25, 2, 0, tzinfo=ZoneInfo("Europe/Berlin"), fold=0)
    fold1 = datetime(2026, 10, 25, 2, 0, tzinfo=ZoneInfo("Europe/Berlin"), fold=1)
    m0 = moment(fold0)
    m1 = moment(fold1)
    assert getattr(m0, "utc_offset", None) == "UTC+02:00"
    assert getattr(m1, "utc_offset", None) == "UTC+01:00"
    pre_epoch = moment(datetime(1899, 1, 1, 10, 0, tzinfo=UTC))
    assert getattr(pre_epoch, "value", "").startswith("1899-01-01")


def test_full_year_export_size_and_speed_in_postgres(series_reads: SeriesReads) -> None:
    end = local_day(-1)
    start = end - timedelta(days=364)
    cfg = series_reads.plant.current_configuration
    assert cfg is not None

    # Bulk insert 365 days x 10 daylight hours = 3,650 real PostgreSQL production rows.
    observations = []
    day = start
    while day <= end:
        day_start, _ = local_day_bounds(day, cfg.timezone)
        for hour in range(7, 17):
            observations.append(
                ProductionObservation(
                    plant=series_reads.plant,
                    configuration=cfg,
                    measurement_basis=MeasurementBasis.NET_EXPORT,
                    starts_at=day_start + hour * HOUR,
                    ends_at=day_start + (hour + 1) * HOUR,
                    energy_mwh=Decimal("12.345"),
                    quality="valid",
                    source="meter",
                    recorded_by=series_reads.system.member,
                    code_run=cfg.code_run,
                )
            )
        day += timedelta(days=1)
    ProductionObservation.objects.bulk_create(observations, batch_size=1000)

    t0 = time.perf_counter()
    response = series_reads.client.get(
        series_reads.path("export"),
        {"start_date": start.isoformat(), "end_date": end.isoformat()},
        headers={"Accept-Language": "en"},
    )
    elapsed = time.perf_counter() - t0
    assert response.status_code == 200
    raw = response.getvalue()
    assert elapsed < 5.0, f"1-year hourly export took {elapsed:.2f}s (limit 5s)"
    assert len(raw) < 512_000

    wb = load_workbook(BytesIO(raw), read_only=True)
    assert wb.sheetnames == ["Hours", "Daily", "Outages", "Plant"]
    daily_count = sum(1 for _ in wb["Daily"].iter_rows(min_row=2))
    hour_count = sum(1 for _ in wb["Hours"].iter_rows(min_row=2))
    assert daily_count == 365
    assert hour_count >= 3650
    wb.close()


def test_quarter_hour_year_workbook_stays_compact() -> None:
    units = display_units_for(0.8, "unlicensed")
    start = date(2026, 1, 1)
    base = datetime(2026, 1, 1, 6, 0, tzinfo=ZONE)
    days = []
    for offset in range(365):
        day = start + timedelta(days=offset)
        day_base = base + timedelta(days=offset)
        intervals = tuple(
            ExportInterval(
                day=day,
                start=(day_base + timedelta(minutes=15 * i)).astimezone(UTC),
                end=(day_base + timedelta(minutes=15 * (i + 1))).astimezone(UTC),
                actual_mwh=Decimal("0.150"),
                forecast_mwh=Decimal("0.155"),
                plan_mwh=None,
                outage=False,
                curtailed=False,
                provisional=False,
                calculated_afterwards=False,
            )
            for i in range(48)
        )
        days.append(
            ExportDay(
                date=day,
                production_mwh=Decimal("7.200"),
                forecast_mwh=Decimal("7.440"),
                plan_mwh=None,
                has_production=True,
                has_forecast=True,
                has_outage=False,
                has_unknown_outage=False,
                provisional=False,
                calculated_afterwards=False,
                is_past=True,
                is_today=False,
                intervals=intervals[:12],
                quarter_intervals=intervals,
            )
        )
    data = PlantExportData(
        tenant_id=1,
        workspace_name="Delta",
        region_id=11,
        plant_id=21,
        plant_name="Roof Array",
        latitude=40.0,
        longitude=29.0,
        timezone="Europe/Istanbul",
        measurement_basis="ac_generation",
        production_start=date(2025, 1, 1),
        forecast_interval_minutes=15,
        market_code=None,
        display_units=units,
        evaluated_at=NOW,
        start_date=start,
        end_date=start + timedelta(days=364),
        is_all_data=False,
        has_plan=False,
        has_quarter_intervals=True,
        quarter_hours_omitted=False,
        days=tuple(days),
        outages=(),
        capacity_steps=(),
        regime_steps=(),
    )
    buf = BytesIO()
    write_plant_export_workbook(data, buf)
    assert len(buf.getvalue()) < 1_500_000


def test_tracker_labels_in_the_plant_sheet() -> None:
    from django.utils.translation import override

    step = ExportCapacityStep(date(2025, 1, 1), 20.0, 18.0, 16.0, None, "tracking")
    steps = (step, replace(step, first_day=date(2026, 1, 1), mounting="dual_axis"))
    data = replace(build_plant_export_empty(), capacity_steps=steps)
    for language, labels in (
        ("en", ("Single-axis tracking", "Dual-axis tracking")),
        ("tr", ("Tek eksenli takip", "Çift eksenli takip")),
    ):
        with override(language):
            sheets = _load(plant_export_workbook(data))
        cells = [cell for rows in sheets.values() for row in rows for cell in row]
        assert all(label in cells for label in labels)


def test_excel_helpers_handle_nonfinite_and_pre_1900_dates() -> None:
    assert number(None).__class__.__name__ == "EmptyCell"
    assert number(Decimal("NaN")).__class__.__name__ == "EmptyCell"
    assert number(float("inf")).__class__.__name__ == "EmptyCell"
    raw = render(
        Workbook(
            sheets=(
                TableSheet(
                    name="Test",
                    columns=(Column("Date", ColumnKind.DAY),),
                    rows=((day(date(1890, 1, 1)),),),
                ),
            )
        )
    )
    loaded = load_workbook(BytesIO(raw))
    assert loaded["Test"]["A2"].value == "1890-01-01"
    assert isinstance(plant_export_workbook(build_plant_export_empty()), bytes)


def test_plant_export_everything_bounds_and_workbook_variants(series_reads: SeriesReads) -> None:
    cfg = series_reads.plant.current_configuration
    assert cfg is not None

    # Settlement meter snapshot + company plan + official KGUP + delivery cutoff on "Everything".
    conn = meter_source(series_reads.plant, series_reads.system.member)
    settlement(conn, cfg, local_day(-4))
    series_reads.issue(-3, power_mw=40.0)
    series_reads.issue(1, power_mw=42.0)
    company_plan(series_reads, -2, {10: 5})
    mapping = official_mapping(series_reads, MeasurementBasis.NET_EXPORT)
    official_day(series_reads, mapping, -1, energy={10: 6})
    mapping.ends_before = local_day(0)
    mapping.save(update_fields=["ends_before"])
    official_mapping(series_reads, MeasurementBasis.NET_EXPORT, first_offset=3)
    Region.objects.filter(pk=series_reads.system.region.pk).update(
        delivery_ends_at=local_day_bounds(local_day(-1), cfg.timezone)[0]
    )
    # Cancelled and planned outages exercise all outage statuses on Outages sheet.
    cancelled_inc = save_incident(
        Member(series_reads.system.member),
        series_reads.system.tenant.pk,
        series_reads.system.region.pk,
        series_reads.plant.pk,
        kind=IncidentKind.INVERTER,
        title="Cancelled test",
        notes="",
        starts_at=plan_day_start(series_reads, -2) + 9 * HOUR,
        ends_at=plan_day_start(series_reads, -2) + 10 * HOUR,
        effect=OutageEffect.PLANT_STOPPED,
        stations_out=[],
        available_dc_mw=None,
    )
    finish_incident(
        Member(series_reads.system.member),
        series_reads.system.tenant.pk,
        series_reads.system.region.pk,
        series_reads.plant.pk,
        incident_id=cancelled_inc.pk,
        expected_revision=cancelled_inc.revision,
        cancel=True,
    )
    save_incident(
        Member(series_reads.system.member),
        series_reads.system.tenant.pk,
        series_reads.system.region.pk,
        series_reads.plant.pk,
        kind=IncidentKind.INVERTER,
        title="Active trip",
        notes="",
        starts_at=NOW - 2 * HOUR,
        ends_at=None,
        effect=OutageEffect.PLANT_STOPPED,
        stations_out=[],
        available_dc_mw=None,
    )
    save_incident(
        Member(series_reads.system.member),
        series_reads.system.tenant.pk,
        series_reads.system.region.pk,
        series_reads.plant.pk,
        kind=IncidentKind.MAINTENANCE,
        title="Planned wash",
        notes="",
        starts_at=plan_day_start(series_reads, 1) + 9 * HOUR,
        ends_at=plan_day_start(series_reads, 1) + 11 * HOUR,
        effect=OutageEffect.PLANT_STOPPED,
        stations_out=[],
        available_dc_mw=None,
    )
    assert PlantIncident.objects.filter(plant=series_reads.plant).count() == 3

    response = series_reads.client.get(
        series_reads.path("export"),
        headers={"Accept-Language": "en"},
    )
    assert response.status_code == 200
    sheets = _load(response.getvalue())
    assert len(sheets["Daily"]) >= 5
    outage_statuses = {row[2] for row in sheets["Outages"][1:]}
    assert {"Active", "Cancelled", "Planned"} <= outage_statuses

    # Delivery cutoff before first issue drops future/hidden issues from "Everything" bounds.
    Region.objects.filter(pk=series_reads.system.region.pk).update(
        delivery_ends_at=local_day_bounds(local_day(-10), cfg.timezone)[0]
    )
    cutoff_resp = series_reads.client.get(series_reads.path("export"))
    assert cutoff_resp.status_code == 200

    # AC-generation plant bounds and unconfigured plant export.
    replace_rows(
        PlantConfiguration.objects.filter(pk=cfg.pk),
        measurement_basis=MeasurementBasis.AC_GENERATION,
    )
    cfg.refresh_from_db()
    assert production_date_bounds(series_reads.plant, cfg, NOW) is None

    draft_region = Region.objects.create(
        tenant=series_reads.system.tenant,
        name="Draft Site",
        latitude=38.0,
        longitude=32.5,
        timezone="Europe/Istanbul",
    )
    unconfigured = Plant.objects.create(region=draft_region, name="Draft Plant")
    unconfigured_resp = series_reads.client.get(
        f"/api/tenants/{series_reads.system.tenant.pk}/regions/"
        f"{draft_region.pk}/plants/{unconfigured.pk}/export/",
        {
            "start_date": local_day(-1).isoformat(),
            "end_date": local_day(-1).isoformat(),
        },
    )
    assert unconfigured_resp.status_code == 200
    assert (
        series_reads.client.get(
            f"/api/tenants/{series_reads.system.tenant.pk}/regions/"
            f"{draft_region.pk}/plants/{unconfigured.pk}/export/"
        ).status_code
        == 200
    )

    # Mounting helper edge cases (empty arrays, multi-array).
    empty_row = Row(
        entry=1,
        first_day=date(2025, 1, 1),
        export_limit_mw=8.0,
        dc_capacity_mw=10.0,
        inverter_capacity_mw=9.0,
        arrays=(),
    )
    assert _mounting_of(empty_row) is None
    two_arrays = Row(
        entry=2,
        first_day=date(2025, 1, 1),
        export_limit_mw=8.0,
        dc_capacity_mw=10.0,
        inverter_capacity_mw=9.0,
        arrays=(
            CapacityArray(dc_share=Decimal("0.5"), placement="ground", mount=MountKind.FIXED),
            CapacityArray(dc_share=Decimal("0.5"), placement="ground", mount=MountKind.SINGLE_AXIS),
        ),
    )
    assert _mounting_of(two_arrays) == "multiple_arrays"

    # Workbook variants: curtailed + provisional, DST fold, ongoing outage, custom seller + YEKDEM.
    berlin = ZoneInfo("Europe/Berlin")
    fold0 = datetime(2026, 10, 25, 2, 0, tzinfo=berlin, fold=0).astimezone(UTC)
    fold1 = datetime(2026, 10, 25, 2, 0, tzinfo=berlin, fold=1).astimezone(UTC)
    variant = PlantExportData(
        tenant_id=1,
        workspace_name="Delta",
        region_id=11,
        plant_id=21,
        plant_name="Berlin Variant",
        latitude=52.5,
        longitude=13.4,
        timezone="Europe/Berlin",
        measurement_basis="net_export",
        production_start=date(2025, 1, 1),
        forecast_interval_minutes=60,
        market_code=None,
        display_units=display_units_for(20.0, "licensed"),
        evaluated_at=NOW,
        start_date=date(2026, 10, 25),
        end_date=date(2026, 10, 25),
        is_all_data=False,
        has_plan=False,
        has_quarter_intervals=False,
        quarter_hours_omitted=False,
        days=(
            ExportDay(
                date=date(2026, 10, 25),
                production_mwh=Decimal("1.500"),
                forecast_mwh=Decimal("1.600"),
                plan_mwh=None,
                has_production=True,
                has_forecast=True,
                has_outage=False,
                has_unknown_outage=False,
                provisional=True,
                calculated_afterwards=False,
                is_past=True,
                is_today=False,
                intervals=(
                    ExportInterval(
                        day=date(2026, 10, 25),
                        start=fold0,
                        end=fold1,
                        actual_mwh=Decimal("1.500"),
                        forecast_mwh=Decimal("1.600"),
                        plan_mwh=None,
                        outage=False,
                        curtailed=True,
                        provisional=True,
                        calculated_afterwards=False,
                    ),
                ),
            ),
            ExportDay(
                date=date(2026, 10, 26),
                production_mwh=None,
                forecast_mwh=Decimal("1.600"),
                plan_mwh=None,
                has_production=False,
                has_forecast=True,
                has_outage=False,
                has_unknown_outage=False,
                provisional=False,
                calculated_afterwards=False,
                is_past=False,
                is_today=True,
                intervals=(
                    ExportInterval(
                        day=date(2026, 10, 26),
                        start=fold1 + timedelta(days=1),
                        end=fold1 + timedelta(days=1, hours=1),
                        actual_mwh=None,
                        forecast_mwh=Decimal("1.600"),
                        plan_mwh=None,
                        outage=False,
                        curtailed=False,
                        provisional=False,
                        calculated_afterwards=False,
                    ),
                ),
            ),
        ),
        outages=(
            ExportOutage(
                title="Ongoing fault",
                kind="unplanned",
                status="open",
                starts_at=fold0,
                ends_at=None,
                effect="station_outage",
                stations_out=(1,),
                available_dc_mw=None,
                notes="",
            ),
        ),
        capacity_steps=(
            ExportCapacityStep(
                first_day=date(2025, 1, 1),
                dc_capacity_mw=20.0,
                inverter_capacity_mw=18.0,
                export_limit_mw=16.0,
                inverter_station_count=None,
                mounting=None,
            ),
        ),
        regime_steps=(
            ExportRegimeStep(
                first_day=date(2025, 1, 1),
                licence_kind="licensed",
                seller="other",
                seller_other="Private trader",
                scheme="yekdem",
                scheme_ends_on=date(2030, 12, 31),
            ),
        ),
    )
    variant_sheets = _load(plant_export_workbook(variant))
    assert "Curtailed" in str(variant_sheets["Hours"][1][5])
    assert "Provisional" in str(variant_sheets["Hours"][1][5])
    assert "Provisional" in str(variant_sheets["Daily"][1][3])
    assert variant_sheets["Outages"][1][4] is None
    assert any("Private trader" in str(r) for r in variant_sheets["Plant"])
    assert any("YEKDEM" in str(r) for r in variant_sheets["Plant"])

    # parse_figure_intervals null energy & resolution mismatch branches.
    null_fig = Figure(
        energy_mwh=None,
        resolution_minutes=60,
        intervals=({"start": fold0.isoformat(), "end": fold1.isoformat(), "energy_mwh": None},),
    )
    assert parse_figure_intervals(1, date(2026, 10, 25), null_fig, target_minutes=60) == {
        (fold0, fold1): None
    }
    assert parse_figure_intervals(1, date(2026, 10, 25), null_fig, target_minutes=15) == {}


@pytest.mark.parametrize(
    "case",
    [
        "hourly_prod_quarter_fc",
        "quarter_prod_hourly_fc",
        "missing_hour",
        "night_hours",
        "unknown_outage",
        "false_zero",
        "today_partial",
        "today_planned_stop",
        "no_forecast_outage",
    ],
)
def test_plant_export_matches_page_answers_across_day_types(
    series_reads: SeriesReads, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    cfg = series_reads.plant.current_configuration
    assert cfg is not None
    zone = cfg.timezone

    def add_quarter_meter(offset: int, quarter_mwh: Decimal = Decimal("5.000")) -> None:
        start, _ = local_day_bounds(local_day(offset), zone)
        ProductionObservation.objects.bulk_create(
            ProductionObservation(
                plant=series_reads.plant,
                configuration=cfg,
                measurement_basis=cfg.measurement_basis,
                code_run=cfg.code_run,
                starts_at=start + timedelta(minutes=15 * i),
                ends_at=start + timedelta(minutes=15 * (i + 1)),
                energy_mwh=quarter_mwh,
                recorded_by=series_reads.system.member,
                source="meter",
            )
            for i in range(96)
        )

    def add_hourly_meter(offset: int, hours: Mapping[int, float]) -> None:
        start, _ = local_day_bounds(local_day(offset), zone)
        ProductionObservation.objects.bulk_create(
            ProductionObservation(
                plant=series_reads.plant,
                configuration=cfg,
                measurement_basis=cfg.measurement_basis,
                code_run=cfg.code_run,
                starts_at=start + h * HOUR,
                ends_at=start + (h + 1) * HOUR,
                energy_mwh=Decimal(str(val)),
                recorded_by=series_reads.system.member,
                source="meter",
            )
            for h, val in hours.items()
        )

    if case == "hourly_prod_quarter_fc":
        series_reads.plant.forecast_interval_minutes = 15
        series_reads.plant.save(update_fields=["forecast_interval_minutes"])
        offset = -5
        series_reads.meter(offset, 20.0)
        issue = series_reads.issue(offset, power_mw=25.0)
        assert issue.payloads is not None
        hourly = deepcopy(issue.payloads["60"])
        day_start, day_end = local_day_bounds(local_day(offset), zone)
        step = timedelta(minutes=15)
        quarter_payload = deepcopy(hourly)
        quarter_payload["resolution_minutes"] = 15
        quarter_payload["intervals"] = [
            {
                "start": (day_start + idx * step).isoformat(),
                "end": (day_start + (idx + 1) * step).isoformat(),
                "mean_power_mw": 25.0,
                "energy_mwh": 6.25,
                "partial_energy_mwh": 6.25,
                "coverage_fraction": 1.0,
                "complete": True,
                "quality_flags": [],
            }
            for idx in range(int((day_end - day_start) // step))
        ]
        stored_again(
            issue,
            payloads={"15": quarter_payload, "60": hourly},
            outage_scenarios={"15": None, "60": None},
        )
    elif case == "quarter_prod_hourly_fc":
        series_reads.plant.forecast_interval_minutes = 15
        series_reads.plant.save(update_fields=["forecast_interval_minutes"])
        offset = -5
        add_quarter_meter(offset, Decimal("5.000"))
        series_reads.issue(offset, power_mw=25.0)
    elif case == "missing_hour":
        offset = -5
        add_hourly_meter(offset, {h: 20.0 for h in range(24) if h != 11})
        series_reads.issue(offset, power_mw=25.0)
    elif case == "night_hours":
        offset = -5
        add_hourly_meter(offset, {**{h: 10.0 for h in range(7, 18)}, 22: 9.0})
        series_reads.issue(offset, power_mw=15.0)
    elif case == "unknown_outage":
        offset = -5
        series_reads.meter(offset, 15.0)
        series_reads.issue(offset, power_mw=40.0)
        day_start = plan_day_start(series_reads, offset)
        save_incident(
            Member(series_reads.system.member),
            series_reads.system.tenant.pk,
            series_reads.system.region.pk,
            series_reads.plant.pk,
            title="Unknown dip",
            kind=IncidentKind.INVERTER,
            starts_at=day_start + 10 * HOUR,
            ends_at=day_start + 12 * HOUR,
            effect=OutageEffect.UNKNOWN,
            stations_out=[],
            available_dc_mw=None,
            notes="",
        )
    elif case == "false_zero":
        offset = -5
        series_reads.meter(offset, by_hour={**{h: 20.0 for h in range(24)}, 10: 0.0})
        series_reads.issue(offset, power_mw=25.0)
        day_start = plan_day_start(series_reads, offset)
        card = OutageCandidate.objects.create(
            plant=series_reads.plant,
            kind=OutageCandidateKind.FULL_STOP,
            status="recovered",
            priority="red",
            starts_at=day_start + 10 * HOUR,
            ends_at=day_start + 11 * HOUR,
            observed_through=day_start + 11 * HOUR,
            actual_mwh=0,
            expected_mwh=25,
            severity=1,
            evidence={},
            evidence_start=day_start + 10 * HOUR,
            evidence_end=day_start + 11 * HOUR,
            evaluated_at=NOW - 2 * HOUR,
            algorithm_version="stops-1",
            tracked_from=day_start + 10 * HOUR,
            tracked_through=day_start + 11 * HOUR,
            review_status=OutageReviewStatus.REJECTED,
            reviewed_at=NOW - HOUR,
            reviewed_by=series_reads.system.member,
        )
        StopDecision.objects.create(
            plant=series_reads.plant,
            starts_at=day_start + 10 * HOUR,
            ends_at=day_start + 11 * HOUR,
            still_standing=False,
            verdict="asked",
            evidence={"proven": [(day_start + 10 * HOUR).isoformat()]},
            engine_version="stops-1",
            candidate=card,
            decided_at=NOW - 2 * HOUR,
        )
    elif case == "today_partial":
        offset = 0
        add_hourly_meter(offset, {8: 15.0, 9: 22.0, 10: 30.0})
        series_reads.issue(offset, power_mw=40.0)
    elif case == "today_planned_stop":
        offset = 0
        add_hourly_meter(offset, {10: 20.0})
        series_reads.issue(offset, power_mw=50.0)
        day_start = plan_day_start(series_reads, offset)
        with monkeypatch.context() as prior:
            prior.setattr(django_timezone, "now", lambda: day_start - 2 * HOUR)
            save_incident(
                Member(series_reads.system.member),
                series_reads.system.tenant.pk,
                series_reads.system.region.pk,
                series_reads.plant.pk,
                title="Planned maintenance",
                kind=IncidentKind.MAINTENANCE,
                starts_at=day_start + 10 * HOUR,
                ends_at=day_start + 12 * HOUR,
                effect=OutageEffect.PLANT_STOPPED,
                stations_out=[],
                available_dc_mw=None,
                notes="",
            )
    else:
        assert case == "no_forecast_outage"
        offset = -5
        series_reads.meter(offset, 15.0)
        day_start = plan_day_start(series_reads, offset)
        save_incident(
            Member(series_reads.system.member),
            series_reads.system.tenant.pk,
            series_reads.system.region.pk,
            series_reads.plant.pk,
            title="Inverter stop",
            kind=IncidentKind.INVERTER,
            starts_at=day_start + 10 * HOUR,
            ends_at=day_start + 12 * HOUR,
            effect=OutageEffect.PLANT_STOPPED,
            stations_out=[],
            available_dc_mw=None,
            notes="",
        )

    day = local_day(offset)
    day_iso = day.isoformat()

    # Fetch page answers + export workbook for the exact same day.
    prod_resp = series_reads.client.get(
        series_reads.path("production"),
        {"start_date": day_iso, "end_date": day_iso, "native_intervals": "true"},
    )
    assert prod_resp.status_code == 200
    prod_page = prod_resp.json()

    fc_resp = series_reads.client.get(series_reads.path("forecast"), {"date": day_iso})
    assert fc_resp.status_code == 200
    fc_page = fc_resp.json()

    perf_page = None
    if offset < 0:
        perf_resp = series_reads.client.get(
            series_reads.path("performance"),
            {"start_date": day_iso, "end_date": day_iso},
        )
        assert perf_resp.status_code == 200
        perf_page = perf_resp.json()

    export_resp = series_reads.client.get(
        series_reads.path("export"),
        {"start_date": day_iso, "end_date": day_iso},
        headers={"Accept-Language": "en"},
    )
    assert export_resp.status_code == 200
    wb = load_workbook(BytesIO(export_resp.getvalue()))

    # Sheet "Hours" always exists and carries the neutral "Forecast (MWh)" heading.
    assert "Hours" in wb.sheetnames
    hours_rows: list[list[Any]] = [list(r) for r in wb["Hours"].iter_rows(values_only=True)]
    hdr_idx = next(i for i, r in enumerate(hours_rows) if r and r[0] == "Date")
    headers = hours_rows[hdr_idx]
    assert "Forecast (MWh)" in headers
    data_rows = hours_rows[hdr_idx + 1 :]
    daily_rows = [list(r) for r in wb["Daily"].iter_rows(min_row=2, values_only=True)]
    assert len(daily_rows) == 1
    daily_prod = daily_rows[0][1]
    daily_fc = daily_rows[0][2]
    daily_note = str(daily_rows[0][3] or "") if len(daily_rows[0]) > 3 else ""

    if case == "hourly_prod_quarter_fc":
        assert "15 minutes" in wb.sheetnames
        assert daily_prod == pytest.approx(prod_page["days"][0]["total_mwh"])
        assert daily_fc == pytest.approx(fc_page["result"]["daylight"]["energy_mwh"])
        q_rows = [list(r) for r in wb["15 minutes"].iter_rows(min_row=2, values_only=True)]
        assert len(q_rows) > len(data_rows)
        assert all(r[3] is None for r in q_rows)
        assert any(r[4] is not None for r in q_rows)
    elif case == "quarter_prod_hourly_fc":
        assert "15 minutes" in wb.sheetnames
        assert daily_prod == pytest.approx(prod_page["days"][0]["total_mwh"])
        assert daily_fc == pytest.approx(fc_page["result"]["daylight"]["energy_mwh"])
        q_rows = [list(r) for r in wb["15 minutes"].iter_rows(min_row=2, values_only=True)]
        assert any(r[3] is not None for r in q_rows)
        assert all(r[4] is None for r in q_rows)
    elif case == "missing_hour":
        assert prod_page["days"][0]["total_mwh"] is None
        assert daily_prod is None
        assert "Incomplete production" in daily_note
    elif case == "night_hours":
        prod_total = prod_page["days"][0]["total_mwh"]
        assert prod_total is not None
        assert daily_prod == pytest.approx(prod_total)
        hour_prod_sum = sum(float(r[3]) for r in data_rows if r[3] is not None)
        assert hour_prod_sum == pytest.approx(prod_total)
        assert any(isinstance(r[1], datetime) and r[1].hour == 22 for r in data_rows)
    elif case == "unknown_outage":
        assert fc_page["outage_scenario"]["status"] == "unknown_impact"
        assert daily_fc == pytest.approx(fc_page["result"]["daylight"]["energy_mwh"])
        assert "Outage" in daily_note
    elif case == "false_zero":
        assert perf_page is not None
        perf_h10 = next(
            h
            for h in perf_page["days"][0]["hours"]
            if datetime.fromisoformat(h["start"]).astimezone(ZoneInfo(zone)).hour == 10
        )
        assert perf_h10["actual_energy_mwh"] is None
        exp_h10 = next(r for r in data_rows if isinstance(r[1], datetime) and r[1].hour == 10)
        assert exp_h10[3] is None
        assert daily_prod is None
    elif case == "today_partial":
        assert prod_page["days"][0]["total_mwh"] is None
        assert daily_prod is None
        assert "So far" in daily_note
        assert daily_fc == pytest.approx(fc_page["result"]["daylight"]["energy_mwh"])
    elif case == "today_planned_stop":
        fc_intervals = (fc_page["outage_scenario"] or {})["result"]["intervals"]
        fc_h10 = next(
            i
            for i in fc_intervals
            if datetime.fromisoformat(i["start"]).astimezone(ZoneInfo(zone)).hour == 10
        )
        exp_h10 = next(r for r in data_rows if isinstance(r[1], datetime) and r[1].hour == 10)
        assert fc_h10["energy_mwh"] == 50
        assert exp_h10[4] == pytest.approx(fc_h10["energy_mwh"])
        exp_h11 = next(r for r in data_rows if isinstance(r[1], datetime) and r[1].hour == 11)
        assert exp_h11[4] == 0
    else:
        assert case == "no_forecast_outage"
        assert "Outage" in daily_note
        exp_h10 = next(r for r in data_rows if isinstance(r[1], datetime) and r[1].hour == 10)
        assert "Outage" in str(exp_h10[5] or "")


def build_plant_export_empty() -> PlantExportData:
    return PlantExportData(
        tenant_id=1,
        workspace_name="Delta",
        region_id=11,
        plant_id=21,
        plant_name="Empty",
        latitude=40.0,
        longitude=29.0,
        timezone="Europe/Istanbul",
        measurement_basis=None,
        production_start=None,
        forecast_interval_minutes=60,
        market_code=None,
        display_units=display_units_for(20.0, "licensed"),
        evaluated_at=NOW,
        start_date=None,
        end_date=None,
        is_all_data=True,
        has_plan=False,
        has_quarter_intervals=False,
        quarter_hours_omitted=False,
        days=(),
        outages=(),
        capacity_steps=(),
        regime_steps=(),
    )
