from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from io import BytesIO
from typing import cast
from zoneinfo import ZoneInfo

import pytest
from django.utils import translation
from openpyxl import load_workbook
from openpyxl.cell.cell import Cell, MergedCell
from openpyxl.workbook.workbook import Workbook
from openpyxl.worksheet.worksheet import Worksheet

from pyracast.notifications.presentation import ForecastReport, ReportDay, ReportInterval
from pyracast.notifications.workbook import build_workbook
from pyracast.plants.display_units import display_units_for
from tests.support.forecast_report import (
    TODAY,
    TOMORROW,
    forecast_report,
    report_day,
    report_interval,
)

ZONE = ZoneInfo("Europe/Berlin")


DAY_THREE = date(2026, 10, 28)
INK, TINT, WHITE, NOTE, BODY = "09383A", "DDEBEA", "FFFFFF", "F1F5F9", "000000"


def _snapped(points: int) -> float:
    return round(points / 0.75) * 0.75


def _book(report: ForecastReport, language: str = "en") -> Workbook:
    with translation.override(language):
        return load_workbook(BytesIO(build_workbook(report)))


def _sheet(report: ForecastReport, language: str = "en") -> Worksheet:
    (sheet,) = _book(report, language).worksheets
    return cast(Worksheet, sheet)


def _texts(book: Workbook) -> str:
    return " ".join(str(cell.value) for sheet in book.worksheets for row in sheet for cell in row)


def _hours(*hours: int, outage: float | None = None) -> tuple[ReportInterval, ...]:
    return tuple(report_interval(hour, 1.0, outage) for hour in hours)


def _shown(sheet: Worksheet, row: int, column: int) -> Cell | MergedCell:
    for merged in sheet.merged_cells.ranges:
        if merged.min_row == row and merged.min_col <= column <= merged.max_col:
            return sheet.cell(row, merged.min_col)
    return sheet.cell(row, column)


def _fill(sheet: Worksheet, row: int) -> str:
    cells = [_shown(sheet, row, column) for column in range(1, sheet.max_column + 1)]
    (fill,) = {
        cell.fill.fgColor.rgb[-6:] if cell.fill.fill_type == "solid" else "" for cell in cells
    }
    assert fill
    return fill


def _bordered(sheet: Worksheet) -> list[str]:
    return [
        cell.coordinate
        for row in sheet.iter_rows()
        for cell in row
        if any(
            side is not None and side.style
            for side in (
                cell.border.left,
                cell.border.right,
                cell.border.top,
                cell.border.bottom,
                cell.border.diagonal,
            )
        )
    ]


def _merged(sheet: Worksheet) -> set[str]:
    return {str(merged) for merged in sheet.merged_cells.ranges}


def _widths(sheet: Worksheet) -> list[int]:
    expanded: dict[int, float] = {}
    for dim in sheet.column_dimensions.values():
        start = dim.min or 1
        end = dim.max or start
        for col in range(start, end + 1):
            expanded[col] = float(dim.width or 0)
    return [round(expanded[col] - 0.7109375) for col in sorted(expanded)]


@pytest.mark.parametrize(
    ("language", "name", "line", "label", "headings", "top", "columns"),
    [
        (
            "en",
            "Forecast",
            "Generation forecast",
            "Forecast (MWh)",
            ["Daily totals", "Hourly values"],
            ["Times in UTC+1", "Date"],
            ["From", "To"],
        ),
        (
            "tr",
            "Tahmin",
            "Üretim tahmini",
            "Tahmin (MWh)",
            ["Günlük toplamlar", "Saatlik değerler"],
            ["Saatler UTC+1", "Tarih"],
            ["Başlang\u0131ç", "Bitiş"],
        ),
    ],
)
def test_one_sheet_shows_the_daily_totals_and_under_them_a_block_per_day(
    language: str,
    name: str,
    line: str,
    label: str,
    headings: list[str],
    top: list[str],
    columns: list[str],
) -> None:
    book = _book(forecast_report(), language)
    sheet = cast(Worksheet, book.active)
    day_format = "dd mmm yyyy"
    assert book.sheetnames == [name]
    assert book.properties.creator == "Pyracast"
    assert book.properties.title.startswith("=unsafe ")
    assert sheet["A1"].value == "=unsafe · Delta"
    assert sheet["A1"].data_type == "s"
    assert sheet["A1"].font.b
    assert sheet["A1"].font.sz == 14
    assert sheet["A2"].value == line
    assert sheet["A3"].value == top[0]
    daily_heading = [sheet.cell(row, 1).value for row in (4, 5)]
    assert daily_heading == [None, headings[0]]
    assert sheet["A5"].font.b
    daily_columns = [sheet.cell(6, column).value for column in (1, 2, 3)]
    assert daily_columns == [top[1], None, label]
    dates = [sheet.cell(row, 1).value for row in (7, 8)]
    assert dates == [
        datetime(2026, 10, 27),
        datetime(2026, 10, 26),
    ]
    assert sheet["C7"].value == 12.5
    assert sheet["C7"].number_format == "#,##0.00"
    assert sheet["C7"].data_type == "n"
    assert sheet["A7"].number_format == day_format
    hourly_heading = [sheet.cell(row, 1).value for row in (9, 10, 11)]
    assert hourly_heading == [None, headings[1], None]
    assert sheet["A10"].font.b
    assert sheet["A12"].value == datetime(2026, 10, 27)
    assert sheet["A12"].number_format == day_format
    hourly_columns = [sheet.cell(13, column).value for column in (1, 2, 3)]
    assert hourly_columns == [*columns, label]
    next_heading = [sheet.cell(row, 1).value for row in (14, 15)]
    assert next_heading == [None, datetime(2026, 10, 26)]
    starts = [sheet.cell(row, 1).value for row in (17, 18)]
    assert starts == [
        datetime(2026, 10, 26, 11),
        datetime(2026, 10, 26, 12),
    ]
    assert sheet.max_row == 18
    assert _merged(sheet) == {
        "A1:C1",
        "A2:C2",
        "A3:C3",
        "A5:C5",
        "A6:B6",
        "A7:B7",
        "A8:B8",
        "A10:C10",
        "A12:C12",
        "A15:C15",
    }
    assert not any(
        isinstance(cell.value, str) and cell.value.startswith("=")
        for row in sheet
        for cell in row
        if cell.coordinate != "A1"
    )


