from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from io import BytesIO
from typing import Any, cast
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

ZONE = ZoneInfo("Europe/Berlin")


def _interval(hour: int, energy: float | None, outage: float | None = None) -> ReportInterval:
    start = datetime(2026, 10, 26, hour, tzinfo=UTC)
    return ReportInterval(
        start=start,
        end=start + timedelta(hours=1),
        energy=energy,
        outage_energy=outage,
        complete=energy is not None,
        outage_complete=outage is not None,
    )


def _day(
    day: date,
    total: float | None = 12.5,
    *,
    coverage: float = 1.0,
    outage_total: float | None = None,
    outage: bool = False,
    status: str | None = None,
    intervals: tuple[ReportInterval, ...] = (),
) -> ReportDay:
    return ReportDay(
        day=day,
        slot_at=datetime(2026, 10, 26, 13, 2, tzinfo=UTC),
        total=total,
        partial=0.0,
        coverage=coverage,
        outage_total=outage_total,
        outage_partial=0.0,
        outage_coverage=1.0 if outage_total is not None else 0.0,
        has_outage=outage,
        intervals=intervals,
        outage_status=status,
    )


TODAY, TOMORROW, DAY_THREE = date(2026, 10, 26), date(2026, 10, 27), date(2026, 10, 28)
INK, TINT, WHITE, NOTE = "09383A", "DDEBEA", "FFFFFF", "F1F5F9"


def _report(*days: ReportDay, stale: bool = False) -> ForecastReport:
    return ForecastReport(
        tenant_id=3,
        region_id=9,
        workspace_name="Delta",
        show_plant_id=False,
        plant_name="=unsafe\x01",
        timezone="Europe/Berlin",
        prepared_at=datetime(2026, 10, 26, 13, 5, tzinfo=UTC),
        days=days
        or (_day(TODAY, intervals=(_interval(10, 0.0), _interval(11, None))), _day(TOMORROW)),
        display_units=display_units_for(None, None),
        stale=stale,
    )


def _book(report: ForecastReport, language: str = "en") -> Workbook:
    with translation.override(language):
        return load_workbook(BytesIO(build_workbook(report)))


def _sheet(report: ForecastReport, language: str = "en") -> Worksheet:
    (sheet,) = _book(report, language).worksheets
    return cast(Worksheet, sheet)


def _texts(book: Workbook) -> str:
    return " ".join(str(cell.value) for sheet in book.worksheets for row in sheet for cell in row)


def _hours(*hours: int, outage: float | None = None) -> tuple[ReportInterval, ...]:
    return tuple(_interval(hour, 1.0, outage) for hour in hours)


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


def _widths(sheet: Worksheet) -> list[float]:
    return [sheet.column_dimensions[letter].width for letter in sorted(sheet.column_dimensions)]


