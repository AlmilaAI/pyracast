from __future__ import annotations

import json
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from io import BytesIO
from math import fsum
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from zoneinfo import ZoneInfo

import pytest
from django.utils import translation
from openpyxl import load_workbook
from openpyxl.worksheet.worksheet import Worksheet

from pyracast.notifications.forecast_export import forecast_workbook
from pyracast.plants.display_units import display_units_for, round_energy_decimal
from pyracast.plants.models import LicenceKind

REPO_ROOT = Path(__file__).resolve().parents[1]
SAMPLE_JSON_PATH = (
    REPO_ROOT
    / "web"
    / "src"
    / "features"
    / "public-site"
    / "instruments"
    / "forecast-file"
    / "sample-data.json"
)
SAMPLE_XLSX_PATH = REPO_ROOT / "web" / "public" / "samples" / "pyracast-ornek-tahmin.xlsx"


def _load_sample_fixture() -> dict[str, Any]:
    return cast(dict[str, Any], json.loads(SAMPLE_JSON_PATH.read_text(encoding="utf-8")))


def _build_sample_outlook(fixture: dict[str, Any]) -> dict[str, Any]:
    target_date = date.fromisoformat(str(fixture["date"]))
    zone = ZoneInfo(str(fixture["timezone"]))
    prepared_at = datetime.fromisoformat(str(fixture["preparedAt"])).astimezone(UTC)
    hourly_mwh = [float(value) for value in fixture["hourlyMwh"]]
    daylight_start_hour = int(fixture["daylightStartHour"])
    daylight_end_hour = int(fixture["daylightEndHour"])

    day_start = datetime.combine(target_date, time(0, 0), tzinfo=zone)
    day_end = day_start + timedelta(hours=24)
    daylight_start = datetime.combine(target_date, time(daylight_start_hour, 0), tzinfo=zone)
    daylight_end = datetime.combine(target_date, time(daylight_end_hour, 0), tzinfo=zone)

    intervals = []
    for hour, energy_mwh in enumerate(hourly_mwh):
        start = (day_start + timedelta(hours=hour)).astimezone(UTC)
        end = (day_start + timedelta(hours=hour + 1)).astimezone(UTC)
        intervals.append(
            {
                "start": start.isoformat(),
                "end": end.isoformat(),
                "energy_mwh": energy_mwh,
                "mean_power_mw": energy_mwh,
                "complete": True,
            }
        )

    day_total = fsum(hourly_mwh)
    units = display_units_for(float(fixture["capacityDcMw"]), LicenceKind.LICENSED)
    normal: dict[str, object] = {
        "start": day_start.astimezone(UTC).isoformat(),
        "end": day_end.astimezone(UTC).isoformat(),
        "complete": True,
        "energy_mwh": day_total,
        "partial_energy_mwh": day_total,
        "coverage_fraction": 1.0,
        "resolution_minutes": 60,
        "limit_mw": float(fixture["capacityAcMw"]),
        "daylight": {
            "complete": True,
            "energy_mwh": day_total,
            "partial_energy_mwh": day_total,
            "coverage_fraction": 1.0,
            "windows": [
                {
                    "start": daylight_start.astimezone(UTC).isoformat(),
                    "end": daylight_end.astimezone(UTC).isoformat(),
                }
            ],
        },
        "intervals": intervals,
    }
    return {
        "tenant_id": 1,
        "workspace_name": str(fixture["workspaceName"]),
        "region_id": 1,
        "plant_id": 1,
        "plant_name": str(fixture["plantName"]),
        "date": target_date.isoformat(),
        "timezone": str(fixture["timezone"]),
        "freshness": "fresh",
        "result": normal,
        "issue": SimpleNamespace(slot_at=prepared_at, issued_at=prepared_at),
        "export_meta": {
            "now": prepared_at,
            "today": prepared_at.astimezone(zone).date(),
            "display_units": units.as_dict(),
            "known_stops": (),
        },
    }


def _sheet_snapshot(raw_xlsx: bytes) -> tuple[list[str], list[list[tuple[object, str]]]]:
    book = load_workbook(BytesIO(raw_xlsx))
    sheet = cast(Worksheet, book.active)
    rows: list[list[tuple[object, str]]] = [
        [(cell.value, cell.number_format) for cell in row]
        for row in sheet.iter_rows(min_row=1, max_row=sheet.max_row, max_col=sheet.max_column)
    ]
    return list(book.sheetnames), rows