def test_a_calculated_full_outage_adds_the_figure_without_it_and_says_so() -> None:
    affected = report_day(
        TOMORROW,
        outage_total=4.25,
        outage=True,
        status="estimated",
        intervals=(report_interval(10, 2.0, 1.0), report_interval(11, 3.0, None)),
    )
    sheet = _sheet(forecast_report(report_day(TODAY), affected))
    daily_columns = [sheet.cell(6, column).value for column in (1, 3, 4)]
    assert daily_columns == [
        "Date",
        "Forecast (MWh)",
        "Without an outage (MWh)",
    ]
    tomorrow_totals = [sheet.cell(7, column).value for column in (3, 4)]
    assert tomorrow_totals == [4.25, 12.5]
    today_totals = [sheet.cell(8, column).value for column in (3, 4)]
    assert today_totals == [12.5, None]
    assert sheet["A9"].value == "The Forecast column includes the recorded full outage."
    hourly_heading = [sheet.cell(row, 1).value for row in (10, 11)]
    assert hourly_heading == [None, "Hourly values"]
    assert sheet["A13"].value == datetime(2026, 10, 27)
    hourly_columns = [sheet.cell(14, column).value for column in range(1, 5)]
    assert hourly_columns == [
        "From",
        "To",
        "Forecast (MWh)",
        "Without an outage (MWh)",
    ]
    forecast = [sheet.cell(row, 3).value for row in (15, 16)]
    assert forecast == [1.0, None]
    without_outage = [sheet.cell(row, 4).value for row in (15, 16)]
    assert without_outage == [2.0, 3.0]
    assert sheet.auto_filter.ref is None
    assert _widths(sheet) == [11, 11, 10, 10]
    assert sheet.row_dimensions[14].height == _snapped(70)


@pytest.mark.parametrize("language", ["en", "tr"])
def test_each_day_without_a_total_or_with_an_excluded_outage_has_one_note(language: str) -> None:
    excluded = report_day(TODAY, outage=True, status="unknown_impact", outage_total=3.0)
    incomplete = report_day(TOMORROW, None, coverage=0.5)
    sheet = _sheet(forecast_report(excluded, incomplete, stale=True), language)
    notes = {
        "en": [
            "The forecast could not be updated. Last update: 26 Oct 2026, 14:02",
            "Tue 27 Oct 2026: data is missing for part of the day; no daily total.",
            "Mon 26 Oct 2026: an outage of unknown effect is not included.",
        ],
        "tr": [
            "Tahmin güncellenemedi. Son güncelleme: 26 Ekim 2026, 14:02",
            "27 Ekim 2026 Sal\u0131: günün bir bölümünde veri eksik; günlük toplam yok.",
            "26 Ekim 2026 Pazartesi: etkisi bilinmeyen kesinti dahil değildir.",
        ],
    }[language]
    note_rows = [sheet.cell(row, 1).value for row in (6, 10, 11, 12)]
    assert note_rows == [*notes, None]
    assert {"A6:C6", "A10:C10", "A11:C11"} <= _merged(sheet)
    note_fills = [_fill(sheet, row) for row in (6, 10, 11)]
    assert note_fills == [NOTE] * 3
    wrapped = all(sheet.cell(row, 1).alignment.wrap_text for row in (6, 10, 11))
    assert wrapped
    assert sheet["D7"].value is None
    assert sheet["C8"].value is None
    assert sheet["C9"].value == 12.5
    missing = report_day(TOMORROW, None, coverage=0.0)
    sheet = _sheet(forecast_report(report_day(TODAY), missing), language)
    assert sheet["A9"].value == (
        "Tue 27 Oct 2026: no forecast data."
        if language == "en"
        else "27 Ekim 2026 Sal\u0131: tahmin verisi yok."
    )
    assert sheet["A10"].value is None


def test_the_sheet_reads_at_a_glance_without_grid_filter_or_frozen_rows() -> None:
    partial = replace(report_interval(11, 0.75), complete=False)
    sheet = _sheet(
        forecast_report(
            report_day(TODAY, intervals=(report_interval(10, 0.5), partial)), report_day(TOMORROW)
        )
    )
    assert sheet.max_row == 18
    assert sheet.max_column == 3
    assert sheet.freeze_panes is None
    assert sheet.auto_filter.ref is None
    assert sheet.print_title_rows is None
    assert sheet.print_area == "'Forecast'!$A$1:$C$18"
    assert sheet.sheet_properties.pageSetUpPr is not None
    assert sheet.sheet_properties.pageSetUpPr.fitToPage is True
    assert sheet.page_setup.paperSize == 9
    assert sheet.page_setup.fitToWidth in (None, 1)
    assert sheet.page_setup.fitToHeight == 0
    assert sheet.sheet_view.showGridLines is False
    assert sheet.sheet_view.showRowColHeaders is False
    assert sheet.sheet_view.zoomScale in (None, 100)
    assert _widths(sheet) == [11, 11, 20]
    for header in (sheet["A6"], sheet["A12"], sheet["A13"]):
        assert header.font.b
        assert header.font.name == "Arial"
        assert header.font.color.rgb.endswith(WHITE)
        assert header.fill.fgColor.rgb.endswith(INK)
    fills = [_fill(sheet, row) for row in (5, 6, 8, 10, 12, 13)]
    assert fills == [
        WHITE,
        INK,
        TINT,
        WHITE,
        INK,
        INK,
    ]
    borders = _bordered(sheet)
    assert borders == []
    assert sheet["A17"].value == datetime(2026, 10, 26, 11)
    assert sheet["B17"].value == datetime(2026, 10, 26, 12)
    assert sheet["A17"].number_format == sheet["B17"].number_format == "hh:mm"
    assert sheet["C17"].value == 0.5
    assert sheet["C17"].data_type == "n"
    assert sheet["C17"].number_format == "#,##0.000"
    assert sheet["C17"].font.name == "Arial"
    assert sheet["C17"].font.sz == 12
    assert sheet["C17"].font.color.rgb.endswith(BODY)
    assert sheet["C18"].value is None
    for cell in (sheet["A3"], sheet["A7"], sheet["C7"], sheet["A17"], sheet["C17"]):
        assert cell.alignment.horizontal == "center"
        assert cell.alignment.wrap_text


def _clock_change_rows(day: date, first_hour: int) -> tuple[ReportInterval, ...]:
    start = datetime.combine(day, datetime.min.time(), UTC) + timedelta(hours=first_hour)
    return tuple(
        replace(
            report_interval(10, 1.0),
            start=start + timedelta(hours=hour),
            end=start + timedelta(hours=hour + 1),
        )
        for hour in range(2)
    )


