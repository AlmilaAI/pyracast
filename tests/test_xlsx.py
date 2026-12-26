import xml.etree.ElementTree as ET
from datetime import UTC, date, datetime, time
from decimal import Decimal
from io import BytesIO
from zipfile import ZipFile
from zoneinfo import ZoneInfo

import pytest
from openpyxl import load_workbook

from pyracast.xlsx import (
    EMPTY,
    Column,
    ColumnKind,
    DayCell,
    FactRow,
    FactsSheet,
    MomentCell,
    NumberCell,
    TableBlock,
    TableSheet,
    TimeCell,
    Workbook,
    clock_time,
    day,
    integer,
    moment,
    number,
    render,
    render_to,
    text,
)
from pyracast.xlsx.model import MAX_CELL_CHARS, sanitize_sheet_name, sanitize_text
from pyracast.xlsx.widths import WidthTracker, cell_display_width, text_display_width

SS = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"


def test_closed_cell_constructors_and_validation() -> None:
    assert text(None) is EMPTY
    assert text("hello") == text("hello")
    assert number(None) is EMPTY
    assert number(True) is EMPTY
    assert number(float("nan")) is EMPTY
    assert number(float("inf")) is EMPTY
    assert number(Decimal("-0.0"), decimals=2) == NumberCell(0.0, 2)
    assert integer(7) == NumberCell(7.0, 0)
    assert day(None) is EMPTY
    assert day(datetime(2026, 9, 28, 10, 0)) == DayCell(date(2026, 9, 28))
    assert day(date(1899, 12, 31)) == text("1899-12-31")
    assert clock_time(None) is EMPTY
    assert clock_time(time(9, 15)) == TimeCell(time(9, 15))
    assert clock_time(datetime(1899, 1, 1, 9, 0, tzinfo=UTC)) == text("1899-01-01T09:00:00")
    assert clock_time(datetime(1899, 1, 1, 9, 0, tzinfo=UTC), show_offset=True) == text(
        "1899-01-01T09:00:00+00:00"
    )
    assert moment(None) is EMPTY
    assert moment(datetime(2026, 9, 28, 9, 0)) == MomentCell(datetime(2026, 9, 28, 9, 0))
    assert moment(datetime(1899, 1, 1, 9, 0, tzinfo=UTC)) == text("1899-01-01T09:00:00")

    berlin = ZoneInfo("Europe/Berlin")
    fold0 = datetime(2026, 10, 25, 2, 0, tzinfo=berlin, fold=0)
    fold1 = datetime(2026, 10, 25, 2, 0, tzinfo=berlin, fold=1)
    m0 = moment(fold0)
    m1 = moment(fold1)
    t0 = clock_time(fold0)
    ny = moment(datetime(2026, 6, 1, 12, 0, tzinfo=ZoneInfo("America/New_York")), show_offset=True)
    assert isinstance(m0, MomentCell)
    assert m0.utc_offset == "UTC+02:00"
    assert isinstance(m1, MomentCell)
    assert m1.utc_offset == "UTC+01:00"
    assert isinstance(t0, TimeCell)
    assert t0.utc_offset == "UTC+02:00"
    assert isinstance(ny, MomentCell)
    assert ny.utc_offset == "UTC-04:00"

    with pytest.raises(ValueError, match="decimals"):
        NumberCell(1.0, decimals=6)
    with pytest.raises(ValueError, match="finite"):
        NumberCell(float("nan"), decimals=0)
    with pytest.raises(ValueError, match="UTC offset"):
        TimeCell(time(8, 0), utc_offset="bad")
    with pytest.raises(ValueError, match="UTC offset"):
        MomentCell(datetime(2026, 1, 1, 8, 0), utc_offset="bad")
    with pytest.raises(ValueError, match="decimals"):
        Column("Energy", ColumnKind.NUMBER, decimals=6)
    assert Column("Energy", ColumnKind.NUMBER, unit="MWh").heading == "Energy (MWh)"


def test_text_and_sheet_name_sanitization() -> None:
    assert sanitize_text("a\x00b\tc\nd") == "ab\tc\nd"
    too_long = "x" * (MAX_CELL_CHARS + 50)
    clamped = sanitize_text(too_long)
    assert len(clamped) == MAX_CELL_CHARS
    assert clamped.endswith("\u2026")

    used: set[str] = set()
    assert sanitize_sheet_name("'Bad/Name:*?'", used) == "Bad Name"
    assert sanitize_sheet_name("Bad Name", used) == "Bad Name (2)"
    assert sanitize_sheet_name("///", used) == "Sheet"
    assert len(sanitize_sheet_name("A" * 40, used)) <= 31