def test_static_sample_workbook_matches_forecast_workbook_and_24h_copy_fixture(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fixture = _load_sample_fixture()
    hourly_mwh = [float(value) for value in fixture["hourlyMwh"]]
    assert len(hourly_mwh) == 24
    assert all(value >= 0.0 for value in hourly_mwh)

    daylight_start = int(fixture["daylightStartHour"])
    daylight_end = int(fixture["daylightEndHour"])
    for hour, value in enumerate(hourly_mwh):
        if daylight_start <= hour < daylight_end:
            assert value > 0.0, f"daylight hour {hour:02d}:00 must be positive"
        else:
            assert value == 0.0, f"night hour {hour:02d}:00 must be 0.000"

    # Includes non-trivial 3-decimal MWh values that expose decimal/thousands corruption.
    assert hourly_mwh[7] == 1.234
    assert hourly_mwh[10] == 5.729

    outlook = _build_sample_outlook(fixture)
    monkeypatch.setattr(
        "pyracast.notifications.forecast_export._needs_plant_id",
        lambda _tenant_id, _region_id, _plant_name: False,
    )
    with translation.override("tr"):
        generated_bytes, filename = forecast_workbook(outlook)

    assert filename.endswith(".xlsx")
    assert SAMPLE_XLSX_PATH.is_file(), "Static sample workbook is missing"
    static_bytes = SAMPLE_XLSX_PATH.read_bytes()

    generated_names, generated_rows = _sheet_snapshot(generated_bytes)
    static_names, static_rows = _sheet_snapshot(static_bytes)
    assert static_names == ["Tahmin"]
    assert generated_names == [*static_names, "Bilgi"]
    assert static_rows == generated_rows

    book = load_workbook(BytesIO(static_bytes))
    sheet = cast(Worksheet, book["Tahmin"])
    assert sheet["A1"].value == "Örnek santral · Pyracast"
    assert sheet["A2"].value == "Üretim tahmini"
    assert sheet["A3"].value == "Türkiye saatiyle"

    expected_total = float(round_energy_decimal(fsum(hourly_mwh), scale=1, decimals=2))
    assert sheet["C7"].value == expected_total
    assert sheet["C7"].number_format == "#,##0.00"

    # Verify every hourly row in the workbook matches the 24-hour copy fixture.
    workbook_by_hour: dict[int, float] = {}
    for row_idx in range(13, sheet.max_row + 1):
        start_cell = sheet.cell(row_idx, 1).value
        value_cell = sheet.cell(row_idx, 3).value
        if isinstance(start_cell, datetime) and isinstance(value_cell, (int, float)):
            workbook_by_hour[start_cell.hour] = float(value_cell)
            assert sheet.cell(row_idx, 3).number_format == "#,##0.000"

    assert sorted(workbook_by_hour) == list(range(daylight_start, daylight_end))
    for hour, expected_mwh in enumerate(hourly_mwh):
        expected_rounded = float(round_energy_decimal(expected_mwh, scale=1, decimals=3))
        if hour in workbook_by_hour:
            assert workbook_by_hour[hour] == expected_rounded
        else:
            assert Decimal(str(expected_mwh)) == Decimal("0")

    from zipfile import ZipFile

    from pyracast.brand import mark_png

    with ZipFile(BytesIO(static_bytes)) as zf:
        assert zf.read("xl/media/image1.png") == mark_png()
        assert "adec:decorative" in zf.read("xl/drawings/drawing1.xml").decode()


def test_download_keeps_notice_until_the_last_interval_has_aged_one_hour(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    outlook = _build_sample_outlook(_load_sample_fixture())
    monkeypatch.setattr(
        "pyracast.notifications.forecast_export._needs_plant_id",
        lambda _tenant_id, _region_id, _plant_name: False,
    )
    end = datetime.fromisoformat(outlook["result"]["end"])
    for minutes in (59, 60):
        now = end + timedelta(minutes=minutes)
        outlook["export_meta"].update(
            now=now, today=now.astimezone(ZoneInfo(outlook["timezone"])).date()
        )
        content, _ = forecast_workbook(outlook)
        info = load_workbook(BytesIO(content)).worksheets[-1]
        labels = [label for label, _ in info.values]
        assert "ECMWF" in labels
        assert ("Google §4(b)" in labels) == (minutes < 60)