def test_a_clock_change_day_shows_each_times_utc_offset_inside_the_time_cells() -> None:
    report = forecast_report(
        report_day(date(2026, 10, 25), intervals=_clock_change_rows(date(2026, 10, 25), 0)),
        report_day(TODAY, intervals=_hours(10)),
    )
    sheet = _sheet(report, "tr")
    # Tomorrow (TODAY, 26 Oct) comes first at row 14; 25 Oct (clock change) follows at rows 18-19.
    assert sheet["A14"].value == datetime(2026, 10, 26, 11)
    assert sheet["A14"].number_format == sheet["B14"].number_format == "hh:mm"
    assert sheet["A18"].value == sheet["A19"].value == datetime(2026, 10, 25, 2)
    formats = [sheet.cell(row, column).number_format for row in (18, 19) for column in (1, 2)]
    assert formats == [
        'hh:mm" (UTC+02:00)"',
        'hh:mm" (UTC+01:00)"',
        'hh:mm" (UTC+01:00)"',
        'hh:mm" (UTC+01:00)"',
    ]
    assert sheet.row_dimensions[18].height == _snapped(25)
    assert sheet.max_column == 3
    # Time columns widen on a clock-change day so "02:00 (UTC+02:00)" never displays ###.
    assert _widths(sheet) == [22, 22, 20]
    assert _sheet(forecast_report()).max_column == 3


@pytest.mark.parametrize(
    ("day", "offset"),
    [(date(2026, 10, 25), "UTC+01:00"), (date(2026, 3, 29), "UTC+02:00")],
)
def test_a_clock_change_day_shows_the_offset_even_when_only_daylight_rows_are_exported(
    day: date, offset: str
) -> None:
    report = forecast_report(
        report_day(day, intervals=_clock_change_rows(day, 10)), report_day(day + timedelta(days=1))
    )
    sheet = _sheet(report)
    formats = [sheet.cell(row, 1).number_format for row in (17, 18)]
    assert formats == [f'hh:mm" ({offset})"'] * 2


def _title_height(name: str, workspace: str = "Delta") -> float:
    sheet = _sheet(replace(forecast_report(), plant_name=name, workspace_name=workspace))
    height = sheet.row_dimensions[1].height
    assert isinstance(height, (int, float))
    return height


@pytest.mark.parametrize(
    ("name", "lines"),
    [
        ("A" * 100, 6),
        ("AAAA\n" * 19 + "AAAAA", 6),
        ("North plant\n\nEast", 2),
        ("\n" * 99 + "A", 1),
    ],
    ids=["one long line", "twenty short lines", "an empty line", "leading newlines"],
)
def test_a_long_plant_name_wraps_in_a_row_tall_enough_to_show_it(name: str, lines: int) -> None:
    sheet = _sheet(replace(forecast_report(), plant_name=name))
    assert sheet["A1"].value == " ".join(name.split()) + " · Delta"
    assert sheet["A1"].alignment.wrap_text
    assert "A1:C1" in _merged(sheet)
    assert sheet.row_dimensions[1].height == _snapped(lines * 19 + 4)


def test_a_name_of_wide_letters_gets_a_taller_title_row_than_one_of_narrow_letters() -> None:
    assert _title_height("W" * 100) > _title_height("i" * 100)
    assert _title_height("W" * 100) >= 6 * 19


@pytest.mark.parametrize(
    ("name", "lines"),
    [
        ("KARAMAN GÜNEŞ ENERJİSİ ÜRETİM SANTRALİ MERKEZ", 3),
        ("WESTMOOR MEADOW WIND AND SOLAR POWER PARK", 3),
    ],
    ids=["turkish capitals", "english capitals"],
)
def test_a_long_name_in_capitals_gets_the_lines_it_needs(name: str, lines: int) -> None:
    assert _title_height(name) >= lines * 19


def test_a_long_word_in_capitals_breaks_between_whole_letters() -> None:
    assert _title_height("KARAMANMERKEZGÜNEŞENERJİSİGENELSANTRAL") == _snapped(3 * 19 + 4)


@pytest.mark.parametrize(
    ("name", "lines"),
    [("A " + "K" * 20, 3), ("GES KARAMANMERKEZGÜNEŞENERJİSİGENELSANTRAL", 4)],
    ids=["one letter", "an abbreviation"],
)
def test_an_overlong_word_after_a_short_word_starts_on_a_new_line(name: str, lines: int) -> None:
    assert _title_height(name) == _snapped(lines * 19 + 4)


@pytest.mark.parametrize(
    ("name", "lines"),
    [("a" * 24 + " ", 2), (" " + "a" * 24, 2), ("a" * 12 + "  " + "a" * 11, 2)],
    ids=["a trailing space", "a leading space", "two inner spaces"],
)
def test_spaces_at_the_ends_of_a_line_add_no_line(name: str, lines: int) -> None:
    assert _title_height(name) == _snapped(lines * 19 + 4)


def test_a_full_body_row_ending_in_a_space_stays_one_line_high() -> None:
    from pyracast.xlsx.widths import document_row_height

    assert document_row_height([("k" * 40 + " ", 42.0)]) == 25


def test_a_body_row_is_measured_by_the_text_written_to_its_cell() -> None:
    from pyracast.xlsx import DocumentBlock, DocumentColumn, DocumentSection, DocumentSheet, render
    from pyracast.xlsx import Workbook as XlsxWorkbook

    raw = render(
        XlsxWorkbook(
            sheets=(
                DocumentSheet(
                    "S",
                    "Title",
                    ("k" * 40 + "\x01" * 5,),
                    (
                        DocumentSection(
                            "Sec",
                            (
                                DocumentBlock(
                                    (DocumentColumn("A"), DocumentColumn("B"), DocumentColumn("C")),
                                    (),
                                ),
                            ),
                        ),
                    ),
                ),
            ),
            constant_memory=False,
        )
    )
    sheet = cast(Worksheet, load_workbook(BytesIO(raw)).active)
    assert sheet["A2"].value == "k" * 40
    assert sheet.row_dimensions[2].height == _snapped(25)