@pytest.mark.parametrize(
    ("language", "name", "line", "label", "headings", "top", "columns"),
    [
        (
            "en",
            "Forecast",
            "Generation forecast · Pyracast",
            "Forecast (MWh)",
            ["Daily totals", "Hourly values"],
            ['"Forecast data: "dd mmm yyyy hh:mm', "Time zone", "Unit", "Date"],
            ["From", "To"],
        ),
        (
            "tr",
            "Tahmin",
            "Üretim tahmini · Pyracast",
            "Tahmin (MWh)",
            ["Günlük toplamlar", "Saatlik değerler"],
            ['"Tahmin verisi: "dd.mm.yyyy hh:mm', "Saat dilimi", "Birim", "Tarih"],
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
    book = _book(_report(), language)
    sheet = cast(Worksheet, book.active)
    day_format = "dd.mm.yyyy" if language == "tr" else "dd mmm yyyy"
    assert book.sheetnames == [name]
    assert book.properties.creator == "Pyracast"
    assert book.properties.title.startswith("=unsafe ")
    assert sheet["A1"].value == "=unsafe (#9) · Delta (#3)"
    assert sheet["A1"].data_type == "s"
    assert sheet["A1"].font.b
    assert sheet["A1"].font.sz == 14
    assert sheet["A2"].value == line
    assert sheet["A4"].value == datetime(2026, 10, 26, 14, 2)
    assert sheet["A4"].number_format == top[0]
    assert sheet["A5"].value == f"{top[1]}: Europe/Berlin (UTC+1)"
    assert sheet["A6"].value == f"{top[2]}: MWh"
    daily_heading = [sheet.cell(row, 1).value for row in (3, 7, 8)]
    assert daily_heading == [None, None, headings[0]]
    assert sheet["A8"].font.b
    daily_columns = [sheet.cell(9, column).value for column in (1, 2, 3)]
    assert daily_columns == [top[3], None, label]
    dates = [sheet.cell(row, 1).value for row in (10, 11)]
    assert dates == [
        datetime(2026, 10, 26),
        datetime(2026, 10, 27),
    ]
    assert sheet["C10"].value == 12.5
    assert sheet["C10"].number_format == "#,##0.00"
    assert sheet["C10"].data_type == "n"
    assert sheet["A10"].number_format == day_format
    hourly_heading = [sheet.cell(row, 1).value for row in (12, 13, 14)]
    assert hourly_heading == [None, headings[1], None]
    assert sheet["A13"].font.b
    assert sheet["A15"].value == datetime(2026, 10, 26)
    assert sheet["A15"].number_format == day_format
    hourly_columns = [sheet.cell(16, column).value for column in (1, 2, 3)]
    assert hourly_columns == [*columns, label]
    starts = [sheet.cell(row, 1).value for row in (17, 18)]
    assert starts == [
        datetime(2026, 10, 26, 11),
        datetime(2026, 10, 26, 12),
    ]
    next_heading = [sheet.cell(row, 1).value for row in (19, 20)]
    assert next_heading == [None, datetime(2026, 10, 27)]
    assert sheet.max_row == 21
    assert _merged(sheet) == {
        "A1:C1",
        "A2:C2",
        "A4:C4",
        "A5:C5",
        "A6:C6",
        "A8:C8",
        "A9:B9",
        "A10:B10",
        "A11:B11",
        "A13:C13",
        "A15:C15",
        "A20:C20",
    }
    assert not any(
        isinstance(cell.value, str) and cell.value.startswith("=")
        for row in sheet
        for cell in row
        if cell.coordinate != "A1"
    )


def test_a_calculated_full_outage_adds_the_figure_without_it_and_says_so() -> None:
    affected = _day(
        TOMORROW,
        outage_total=4.25,
        outage=True,
        status="estimated",
        intervals=(_interval(10, 2.0, 1.0), _interval(11, 3.0, None)),
    )
    sheet = _sheet(_report(_day(TODAY), affected))
    daily_columns = [sheet.cell(9, column).value for column in (1, 3, 4)]
    assert daily_columns == [
        "Date",
        "Forecast (MWh)",
        "Without full outage (MWh)",
    ]
    today_totals = [sheet.cell(10, column).value for column in (3, 4)]
    assert today_totals == [12.5, 12.5]
    tomorrow_totals = [sheet.cell(11, column).value for column in (3, 4)]
    assert tomorrow_totals == [4.25, 12.5]
    assert sheet["A12"].value == "The Forecast column includes the recorded full outage."
    hourly_heading = [sheet.cell(row, 1).value for row in (13, 14)]
    assert hourly_heading == [None, "Hourly values"]
    assert sheet["A19"].value == datetime(2026, 10, 27)
    hourly_columns = [sheet.cell(20, column).value for column in range(1, 5)]
    assert hourly_columns == [
        "From",
        "To",
        "Forecast (MWh)",
        "Without full outage (MWh)",
    ]
    forecast = [sheet.cell(row, 3).value for row in (21, 22)]
    assert forecast == [1.0, None]
    without_outage = [sheet.cell(row, 4).value for row in (21, 22)]
    assert without_outage == [2.0, 3.0]
    assert sheet.auto_filter.ref is None
    assert _widths(sheet) == [9, 9, 12, 12]
    assert sheet.row_dimensions[20].height == 70


@pytest.mark.parametrize("language", ["en", "tr"])
def test_each_day_without_a_total_or_with_an_excluded_outage_has_one_note(language: str) -> None:
    excluded = _day(TODAY, outage=True, status="unknown_impact", outage_total=3.0)
    incomplete = _day(TOMORROW, None, coverage=0.5)
    sheet = _sheet(_report(excluded, incomplete, stale=True), language)
    notes = {
        "en": [
            "Newer forecast data was not available.",
            "Mon 26 Oct 2026: the recorded outage is not included.",
            "Tue 27 Oct 2026: data is missing for some hours; no daily total.",
        ],
        "tr": [
            "Daha yeni tahmin verisi al\u0131namad\u0131.",
            "26 Ekim 2026 Pazartesi: kay\u0131tl\u0131 kesinti dahil değildir.",
            "27 Ekim 2026 Sal\u0131: baz\u0131 saatlerin verisi eksik; günlük toplam verilmedi.",
        ],
    }[language]
    note_rows = [sheet.cell(row, 1).value for row in (12, 13, 14, 15)]
    assert note_rows == [*notes, None]
    assert {"A12:C12", "A13:C13", "A14:C14"} <= _merged(sheet)
    note_fills = [_fill(sheet, row) for row in (12, 13, 14)]
    assert note_fills == [NOTE] * 3
    wrapped = all(sheet.cell(row, 1).alignment.wrap_text for row in (12, 13, 14))
    assert wrapped
    assert sheet["D9"].value is None
    assert sheet["C10"].value == 12.5
    assert sheet["C11"].value is None
    missing = _day(TOMORROW, None, coverage=0.0)
    sheet = _sheet(_report(_day(TODAY), missing), language)
    assert sheet["A12"].value == (
        "Tue 27 Oct 2026: no forecast data."
        if language == "en"
        else "27 Ekim 2026 Sal\u0131: tahmin verisi yok."
    )
    assert sheet["A13"].value is None


def test_the_sheet_reads_at_a_glance_without_grid_filter_or_frozen_rows() -> None:
    partial = replace(_interval(11, 0.75), complete=False)
    sheet = _sheet(_report(_day(TODAY, intervals=(_interval(10, 0.0), partial)), _day(TOMORROW)))
    assert sheet.max_row == 21
    assert sheet.max_column == 3
    assert sheet.freeze_panes is None
    assert sheet.auto_filter.ref is None
    assert sheet.print_title_rows is None
    assert sheet.print_area == "'Forecast'!$A$1:$C$21"
    assert sheet.page_setup.fitToWidth == 1
    assert sheet.page_setup.fitToHeight == 0
    assert sheet.sheet_view.showGridLines is False
    assert sheet.sheet_view.showRowColHeaders is False
    assert sheet.sheet_view.zoomScale == 100
    assert _widths(sheet) == [9, 9, 24]
    for header in (sheet["A9"], sheet["A15"], sheet["A16"]):
        assert header.font.b
        assert header.font.color.rgb.endswith(WHITE)
        assert header.fill.fgColor.rgb.endswith(INK)
    fills = [_fill(sheet, row) for row in (8, 9, 11, 13, 15, 16)]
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
    assert sheet["C17"].value == 0
    assert sheet["C17"].data_type == "n"
    assert sheet["C17"].number_format == "#,##0.000"
    assert sheet["C17"].font.color.rgb.endswith(INK)
    assert sheet["C18"].value is None
    for cell in (sheet["A5"], sheet["A10"], sheet["C10"], sheet["A17"], sheet["C17"]):
        assert cell.alignment.horizontal == "center"
        assert cell.alignment.wrap_text


def _clock_change_rows(day: date, first_hour: int) -> tuple[ReportInterval, ...]:
    start = datetime.combine(day, datetime.min.time(), UTC) + timedelta(hours=first_hour)
    return tuple(
        replace(
            _interval(10, 1.0),
            start=start + timedelta(hours=hour),
            end=start + timedelta(hours=hour + 1),
        )
        for hour in range(2)
    )


def test_a_clock_change_day_shows_each_times_utc_offset_inside_the_time_cells() -> None:
    report = _report(
        _day(date(2026, 10, 25), intervals=_clock_change_rows(date(2026, 10, 25), 0)),
        _day(TODAY, intervals=_hours(10)),
    )
    sheet = _sheet(report, "tr")
    assert sheet["A17"].value == sheet["A18"].value == datetime(2026, 10, 25, 2)
    formats = [sheet.cell(row, column).number_format for row in (17, 18) for column in (1, 2)]
    assert formats == [
        'hh:mm"\nUTC+2"',
        'hh:mm"\nUTC+1"',
        'hh:mm"\nUTC+1"',
        'hh:mm"\nUTC+1"',
    ]
    assert sheet.row_dimensions[17].height == 40
    assert sheet["A22"].value == datetime(2026, 10, 26, 11)
    assert sheet["A22"].number_format == sheet["B22"].number_format == "hh:mm"
    assert sheet.max_column == 3
    assert _widths(sheet) == [9, 9, 24]
    assert _sheet(_report()).max_column == 3


@pytest.mark.parametrize(
    ("day", "offset"),
    [(date(2026, 10, 25), "UTC+1"), (date(2026, 3, 29), "UTC+2")],
)
def test_a_clock_change_day_shows_the_offset_even_when_only_daylight_rows_are_exported(
    day: date, offset: str
) -> None:
    report = _report(
        _day(day, intervals=_clock_change_rows(day, 10)), _day(day + timedelta(days=1))
    )
    sheet = _sheet(report)
    formats = [sheet.cell(row, 1).number_format for row in (17, 18)]
    assert formats == [f'hh:mm"\n{offset}"'] * 2


def _title_height(name: str, workspace: str = "Delta") -> float:
    sheet = _sheet(replace(_report(), plant_name=name, workspace_name=workspace))
    height = sheet.row_dimensions[1].height
    assert isinstance(height, (int, float))
    return height


@pytest.mark.parametrize(
    ("name", "lines"),
    [
        ("A" * 100, 7),
        ("AAAA\n" * 19 + "AAAAA", 7),
        ("North plant\n\nEast", 2),
        ("\n" * 99 + "A", 1),
    ],
    ids=["one long line", "twenty short lines", "an empty line", "leading newlines"],
)
def test_a_long_plant_name_wraps_in_a_row_tall_enough_to_show_it(name: str, lines: int) -> None:
    sheet = _sheet(replace(_report(), plant_name=name))
    assert sheet["A1"].value == " ".join(name.split()) + " (#9) · Delta (#3)"
    assert sheet["A1"].alignment.wrap_text
    assert "A1:C1" in _merged(sheet)
    assert sheet.row_dimensions[1].height == lines * 19 + 4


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
    assert _title_height("KARAMANMERKEZGÜNEŞENERJİSİGENELSANTRAL") == 3 * 19 + 4


@pytest.mark.parametrize(
    ("name", "lines"),
    [("A " + "K" * 20, 3), ("GES KARAMANMERKEZGÜNEŞENERJİSİGENELSANTRAL", 4)],
    ids=["one letter", "an abbreviation"],
)
def test_an_overlong_word_after_a_short_word_starts_on_a_new_line(name: str, lines: int) -> None:
    assert _title_height(name) == lines * 19 + 4


@pytest.mark.parametrize(
    ("name", "lines"),
    [("a" * 24 + " ", 2), (" " + "a" * 24, 2), ("a" * 12 + "  " + "a" * 11, 2)],
    ids=["a trailing space", "a leading space", "two inner spaces"],
)
def test_spaces_at_the_ends_of_a_line_add_no_line(name: str, lines: int) -> None:
    assert _title_height(name) == lines * 19 + 4


def test_a_full_body_row_ending_in_a_space_stays_one_line_high() -> None:
    report = _report()
    sheet = _sheet(
        replace(
            report,
            display_units=replace(report.display_units, energy=cast(Any, "k" * 34 + " ")),
        )
    )
    assert sheet.row_dimensions[6].height == 25


def test_a_body_row_is_measured_by_the_text_written_to_its_cell() -> None:
    report = _report()
    sheet = _sheet(
        replace(
            report,
            display_units=replace(report.display_units, energy=cast(Any, "k" * 34 + "\x01" * 5)),
        )
    )
    assert sheet["A6"].value == "Unit: " + "k" * 34
    assert sheet.row_dimensions[6].height == 25


def test_turkish_subtitle_and_missing_data_note_rows_stay_one_line_high() -> None:
    missing = _day(date(2026, 5, 10), None, coverage=0.0)
    sheet = _sheet(_report(_day(date(2026, 5, 9)), missing), "tr")
    assert sheet["A2"].value == "Üretim tahmini · Pyracast"
    assert sheet["A12"].value == "10 May\u0131s 2026 Pazar: tahmin verisi yok."
    assert sheet.row_dimensions[2].height == sheet.row_dimensions[12].height == 25


def test_a_short_name_keeps_a_one_line_title_row() -> None:
    assert _title_height("Ova") == 23
    assert _title_height("OVA") == 23
    assert _title_height("North plant") == 42
    assert _title_height("NORTH PLANT") == 42


def test_a_very_long_name_of_wide_letters_stops_at_the_tallest_row() -> None:
    assert _title_height("W" * 2000) == 409
    assert _title_height("Ova", "W" * 2000) == 409


def test_workbook_cells_round_to_display_decimals_and_a_missing_value_is_never_zero() -> None:
    precise = _day(TODAY, 1234567.891234, intervals=(_interval(10, 1234.5678912),))
    sheet = _sheet(_report(precise, _day(TOMORROW, None, coverage=0)))
    assert sheet["C10"].value == 1234567.89
    assert sheet["C11"].value is None
    assert sheet["C18"].value == 1234.568
    assert sheet["C18"].number_format == "#,##0.000"
    words = _texts(_book(_report(precise)))
    for word in ("Source", "Estimated", "Partial", "Coverage", "Updated", "Normal operation"):
        assert word not in words


@pytest.mark.parametrize(
    "days",
    [
        (_day(TODAY, intervals=_hours(10)), _day(TOMORROW, intervals=_hours(10))),
        (
            _day(TODAY, intervals=_hours(10)),
            _day(TOMORROW, outage_total=4.25, outage=True, intervals=_hours(10, outage=0.5)),
        ),
        (
            _day(date(2026, 10, 25), intervals=_clock_change_rows(date(2026, 10, 25), 0)),
            _day(TODAY, intervals=_hours(10)),
        ),
    ],
    ids=["plain", "with the outage column", "with a clock change"],
)
def test_the_sheet_is_42_characters_wide_in_every_variant(days: tuple[ReportDay, ...]) -> None:
    sheet = _sheet(_report(*days))
    assert sum(_widths(sheet)) == 42
    assert len(_widths(sheet)) == sheet.max_column
    assert sheet.auto_filter.ref is None
    labels = [sheet.cell(row, 1).value for row in range(13, sheet.max_row + 1)]
    assert "Date" not in labels


def test_each_day_has_its_dated_heading_and_header_and_the_days_alternate_fills() -> None:
    second = (_interval(10, 1.0), _interval(11, None))
    sheet = _sheet(
        _report(
            _day(TODAY, intervals=_hours(10, 11)),
            _day(TOMORROW, intervals=second),
            _day(DAY_THREE, intervals=_hours(10, 11)),
        )
    )
    for heading, day in ((16, TODAY), (21, TOMORROW), (26, DAY_THREE)):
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
    daily_fills = [_fill(sheet, row) for row in (10, 11, 12)]
    assert daily_fills == [WHITE, TINT, WHITE]
    hourly_fills = [_fill(sheet, row) for row in (18, 19, 23, 24, 28, 29)]
    assert hourly_fills == [WHITE] * 2 + [TINT] * 2 + [WHITE] * 2
    assert sheet["C24"].value is None
    assert sheet["C24"].fill.fgColor.rgb.endswith(TINT)
    borders = _bordered(sheet)
    assert borders == []
    assert sheet.max_row == 29


def test_a_single_day_has_one_block() -> None:
    sheet = _sheet(_report(_day(TODAY, intervals=_hours(9, 10, 11))))
    headings = [
        row
        for row in range(1, sheet.max_row + 1)
        if sheet.cell(row, 1).value == datetime(2026, 10, 26)
    ]
    assert headings == [10, 14]
    columns = [sheet.cell(15, column).value for column in (1, 2, 3)]
    assert columns == [
        "From",
        "To",
        "Forecast (MWh)",
    ]
    assert sheet.max_row == 18
    fills = [_fill(sheet, row) for row in (10, 16, 17, 18)]
    assert fills == [WHITE] * 4


def test_the_report_title_keeps_both_identifiers_and_literal_names() -> None:
    day = _day(date(2026, 10, 26))
    report = _report(day, replace(day, day=date(2026, 10, 27)))
    assert report.tenant_id > 0
    source = replace(report, plant_name="=1+1 Çam\x01", workspace_name="Delta\u202e")
    for language in ("en", "tr"):
        book = _book(source, language)
        sheet = book.worksheets[0]
        heading = f"=1+1 Çam (#{source.region_id}) · Delta (#{source.tenant_id})"
        assert sheet["A1"].value == heading
        assert heading in str(book.properties.title)
        assert all(
            cell.data_type == "s" for row in sheet for cell in row if isinstance(cell.value, str)
        )


@pytest.mark.parametrize(
    ("day", "quarters", "expected_offsets"),
    [
        (date(2026, 3, 29), 92, {"UTC+1", "UTC+2"}),
        (date(2026, 10, 25), 100, {"UTC+2", "UTC+1"}),
    ],
)
def test_dst_quarter_intervals_render_92_and_100_rows_with_utc_offsets(
    day: date, quarters: int, expected_offsets: set[str]
) -> None:
    from pyracast.irradiance import local_day_bounds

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
    sheet = _sheet(_report(_day(day, total=quarters * 0.25, intervals=rows)))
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
        assert f'hh:mm"\n{offset}"' in formats


@pytest.mark.parametrize("invalid", [30, True])
def test_build_workbook_rejects_unsupported_resolution_minutes(invalid: int) -> None:
    with pytest.raises(ValueError, match="15 or 60"):
        build_workbook(replace(_report(), resolution_minutes=invalid))


def test_workbook_rounds_energy_cells_to_display_policy_and_keeps_incomplete_cells_blank() -> None:
    from pyracast.plants.models import LicenceKind

    unlicensed_800 = display_units_for(0.8, LicenceKind.UNLICENSED)
    day_800 = _day(
        TODAY,
        total=0.0008,
        intervals=(
            _interval(10, 3.6470474999999998),
            _interval(11, 0.0004),
            _interval(12, 0.0004),
        ),
    )
    sheet_800 = _sheet(replace(_report(day_800), display_units=unlicensed_800))
    assert sheet_800["C10"].value == 1.0
    assert sheet_800["C10"].number_format == "#,##0"
    assert sheet_800["C16"].value == 3647.0
    assert sheet_800["C16"].number_format == "#,##0"
    assert sheet_800["C17"].value == 0.0
    assert sheet_800["C18"].value == 0.0

    licensed_day = _day(
        TODAY,
        total=1234567.891234,
        outage_total=1234560.004,
        outage=True,
        status="estimated",
        intervals=(
            _interval(10, 1234.5678912, outage=1000.1234),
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
    sheet_licensed = _sheet(_report(licensed_day))
    assert sheet_licensed["C10"].value == 1234560.0
    assert sheet_licensed["D10"].value == 1234567.89
    assert sheet_licensed["C17"].value == 1000.123
    assert sheet_licensed["D17"].value == 1234.568
    assert sheet_licensed["C17"].number_format == "#,##0.000"
    assert sheet_licensed["D17"].number_format == "#,##0.000"
    assert sheet_licensed["C18"].value is None
    assert sheet_licensed["D18"].value is None


def test_quarter_plant_workbook_has_three_sections_and_lists_only_quarter_days() -> None:
    from pyracast.notifications.presentation import present_report, quarter_days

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
        # Hour 0: 4 complete quarters (0.1 + 0.2 + 0.3 + 0.4 = 1.0 MWh normal; outage zeroes Q2 & Q3 -> 0.5 MWh).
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
            value = 0.25 if not outage else 0.25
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
                    "assumed_state": None,
                    "forecast_basis": None,
                },
                {
                    "date": day_two.isoformat(),
                    "slot_at": datetime(2026, 10, 26, 6, tzinfo=UTC).isoformat()
                    if second_normal
                    else None,
                    "normal": second_normal,
                    "outage": second_outage,
                    "outage_status": "estimated" if second_outage else None,
                    "assumed_state": None,
                    "forecast_basis": None,
                },
            ],
        }

    # Mixed mail order A: today hourly (60), tomorrow quarters (15) with mid-quarter outage & incomplete 2nd hour.
    ctx_a = build_context(
        hourly_payload(day_one),
        quarter_payload(day_two, incomplete_second_hour=True, outage=False),
        quarter_payload(day_two, incomplete_second_hour=True, outage=True),
    )
    report_a = present_report(ctx_a, prepared_at=datetime(2026, 10, 26, 7, tzinfo=UTC), stale=False)
    assert [d.day for d in quarter_days(report_a)] == [day_two]
    for language, sheet_title, hourly_heading, quarter_heading in (
        ("en", "Forecast", "Hourly values", "15-minute values"),
        ("tr", "Tahmin", "Saatlik değerler", "15 dakikalık değerler"),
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
            sheet.cell(r, 1).value
            for r in range(quarter_row + 1, sheet.max_row + 1)
            if isinstance(sheet.cell(r, 1).value, datetime)
            and sheet.cell(r, 1).value.hour == 0
            and sheet.cell(r, 1).value.minute == 0
            and sheet.cell(r, 2).value is None
        ]
        assert [d.date() for d in section3_dates] == [day_two]
        section3_rows = [
            r
            for r in range(quarter_row + 1, sheet.max_row + 1)
            if isinstance(sheet.cell(r, 1).value, datetime)
            and isinstance(sheet.cell(r, 2).value, datetime)
        ]
        assert len(section3_rows) == 7
        assert all(
            sheet.cell(r, 2).value - sheet.cell(r, 1).value == step for r in section3_rows
        )
        assert all(sheet.cell(r, 3).number_format == "#,##0.000" for r in section3_rows)

        # Section 2 has hourly rows for day_two: hour 0 summed (0.5 outage / 1.0 normal), hour 1 blank (3/4 quarters).
        section2_rows = [
            r
            for r in range(hourly_row + 1, quarter_row)
            if isinstance(sheet.cell(r, 1).value, datetime)
            and isinstance(sheet.cell(r, 2).value, datetime)
        ]
        assert len(section2_rows) == 3  # 1 hour for day_one + 2 hours for day_two
        assert sheet.cell(section2_rows[1], 3).value == 1.0  # normal (outage day total None -> excluded)
        assert sheet.cell(section2_rows[1], 3).number_format == "#,##0.000"
        assert sheet.cell(section2_rows[2], 3).value is None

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
    assert sheet_outage.cell(sec2[1], 3).value == 0.5  # with mid-quarter full outage
    assert sheet_outage.cell(sec2[1], 4).value == 1.0  # without full outage

    # Mixed mail order B: today quarters (15), tomorrow missing -> section 3 lists ONLY day_one.
    ctx_b = build_context(quarter_payload(day_one), None)
    report_b = present_report(ctx_b, prepared_at=datetime(2026, 10, 26, 7, tzinfo=UTC), stale=False)
    assert [d.day for d in quarter_days(report_b)] == [day_one]
    sheet_b = _sheet(report_b, "en")
    a_b = [sheet_b.cell(r, 1).value for r in range(1, sheet_b.max_row + 1)]
    q_b = a_b.index("15-minute values") + 1
    sec3_dates_b = [
        sheet_b.cell(r, 1).value
        for r in range(q_b + 1, sheet_b.max_row + 1)
        if isinstance(sheet_b.cell(r, 1).value, datetime)
        and sheet_b.cell(r, 1).value.hour == 0
        and sheet_b.cell(r, 1).value.minute == 0
        and sheet_b.cell(r, 2).value is None
    ]
    assert [d.date() for d in sec3_dates_b] == [day_one]


@pytest.mark.parametrize(
    ("dst_day", "expected_hours", "expected_quarters", "expected_offsets"),
    [
        (date(2026, 3, 29), 23, 92, ("UTC+1", "UTC+2")),
        (date(2026, 10, 25), 25, 100, ("UTC+2", "UTC+1")),
    ],
)
def test_quarter_workbook_and_days_handle_europe_berlin_dst_transitions(
    dst_day: date,
    expected_hours: int,
    expected_quarters: int,
    expected_offsets: tuple[str, str],
) -> None:
    from pyracast.irradiance import local_day_bounds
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
                "assumed_state": None,
                "forecast_basis": None,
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
        assert f'hh:mm"\n{offset}"' in formats