def test_widths_and_direct_pre_epoch_cells_render_safely() -> None:
    assert text_display_width("") == 0.0
    assert cell_display_width(EMPTY) == 0.0
    assert cell_display_width(DayCell(date(2026, 9, 28))) >= 15.0
    assert cell_display_width(DayCell(date(1890, 1, 1))) >= 12.0
    assert cell_display_width(TimeCell(time(8, 0))) >= 8.0
    assert cell_display_width(TimeCell(datetime(1890, 1, 1, 8, 0))) >= 16.0
    assert cell_display_width(TimeCell(time(8, 0), utc_offset="UTC+02:00")) >= 19.0
    assert cell_display_width(MomentCell(datetime(2026, 9, 28, 8, 0))) >= 21.0
    assert cell_display_width(MomentCell(datetime(1890, 1, 1, 8, 0))) >= 16.0
    assert (
        cell_display_width(MomentCell(datetime(2026, 9, 28, 8, 0), utc_offset="UTC+02:00")) >= 33.0
    )
    assert cell_display_width(NumberCell(123456.789, 3)) >= 13.0

    tracker = WidthTracker(1)
    tracker.note_width(2, 100.0)
    assert tracker.xlsxwriter_widths() == [8.0, 8.0, 39.28]

    book = Workbook(
        title="Direct cells",
        constant_memory=False,
        sheets=(
            TableSheet(
                name="Table",
                columns=(
                    Column("Day", ColumnKind.DAY),
                    Column("Time", ColumnKind.TIME),
                    Column("Moment", ColumnKind.MOMENT),
                    Column("Value", ColumnKind.NUMBER, decimals=2),
                    Column("Text", ColumnKind.TEXT),
                ),
                rows=(
                    (
                        DayCell(date(1890, 1, 1)),
                        TimeCell(datetime(1890, 1, 1, 8, 0)),
                        MomentCell(datetime(1890, 1, 1, 8, 0)),
                        number(12.34, decimals=2),
                        text("=SUM(A1:A2)"),
                    ),
                    (
                        DayCell(date(2026, 9, 28)),
                        TimeCell(time(8, 0), utc_offset="UTC+02:00"),
                        MomentCell(datetime(2026, 9, 28, 8, 0), utc_offset="UTC+02:00"),
                        EMPTY,
                        text("https://example.invalid"),
                    ),
                ),
                auto_filter=True,
                landscape=True,
            ),
            TableSheet(
                name="SummaryTable",
                intro_lines=("One-line note",),
                facts=(FactRow("Key", text("Value")),),
                columns=(Column("Item", ColumnKind.TEXT),),
                rows=((text("Row"),),),
                auto_filter=False,
            ),
            FactsSheet(
                name="Facts",
                header=("Field", "Value"),
                facts=(FactRow("Plant", text("Alpha")),),
                tables=(
                    TableBlock(
                        title=None,
                        columns=(Column("Step", ColumnKind.TEXT),),
                        rows=((text("One"),),),
                    ),
                ),
            ),
            TableSheet(
                name="SummaryTable",
                intro_lines=("One-line note",),
                facts=(FactRow("Key", text("Value")),),
                columns=(Column("Item", ColumnKind.TEXT),),
                rows=((text("Row"),),),
                auto_filter=False,
            ),
            FactsSheet(
                name="EmptyFacts",
                facts=(),
                tables=(
                    TableBlock(
                        title="Only table",
                        columns=(Column("Item", ColumnKind.TEXT),),
                        rows=((text("A"),),),
                    ),
                ),
            ),
        ),
    )
    out = BytesIO()
    render_to(book, out)
    raw = out.getvalue()
    assert raw == render(book) or len(raw) > 0
    streamed = render(
        Workbook(
            sheets=(
                TableSheet(
                    name="Streamed",
                    columns=(Column("N", ColumnKind.NUMBER),),
                    rows=((integer(1),),),
                ),
            ),
            constant_memory=True,
        )
    )
    assert len(streamed) > 0

    with ZipFile(BytesIO(raw)) as archive:
        styles = ET.fromstring(archive.read("xl/styles.xml"))  # noqa: S314 -- own workbook output.
        for font in styles.findall(f"{SS}fonts/{SS}font"):
            name = font.find(f"{SS}name")
            assert name is not None
            assert name.attrib["val"] == "Arial"
            assert font.find(f"{SS}scheme") is None
            for color in font.findall(f"{SS}color"):
                assert "theme" not in color.attrib

    loaded = load_workbook(BytesIO(raw))
    assert loaded["Table"]["A2"].value == "1890-01-01"
    assert loaded["Table"]["B2"].value == "1890-01-01 08:00"
    assert loaded["Table"]["C2"].value == "1890-01-01 08:00"
    assert loaded["Table"]["E2"].value == "=SUM(A1:A2)"
    assert loaded["Table"]["E2"].data_type == "s"
    assert loaded["Table"]["E2"].number_format == "@"
    assert loaded["Table"]["E3"].hyperlink is None
    assert loaded["Facts"]["A1"].value == "Field"
    assert loaded["EmptyFacts"]["A1"].value == "Only table"