def test_turkish_subtitle_and_missing_data_note_rows_stay_one_line_high() -> None:
    missing = report_day(date(2026, 5, 10), None, coverage=0.0)
    sheet = _sheet(forecast_report(report_day(date(2026, 5, 9)), missing), "tr")
    assert sheet["A2"].value == "Üretim tahmini"
    assert sheet["A9"].value == "10 May\u0131s 2026 Pazar: tahmin verisi yok."
    assert sheet.row_dimensions[2].height == sheet.row_dimensions[9].height == _snapped(25)


def test_a_short_name_keeps_a_one_line_title_row() -> None:
    assert _title_height("Ova") == _snapped(23)
    assert _title_height("OVA") == _snapped(23)
    assert _title_height("North plant") == _snapped(23)
    assert _title_height("NORTH PLANT") == _snapped(23)


def test_a_very_long_name_of_wide_letters_stops_at_the_tallest_row() -> None:
    assert _title_height("W" * 2000) == _snapped(409)
    assert _title_height("Ova", "W" * 2000) == _snapped(409)


def test_workbook_cells_round_to_display_decimals_and_a_missing_value_is_never_zero() -> None:
    precise = report_day(TODAY, 1234567.891234, intervals=(report_interval(10, 1234.5678912),))
    sheet = _sheet(forecast_report(precise, report_day(TOMORROW, None, coverage=0)))
    assert sheet["C7"].value is None
    assert sheet["C8"].value == 1234567.89
    assert sheet["C18"].value == 1234.568
    assert sheet["C18"].number_format == "#,##0.000"
    words = _texts(_book(forecast_report(precise)))
    for word in ("Source", "Estimated", "Partial", "Coverage", "Updated", "Normal operation"):
        assert word not in words


@pytest.mark.parametrize(
    "days",
    [
        (report_day(TODAY, intervals=_hours(10)), report_day(TOMORROW, intervals=_hours(10))),
        (
            report_day(TODAY, intervals=_hours(10)),
            report_day(TOMORROW, outage_total=4.25, outage=True, intervals=_hours(10, outage=0.5)),
        ),
    ],
    ids=["plain", "with the outage column"],
)
def test_the_sheet_is_42_characters_wide_in_every_standard_variant(
    days: tuple[ReportDay, ...],
) -> None:
    sheet = _sheet(forecast_report(*days))
    assert sum(_widths(sheet)) == 42
    assert len(_widths(sheet)) == sheet.max_column
    assert sheet.auto_filter.ref is None
    labels = [sheet.cell(row, 1).value for row in range(13, sheet.max_row + 1)]
    assert "Date" not in labels


def test_each_day_has_its_dated_heading_and_header_and_the_days_alternate_fills() -> None:
    second = (report_interval(10, 1.0), report_interval(11, None))
    sheet = _sheet(
        forecast_report(
            report_day(TODAY, intervals=_hours(10, 11)),
            report_day(TOMORROW, intervals=second),
            report_day(DAY_THREE, intervals=_hours(10, 11)),
        )
    )
    for heading, day in ((13, DAY_THREE), (18, TOMORROW), (23, TODAY)):
        spacer = sheet.cell(heading - 1, 1)
        assert spacer.value is None
        day_cell = sheet.cell(heading, 1)
        assert day_cell.value == datetime.combine(day, datetime.min.time())
        assert f"A{heading}:C{heading}" in _merged(sheet)
        columns = [sheet.cell(heading + 1, column).value for column in (1, 2, 3)]
        assert columns == [
            "From",
            "To",
            "Forecast (MWh)",
        ]
        heading_fill = _fill(sheet, heading)
        header_fill = _fill(sheet, heading + 1)
        assert heading_fill == header_fill == INK
    daily_fills = [_fill(sheet, row) for row in (7, 8, 9)]
    assert daily_fills == [WHITE, TINT, WHITE]
    hourly_fills = [_fill(sheet, row) for row in (15, 16, 20, 21, 25, 26)]
    assert hourly_fills == [WHITE] * 2 + [TINT] * 2 + [WHITE] * 2
    assert sheet["C21"].value is None
    assert sheet["C21"].fill.fgColor.rgb.endswith(TINT)
    borders = _bordered(sheet)
    assert borders == []
    assert sheet.max_row == 26


def test_a_single_day_has_one_block() -> None:
    sheet = _sheet(forecast_report(report_day(TODAY, intervals=_hours(9, 10, 11))))
    headings = [
        row
        for row in range(1, sheet.max_row + 1)
        if sheet.cell(row, 1).value == datetime(2026, 10, 26)
    ]
    assert headings == [7, 11]
    columns = [sheet.cell(12, column).value for column in (1, 2, 3)]
    assert columns == [
        "From",
        "To",
        "Forecast (MWh)",
    ]
    assert sheet.max_row == 15
    fills = [_fill(sheet, row) for row in (7, 13, 14, 15)]
    assert fills == [WHITE] * 4


def test_the_report_title_keeps_literal_names_and_shows_plant_id_only_on_duplicates() -> None:
    day = report_day(date(2026, 10, 26))
    report = forecast_report(day, replace(day, day=date(2026, 10, 27)))
    assert report.tenant_id > 0
    for show_id, expected_plant in ((False, "=1+1 Çam"), (True, f"=1+1 Çam (#{report.region_id})")):
        source = replace(
            report, plant_name="=1+1 Çam\x01", workspace_name="Delta\u202e", show_plant_id=show_id
        )
        for language in ("en", "tr"):
            book = _book(source, language)
            sheet = book.worksheets[0]
            heading = f"{expected_plant} · Delta"
            assert sheet["A1"].value == heading
            assert heading in str(book.properties.title)
            assert all(
                cell.data_type == "s"
                for row in sheet
                for cell in row
                if isinstance(cell.value, str)
            )


@pytest.mark.parametrize(
    ("day", "quarters", "expected_offsets"),
    [
        (date(2026, 3, 29), 92, {"UTC+01:00", "UTC+02:00"}),
        (date(2026, 10, 25), 100, {"UTC+02:00", "UTC+01:00"}),
    ],
)
def test_dst_quarter_intervals_render_92_and_100_rows_with_utc_offsets(
    day: date, quarters: int, expected_offsets: set[str]
) -> None:
    from pyracast.local_time import local_day_bounds

    start, end = local_day_bounds(day, "Europe/Berlin")
    step = timedelta(minutes=15)
    rows = tuple(
        ReportInterval(
            start=start + index * step,
            end=start + (index + 1) * step,
            energy=0.25,
            outage_energy=None,
            complete=True,
            outage_complete=False,
        )
        for index in range(quarters)
    )
    assert rows[-1].end == end
    sheet = _sheet(forecast_report(report_day(day, total=quarters * 0.25, intervals=rows)))
    heading = next(
        row for row in range(1, sheet.max_row + 1) if sheet.cell(row, 1).value == "Hourly values"
    )
    interval_rows = [
        row
        for row in range(heading + 1, sheet.max_row + 1)
        if isinstance(sheet.cell(row, 1).value, datetime)
        and isinstance(sheet.cell(row, 2).value, datetime)
    ]
    assert len(interval_rows) == quarters
    formats = {sheet.cell(row, 1).number_format for row in interval_rows}
    for offset in expected_offsets:
        assert f'hh:mm" ({offset})"' in formats


