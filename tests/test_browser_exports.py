import json
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from openpyxl import load_workbook

from pyracast.plants.capacity import Row

# The browser writer names no default style; Excel and the upload fall back to their own.
pytestmark = pytest.mark.filterwarnings("ignore:Workbook contains no default style")

SAMPLES = Path(__file__).parent / "fixtures" / "browser_exports"
DAYS: dict[str, dict[str, Any]] = json.loads((SAMPLES / "production.json").read_text())


def _sheet(name: str) -> Any:
    return load_workbook(SAMPLES / f"{name}.xlsx").worksheets[0]


@pytest.mark.parametrize("language", ["en", "tr"])
@pytest.mark.parametrize("name", list(DAYS))
def test_the_upload_reads_our_production_download_without_a_change(
    name: str, language: str
) -> None:
    from pyracast.plants.production_import_analysis import analyse_file
    from pyracast.plants.production_import_reader import read_file

    day = DAYS[name]
    step = timedelta(minutes=day["minutes"])
    first = datetime.fromisoformat(day["first"])
    result = analyse_file(
        read_file((SAMPLES / f"production-{name}-{language}.xlsx").read_bytes(), "xlsx"),
        {},
        zone=day["timezone"],
        latitude=40 if day["timezone"] == "Europe/Istanbul" else 52.5,
        longitude=29 if day["timezone"] == "Europe/Istanbul" else 13.4,
        basis="net_export",
        capacities=(Row(1, date(2025, 1, 1), 14, 16),),
        cutoff=datetime(2026, 11, 9, tzinfo=UTC),
    )
    assert result.refused == []
    assert result.review["questions"] == []
    assert result.review["file_unit"] == day["unit"]
    assert [
        (row.starts_at, row.ends_at, float(row.energy_mwh), row.quality, row.source)
        for row in result.rows
    ] == [
        (
            first + index * step,
            first + (index + 1) * step,
            reading["energy_mwh"],
            reading["quality"],
            reading["source"],
        )
        for index, reading in enumerate(day["readings"])
        if reading is not None
    ]


@pytest.mark.parametrize(
    ("name", "number_format"),
    [("production-hourly-tr", "#,##0.000"), ("production-quarter-tr", "#,##0")],
)
def test_a_production_download_holds_dates_and_numbers_under_a_frozen_header(
    name: str, number_format: str
) -> None:
    sheet = _sheet(name)
    assert sheet.freeze_panes == "A2"
    start, _end, energy = sheet["A2"], sheet["B2"], sheet["C2"]
    assert start.is_date
    assert start.number_format == "yyyy-mm-dd hh:mm"
    assert energy.data_type == "n"
    assert energy.number_format == number_format
    assert sheet.column_dimensions["A"].width >= len("2026-05-01 07:00")


def test_a_repeated_hour_stays_a_date_and_names_its_offset() -> None:
    sheet = _sheet("production-clock-change-en")
    starts = [sheet.cell(row, 1) for row in range(2, sheet.max_row + 1)]
    assert len(starts) == 25
    assert all(cell.is_date for cell in starts)
    repeated = [cell for cell in starts if cell.value == datetime(2026, 10, 25, 2)]
    assert [cell.number_format for cell in repeated] == [
        'yyyy-mm-dd hh:mm" (UTC+02:00)"',
        'yyyy-mm-dd hh:mm" (UTC+01:00)"',
    ]
    assert sheet.column_dimensions["A"].width >= len("2026-10-25 02:00 (UTC+02:00)")


def test_typed_outage_text_is_never_a_formula_and_a_missing_value_is_an_empty_cell() -> None:
    sheet = _sheet("outages-tr")
    typed = [sheet.cell(row, 1) for row in range(2, 6)] + [sheet["I2"]]
    assert [cell.value for cell in typed] == [
        "=1+1",
        "+90 555",
        "-panel",
        "@SUM(A1)",
        '=HYPERLINK("x")\nline two',
    ]
    assert {cell.data_type for cell in typed} == {"s"}
    assert {cell.number_format for cell in typed} == {"@"}
    assert sheet["E2"].value is None
    forecast = _sheet("forecast-quarter-tr")
    assert (forecast["C2"].value, forecast["D2"].value) == (632.125, 2528.5)
    assert (forecast["C2"].number_format, forecast["D2"].number_format) == (
        "#,##0.000",
        "#,##0.00",
    )
    assert (forecast["C3"].value, forecast["D3"].value) == (None, None)
# Run once beside this change.