@pytest.mark.parametrize("invalid", [30, True])
def test_build_workbook_rejects_unsupported_resolution_minutes(invalid: int) -> None:
    with pytest.raises(ValueError, match="15 or 60"):
        build_workbook(replace(forecast_report(), resolution_minutes=invalid))


def test_workbook_rounds_energy_cells_to_display_policy_and_keeps_incomplete_cells_blank() -> None:
    from pyracast.plants.models import LicenceKind

    unlicensed_800 = display_units_for(0.8, LicenceKind.UNLICENSED)
    day_800 = report_day(
        TODAY,
        total=0.0008,
        intervals=(
            report_interval(10, 3.6470474999999998),
            report_interval(11, 0.0004),
            report_interval(12, 0.0004),
            report_interval(13, 0.001),
        ),
    )
    sheet_800 = _sheet(replace(forecast_report(day_800), display_units=unlicensed_800))
    assert sheet_800["C7"].value == 1.0
    assert sheet_800["C7"].number_format == "#,##0"
    assert sheet_800["C13"].value == 3647.0
    assert sheet_800["C13"].number_format == "#,##0"
    assert sheet_800["C14"].value == 0.0
    assert sheet_800["C15"].value == 0.0
    assert sheet_800["C16"].value == 1.0

    licensed_day = report_day(
        TODAY,
        total=1234567.891234,
        outage_total=1234560.004,
        outage=True,
        status="estimated",
        intervals=(
            report_interval(10, 1234.5678912, outage=1000.1234),
            ReportInterval(
                start=datetime(2026, 10, 26, 11, tzinfo=UTC),
                end=datetime(2026, 10, 26, 12, tzinfo=UTC),
                energy=0.75,
                outage_energy=0.25,
                complete=False,
                outage_complete=False,
            ),
        ),
    )
    sheet_licensed = _sheet(forecast_report(licensed_day))
    assert sheet_licensed["C7"].value == 1234560.0
    assert sheet_licensed["D7"].value == 1234567.89
    assert sheet_licensed["C14"].value == 1000.123
    assert sheet_licensed["D14"].value == 1234.568
    assert sheet_licensed["C14"].number_format == "#,##0.000"
    assert sheet_licensed["D14"].number_format == "#,##0.000"
    assert sheet_licensed["C15"].value is None
    assert sheet_licensed["D15"].value is None


def test_quarter_plant_workbook_has_three_sections_and_lists_only_quarter_days() -> None:
    from pyracast.notifications.presentation import present_report

    day_one = date(2026, 10, 26)
    day_two = date(2026, 10, 27)
    step = timedelta(minutes=15)

    def quarter_payload(
        target_day: date,
        *,
        incomplete_second_hour: bool = False,
        outage: bool = False,
    ) -> dict[str, object]:
        base = datetime(target_day.year, target_day.month, target_day.day, 8, tzinfo=UTC)
        rows = []
        # Hour 0: 4 complete quarters (1.0 MWh normal; outage zeroes Q2 & Q3 -> 0.5 MWh).
        for q, normal_e in enumerate((0.1, 0.2, 0.3, 0.4)):
            value = 0.0 if (outage and q in (1, 2)) else normal_e
            rows.append(
                {
                    "start": (base + q * step).isoformat(),
                    "end": (base + (q + 1) * step).isoformat(),
                    "energy_mwh": value,
                    "partial_energy_mwh": value,
                    "coverage_fraction": 1.0,
                    "complete": True,
                }
            )
        # Hour 1: 3 of 4 quarters when incomplete_second_hour, else 4 quarters.
        hour_two = base + timedelta(hours=1)
        count = 3 if incomplete_second_hour else 4
        for q in range(count):
            value = 0.25
            rows.append(
                {
                    "start": (hour_two + q * step).isoformat(),
                    "end": (hour_two + (q + 1) * step).isoformat(),
                    "energy_mwh": value,
                    "partial_energy_mwh": value,
                    "coverage_fraction": 1.0,
                    "complete": True,
                }
            )
        day_start = datetime(target_day.year, target_day.month, target_day.day, 0, tzinfo=UTC)
        return {
            "start": day_start.isoformat(),
            "end": (day_start + timedelta(days=1)).isoformat(),
            "resolution_minutes": 15,
            "intervals": rows,
            "daylight": {
                "energy_mwh": None if incomplete_second_hour else (1.5 if outage else 2.0),
                "partial_energy_mwh": 1.75 if incomplete_second_hour else (1.5 if outage else 2.0),
                "coverage_fraction": 0.875 if incomplete_second_hour else 1.0,
                "windows": [
                    {"start": base.isoformat(), "end": (base + timedelta(hours=2)).isoformat()}
                ],
            },
        }

    def hourly_payload(target_day: date) -> dict[str, object]:
        base = datetime(target_day.year, target_day.month, target_day.day, 8, tzinfo=UTC)
        return {
            "resolution_minutes": 60,
            "intervals": [
                {
                    "start": base.isoformat(),
                    "end": (base + timedelta(hours=1)).isoformat(),
                    "energy_mwh": 1.5,
                    "partial_energy_mwh": 1.5,
                    "coverage_fraction": 1.0,
                    "complete": True,
                }
            ],
            "daylight": {
                "energy_mwh": 1.5,
                "partial_energy_mwh": 1.5,
                "coverage_fraction": 1.0,
                "windows": [
                    {"start": base.isoformat(), "end": (base + timedelta(hours=1)).isoformat()}
                ],
            },
        }

    def build_context(
        first_normal: dict[str, object] | None,
        second_normal: dict[str, object] | None,
        second_outage: dict[str, object] | None = None,
    ) -> dict[str, object]:
        return {
            "tenant_id": 3,
            "workspace_name": "Delta",
            "show_plant_id": False,
            "region_id": 9,
            "plant_id": 1,
            "plant_name": "Solar One",
            "timezone": "UTC",
            "resolution_minutes": 15,
            "days": [
                {
                    "date": day_one.isoformat(),
                    "slot_at": datetime(2026, 10, 26, 6, tzinfo=UTC).isoformat()
                    if first_normal
                    else None,
                    "normal": first_normal,
                    "outage": None,
                    "outage_status": None,
                },
                {
                    "date": day_two.isoformat(),
                    "slot_at": datetime(2026, 10, 26, 6, tzinfo=UTC).isoformat()
                    if second_normal
                    else None,
                    "normal": second_normal,
                    "outage": second_outage,
                    "outage_status": "estimated" if second_outage else None,
                    "other": {"assumption": "outage_over", "result": second_normal}
                    if second_outage
                    else None,
                },
            ],
        }

    # Mixed mail order A: today hourly (60), tomorrow quarters (15) with outage & incomplete hour.
    ctx_a = build_context(
        hourly_payload(day_one),
        quarter_payload(day_two, incomplete_second_hour=True, outage=False),
        quarter_payload(day_two, incomplete_second_hour=True, outage=True),
    )
    report_a = present_report(ctx_a, prepared_at=datetime(2026, 10, 26, 7, tzinfo=UTC), stale=False)
    assert [d.day for d in report_a.days if d.quarter_intervals] == [day_two]
    for language, sheet_title, hourly_heading, quarter_heading in (
        ("en", "Forecast", "Hourly values", "15-minute values"),
        ("tr", "Tahmin", "Saatlik değerler", "15 dakikal\u0131k değerler"),
    ):
        book = _book(report_a, language)
        assert len(book.worksheets) == 1
        sheet = cast(Worksheet, book.worksheets[0])
        assert sheet.title == sheet_title
        a_values = [sheet.cell(r, 1).value for r in range(1, sheet.max_row + 1)]
        hourly_row = a_values.index(hourly_heading) + 1
        quarter_row = a_values.index(quarter_heading) + 1
        assert quarter_row > hourly_row
        assert sheet.print_area.endswith(str(sheet.max_row))

        # Section 3 lists ONLY day_two (not day_one) and has zero subtotal rows.
        section3_dates = [
            cell
            for r in range(quarter_row + 1, sheet.max_row + 1)
            if isinstance(cell := sheet.cell(r, 1).value, datetime)
            and cell.hour == 0
            and cell.minute == 0
            and sheet.cell(r, 2).value is None
        ]
        assert [d.date() for d in section3_dates] == [day_two]
        section3_rows = [
            (r, start_cell, end_cell)
            for r in range(quarter_row + 1, sheet.max_row + 1)
            if isinstance(start_cell := sheet.cell(r, 1).value, datetime)
            and isinstance(end_cell := sheet.cell(r, 2).value, datetime)
        ]
        assert len(section3_rows) == 7
        assert all(end_cell - start_cell == step for _, start_cell, end_cell in section3_rows)
        assert all(sheet.cell(r, 3).number_format == "#,##0.000" for r, _, _ in section3_rows)

        # Section 2 has hourly rows for day_two first (hour 0 summed, hour 1 blank), then day_one.
        section2_rows = [
            r
            for r in range(hourly_row + 1, quarter_row)
            if isinstance(sheet.cell(r, 1).value, datetime)
            and isinstance(sheet.cell(r, 2).value, datetime)
        ]
        assert len(section2_rows) == 3  # 2 hours for day_two + 1 hour for day_one
        # Normal value (outage day total is None, so the outage scenario is excluded).
        assert sheet.cell(section2_rows[0], 3).value == 1.0
        assert sheet.cell(section2_rows[0], 3).number_format == "#,##0.000"
        assert sheet.cell(section2_rows[1], 3).value is None

    # Complete outage day sums mid-quarter outage energies into the hourly Forecast cell.
    ctx_outage = build_context(
        hourly_payload(day_one),
        quarter_payload(day_two, incomplete_second_hour=False, outage=False),
        quarter_payload(day_two, incomplete_second_hour=False, outage=True),
    )
    report_outage = present_report(
        ctx_outage, prepared_at=datetime(2026, 10, 26, 7, tzinfo=UTC), stale=False
    )
    sheet_outage = _sheet(report_outage, "en")
    a_out = [sheet_outage.cell(r, 1).value for r in range(1, sheet_outage.max_row + 1)]
    hourly_r = a_out.index("Hourly values") + 1
    quarter_r = a_out.index("15-minute values") + 1
    sec2 = [
        r
        for r in range(hourly_r + 1, quarter_r)
        if isinstance(sheet_outage.cell(r, 1).value, datetime)
        and isinstance(sheet_outage.cell(r, 2).value, datetime)
    ]
    assert sheet_outage.cell(sec2[0], 3).value == 0.5  # with mid-quarter full outage
    assert sheet_outage.cell(sec2[0], 4).value == 1.0  # without full outage

    # Mixed mail order B: today quarters (15), tomorrow missing -> section 3 lists ONLY day_one.
    ctx_b = build_context(quarter_payload(day_one), None)
    report_b = present_report(ctx_b, prepared_at=datetime(2026, 10, 26, 7, tzinfo=UTC), stale=False)
    assert [d.day for d in report_b.days if d.quarter_intervals] == [day_one]
    sheet_b = _sheet(report_b, "en")
    a_b = [sheet_b.cell(r, 1).value for r in range(1, sheet_b.max_row + 1)]
    q_b = a_b.index("15-minute values") + 1
    sec3_dates_b = [
        cell
        for r in range(q_b + 1, sheet_b.max_row + 1)
        if isinstance(cell := sheet_b.cell(r, 1).value, datetime)
        and cell.hour == 0
        and cell.minute == 0
        and sheet_b.cell(r, 2).value is None
    ]
    assert [d.date() for d in sec3_dates_b] == [day_one]


@pytest.mark.parametrize(
    ("dst_day", "expected_hours", "expected_quarters", "expected_offsets"),
    [
        (date(2026, 3, 29), 23, 92, ("UTC+01:00", "UTC+02:00")),
        (date(2026, 10, 25), 25, 100, ("UTC+02:00", "UTC+01:00")),
    ],
)
def test_quarter_workbook_and_days_handle_europe_berlin_dst_transitions(
    dst_day: date,
    expected_hours: int,
    expected_quarters: int,
    expected_offsets: tuple[str, str],
) -> None:
    from pyracast.local_time import local_day_bounds
    from pyracast.notifications.presentation import present_report

    start, end = local_day_bounds(dst_day, "Europe/Berlin")
    step = timedelta(minutes=15)
    assert (end - start) // step == expected_quarters
    intervals = [
        {
            "start": (start + idx * step).isoformat(),
            "end": (start + (idx + 1) * step).isoformat(),
            "mean_power_mw": 1.0,
            "energy_mwh": 0.25,
            "partial_energy_mwh": 0.25,
            "coverage_fraction": 1.0,
            "complete": True,
        }
        for idx in range(expected_quarters)
    ]
    normal: dict[str, object] = {
        "start": start.isoformat(),
        "end": end.isoformat(),
        "resolution_minutes": 15,
        "intervals": intervals,
        "daylight": {
            "energy_mwh": expected_hours * 1.0,
            "partial_energy_mwh": expected_hours * 1.0,
            "coverage_fraction": 1.0,
            "windows": [{"start": start.isoformat(), "end": end.isoformat()}],
        },
    }
    ctx: dict[str, object] = {
        "tenant_id": 3,
        "workspace_name": "Delta",
        "show_plant_id": False,
        "region_id": 9,
        "plant_id": 1,
        "plant_name": "Berlin Solar",
        "timezone": "Europe/Berlin",
        "resolution_minutes": 15,
        "days": [
            {
                "date": dst_day.isoformat(),
                "slot_at": start.isoformat(),
                "normal": normal,
                "outage": None,
                "outage_status": None,
            }
        ],
    }
    report = present_report(ctx, prepared_at=start, stale=False)
    assert len(report.days[0].intervals) == expected_hours
    assert all(row.complete and row.energy == 1.0 for row in report.days[0].intervals)
    assert len(report.days[0].quarter_intervals) == expected_quarters
    assert report.days[0].quarter_intervals[-1].end == end

    sheet = _sheet(report, "en")
    a_col = [sheet.cell(r, 1).value for r in range(1, sheet.max_row + 1)]
    hourly_r = a_col.index("Hourly values") + 1
    quarter_r = a_col.index("15-minute values") + 1
    hourly_rows = [
        r
        for r in range(hourly_r + 1, quarter_r)
        if isinstance(sheet.cell(r, 1).value, datetime)
        and isinstance(sheet.cell(r, 2).value, datetime)
    ]
    quarter_rows = [
        r
        for r in range(quarter_r + 1, sheet.max_row + 1)
        if isinstance(sheet.cell(r, 1).value, datetime)
        and isinstance(sheet.cell(r, 2).value, datetime)
    ]
    assert len(hourly_rows) == expected_hours
    assert len(quarter_rows) == expected_quarters
    formats = {sheet.cell(r, 1).number_format for r in quarter_rows}
    for offset in expected_offsets:
        assert f'hh:mm" ({offset})"' in formats


def test_same_report_always_renders_identical_bytes() -> None:
    report = forecast_report()
    with translation.override("tr"):
        first = build_workbook(report)
        second = build_workbook(report)
    assert second == first


def test_details_to_check_appears_as_a_note_row() -> None:
    from pyracast.notifications.event_messages import Step

    report = replace(
        forecast_report(),
        details_to_check=Step(
            text="Check the plant details before relying on this forecast.",
            link_label="Open plant",
            link="https://example.invalid/plant",
        ),
    )
    sheet = _sheet(report)
    assert sheet["A9"].value == "Check the plant details before relying on this forecast."
    assert _fill(sheet, 9) == NOTE


def test_interactive_workbook_labels_and_defensive_fallbacks() -> None:
    from pyracast.method_forecasts.other_figure import Assumption, OpenOutageItem, ReturnHourStates
    from pyracast.notifications.presentation import (
        OtherDay,
        ReportInterval,
        _return_hour_states,
        figure,
    )
    from pyracast.notifications.workbook import _build_interactive, _outage_label
    from pyracast.plants.display_units import DisplayUnits

    units = DisplayUnits.from_payload(None)
    assert "12.5" in _outage_label(
        OpenOutageItem(effect="reduced_capacity", available_dc_mw=12.5), units
    )
    assert _outage_label(OpenOutageItem(effect="reduced_capacity"), units) == "Partial outage"
    assert _return_hour_states({"outages": [], "hourly_states": []}) is None

    h0 = datetime(2026, 11, 10, 8, 0, tzinfo=UTC)
    h1 = datetime(2026, 11, 10, 9, 0, tzinfo=UTC)
    q0 = datetime(2026, 11, 10, 8, 0, tzinfo=UTC)
    q1 = datetime(2026, 11, 10, 8, 15, tzinfo=UTC)
    q_out = datetime(2026, 11, 10, 10, 0, tzinfo=UTC)
    q_out_end = datetime(2026, 11, 10, 10, 15, tzinfo=UTC)
    item_h = ReportInterval(
        start=h0, end=h1, energy=2.0, complete=True, outage_energy=None, outage_complete=False
    )
    item_q = ReportInterval(
        start=q0, end=q1, energy=0.5, complete=True, outage_energy=None, outage_complete=False
    )
    item_q_out = ReportInterval(
        start=q_out,
        end=q_out_end,
        energy=0.5,
        complete=True,
        outage_energy=None,
        outage_complete=False,
    )
    other_day = OtherDay(
        assumption=Assumption.OUTAGE_OVER,
        day=report_day(
            TOMORROW,
            total=4.0,
            intervals=(
                ReportInterval(
                    start=h0,
                    end=h1,
                    energy=4.0,
                    complete=True,
                    outage_energy=None,
                    outage_complete=False,
                ),
            ),
        ),
    )
    base_day = replace(
        report_day(TOMORROW, total=2.0, intervals=(item_h,)),
        quarter_intervals=(item_q,),
        daylight=((h0, q_out_end),),
        other=other_day,
    )
    report = forecast_report(report_day(TODAY), base_day)
    shown = figure(base_day)
    outage = (OpenOutageItem(effect="plant_stopped"),)
    # Missing hourly key.
    missing_h = replace(base_day, return_hours=ReturnHourStates(outage, ({}, {})))
    assert _build_interactive(report, missing_h, shown) is None
    # Explicit hours naming a timestamp absent from intervals.
    missing_explicit_h = replace(
        base_day,
        return_hours=ReturnHourStates(outage, ({}, {}), hours=("2026-04-20T00:00:00+00:00",)),
    )
    assert _build_interactive(report, missing_explicit_h, shown) is None
    # Mismatched quarter_states length.
    bad_q_len = replace(
        base_day,
        return_hours=ReturnHourStates(
            outage, ({h0.isoformat(): 4.0}, {h0.isoformat(): 2.0}), ({q0.isoformat(): 1.0},)
        ),
    )
    assert _build_interactive(report, bad_q_len, shown) is None
    # Missing quarter key.
    missing_q = replace(
        base_day,
        return_hours=ReturnHourStates(
            outage, ({h0.isoformat(): 4.0}, {h0.isoformat(): 2.0}), ({}, {})
        ),
    )
    assert _build_interactive(report, missing_q, shown) is None
    # Quarter outside all hourly slots.
    outside_q_day = replace(
        base_day,
        quarter_intervals=(item_q_out,),
        return_hours=ReturnHourStates(
            outage,
            ({h0.isoformat(): 4.0}, {h0.isoformat(): 2.0}),
            ({q_out.isoformat(): 1.0}, {q_out.isoformat(): 0.5}),
        ),
    )
    assert _build_interactive(report, outside_q_day, shown) is None


@pytest.mark.django_db
def test_forecast_export_update_status_made_at_and_notes() -> None:
    from types import SimpleNamespace

    from pyracast.incidents.evidence import IncidentEvidence
    from pyracast.incidents.models import IncidentKind, OutageEffect
    from pyracast.method_forecasts.assumed_state import AssumedState
    from pyracast.notifications.forecast_export import (
        _made_at,
        _update_status_for,
        forecast_workbook,
    )
    from pyracast.notifications.models import ForecastMailUpdateStatus
    from pyracast.plants.display_units import DisplayUnits

    t0 = datetime(2026, 11, 10, 6, 0, tzinfo=UTC)
    assert _update_status_for({"forecast_update": {"state": "updating"}}) == (
        ForecastMailUpdateStatus.UPDATING,
        None,
    )
    assert _update_status_for(
        {"forecast_update": {"state": "failed", "updated_at": t0.isoformat()}}
    ) == (ForecastMailUpdateStatus.FAILED, t0.isoformat())
    assert _update_status_for(
        {
            "forecast_update": {"state": "failed", "updated_at": None},
            "issue": SimpleNamespace(issued_at=t0),
        }
    ) == (ForecastMailUpdateStatus.FAILED, t0.isoformat())
    assert _made_at({}, {"updated_at": t0.isoformat()}) == t0
    assert _made_at({}, {"updated_at": t0}) == t0
    assert (
        _made_at(
            {"issue": SimpleNamespace(slot_at=t0)},
            {"updated_at": None},
        )
        == t0
    )
    assert _made_at({"issue": SimpleNamespace(slot_at=None, issued_at=t0)}, {}) == t0
    assert _made_at({"issue": SimpleNamespace(slot_at=None, issued_at=None)}, {}) is None

    stop = IncidentEvidence(
        incident_id=1,
        revision_id=1,
        revision=1,
        recorded_at=t0,
        kind=IncidentKind.INVERTER,
        title="",
        notes="",
        starts_at=datetime(2026, 11, 10, 5, 0, tzinfo=UTC),
        ends_at=datetime(2026, 11, 10, 10, 0, tzinfo=UTC),
        effect=OutageEffect.PLANT_STOPPED,
        stations_out=(),
        available_dc_mw=None,
        declared_configuration_id=1,
        cancelled_at=None,
    )
    normal = {
        "complete": True,
        "energy_mwh": 10.0,
        "partial_energy_mwh": 10.0,
        "coverage_fraction": 1.0,
        "resolution_minutes": 60,
        "limit_mw": 20.0,
        "daylight": {
            "complete": True,
            "energy_mwh": 10.0,
            "partial_energy_mwh": 10.0,
            "coverage_fraction": 1.0,
            "windows": [{"start": "2026-11-10T06:00:00Z", "end": "2026-11-10T10:00:00Z"}],
        },
        "intervals": [
            {
                "start": "2026-11-10T06:00:00Z",
                "end": "2026-11-10T07:00:00Z",
                "energy_mwh": 10.0,
                "complete": True,
            }
        ],
    }
    export_meta: dict[str, object] = {
        "now": datetime(2026, 11, 10, 6, 0, tzinfo=UTC),
        "today": date(2026, 11, 10),
        "display_units": DisplayUnits.from_payload(None).as_dict(),
        "known_stops": (stop,),
    }
    base_outlook: dict[str, object] = {
        "tenant_id": 1,
        "workspace_name": "Sunfield",
        "region_id": 1,
        "plant_id": 1,
        "plant_name": "Plant A",
        "date": "2026-11-10",
        "timezone": "Europe/Istanbul",
        "freshness": "fresh",
        "result": normal,
        "issue": SimpleNamespace(slot_at=t0, issued_at=t0),
        "assumed_state": AssumedState(
            stations_in_service=27,
            station_count=28,
            panels_mwp=10.0,
            whole_plant=False,
        ).as_dict(),
        "export_meta": export_meta,
    }
    raw_today, name_today = forecast_workbook(base_outlook)
    assert raw_today.startswith(b"PK")
    with translation.override("en"):
        stale, _ = forecast_workbook({**base_outlook, "freshness": "stale"})
    sheet = load_workbook(BytesIO(stale)).worksheets[0]
    assert str(sheet["A6"].value).startswith("The forecast could not be updated. Last update:")
    assert sheet["A6"].alignment.wrap_text
    assert _fill(sheet, 6) == NOTE
    assert "2026-11-10" in name_today
    stopped = {
        "status": "ready",
        "result": normal,
        "incidents": [{"kind": IncidentKind.PRICE, "effect": OutageEffect.PLANT_STOPPED}],
    }
    with translation.override("en"):
        priced, _ = forecast_workbook({**base_outlook, "outage_scenario": stopped})
    cells = [
        str(cell.value) for row in load_workbook(BytesIO(priced)).worksheets[0] for cell in row
    ]
    assert any("in which the plant is expected to stand" in text for text in cells)
    assert not any("includes the recorded full outage" in text for text in cells)
    past_outlook = {
        **base_outlook,
        "date": "2026-11-09",
        "export_meta": {**export_meta, "today": date(2026, 11, 10)},
    }
    raw_past, _ = forecast_workbook(past_outlook)
    assert raw_past.startswith(b"PK")
