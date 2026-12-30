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
    DocumentBlock,
    DocumentColumn,
    DocumentSection,
    DocumentSheet,
    FactRow,
    FactsSheet,
    MomentCell,
    NumberCell,
    TableBlock,
    TableSheet,
    TextCell,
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
from pyracast.xlsx.widths import (
    WidthTracker,
    cell_display_width,
    document_base_widths,
    document_widen,
    header_height,
    wrapped_lines,
)

SS = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"


def test_closed_cell_constructors_and_validation() -> None:
    assert text(None) is EMPTY
    assert text("hello") == TextCell("hello")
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


def test_widths_wrapping_and_browser_look_rules() -> None:
    assert cell_display_width(EMPTY) == 0.0
    assert cell_display_width(text("")) == 0.0
    assert cell_display_width(DayCell(date(2026, 9, 28))) >= 16.0
    assert cell_display_width(DayCell(date(1890, 1, 1))) >= 14.0
    assert cell_display_width(TimeCell(time(8, 0))) >= 8.0
    assert cell_display_width(TimeCell(datetime(1890, 1, 1, 8, 0))) >= 20.0
    assert cell_display_width(TimeCell(time(8, 0), utc_offset="UTC+02:00")) >= 22.0
    assert cell_display_width(MomentCell(datetime(2026, 9, 28, 8, 0))) >= 23.0
    assert cell_display_width(MomentCell(datetime(1890, 1, 1, 8, 0))) >= 20.0
    assert (
        cell_display_width(MomentCell(datetime(2026, 9, 28, 8, 0), utc_offset="UTC+02:00")) >= 36.0
    )
    assert cell_display_width(NumberCell(123456.789, 3)) >= 15.0
    assert wrapped_lines("Short", 12) == 1
    assert wrapped_lines("Two words fit", 20) == 1
    assert wrapped_lines("Pyracast hourly error, total (MWh)", 25) == 2
    assert wrapped_lines("Supercalifragilisticexpialidocious", 12) == 4
    assert header_height(["Short"], [0]) == 24
    assert header_height(["Pyracast hourly error, total (MWh)"], [0]) == 40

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
                    Column("Pyracast hourly error, total (MWh)", ColumnKind.NUMBER, decimals=2),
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
            ),
            TableSheet(
                name="Narrow",
                columns=(Column("Item", ColumnKind.TEXT),),
                rows=((text("Row"),),),
                auto_filter=False,
            ),
            FactsSheet(
                name="Facts",
                header=("Detail", "Value"),
                facts=(
                    FactRow("Plant", text("Alpha")),
                    FactRow("Total", number(12.34, decimals=2)),
                    FactRow("Day", day(date(2026, 9, 28))),
                ),
                tables=(
                    TableBlock(
                        title=None,
                        columns=(Column("Step", ColumnKind.TEXT),),
                        rows=((text("One"),),),
                    ),
                    TableBlock(
                        title="History",
                        columns=(
                            Column("Count", ColumnKind.NUMBER),
                            Column("Note", ColumnKind.TEXT),
                        ),
                        rows=((integer(3), text("After number")),),
                    ),
                ),
            ),
            TableSheet(
                name="Narrow",
                columns=(Column("Item", ColumnKind.TEXT),),
                rows=((text("Row"),),),
            ),
        ),
    )
    out = BytesIO()
    render_to(book, out)
    raw = out.getvalue()
    assert len(raw) == len(render(book))
    assert len(raw) > 0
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
        for sheet_idx, expected_orientation in ((1, "landscape"), (2, "portrait"), (3, "portrait")):
            sheet_xml = ET.fromstring(archive.read(f"xl/worksheets/sheet{sheet_idx}.xml"))  # noqa: S314
            print_opts = sheet_xml.find(f"{SS}printOptions")
            assert print_opts is None or print_opts.attrib.get("gridLines") != "1"
            setup = sheet_xml.find(f"{SS}pageSetup")
            assert setup is not None
            assert setup.attrib.get("orientation") == expected_orientation

    loaded = load_workbook(BytesIO(raw))
    table = loaded["Table"]
    assert table.row_dimensions[1].height == 39.75  # 40 pt snapped to Excel's 0.75 pt grid.
    assert table["A1"].alignment.horizontal == "left"
    assert table["A1"].alignment.vertical == "center"
    assert table["D1"].alignment.horizontal == "right"
    assert table["E1"].alignment.horizontal == "left"
    assert table["E1"].alignment.indent == 1
    assert table["A1"].alignment.indent == 0
    assert table["A3"].alignment.horizontal == "left"
    assert table["A3"].alignment.vertical == "top"
    assert table["B3"].alignment.horizontal == "left"
    assert table["C3"].alignment.horizontal == "left"
    assert table["D2"].alignment.horizontal == "right"
    assert table["D2"].alignment.vertical == "top"
    assert table["E2"].alignment.horizontal == "left"
    assert table["E2"].alignment.indent == 1
    assert table["A2"].value == "1890-01-01"
    assert table["B2"].value == "1890-01-01 08:00"
    assert table["C2"].value == "1890-01-01 08:00"
    assert table["E2"].value == "=SUM(A1:A2)"
    assert table["E2"].data_type == "s"
    assert table["E2"].number_format == "@"
    assert table["E3"].hyperlink is None

    facts = loaded["Facts"]
    assert facts.row_dimensions[1].height == 24
    assert facts["A1"].value == "Detail"
    assert facts["B1"].value == "Value"
    assert facts["A2"].font.bold is False
    assert facts["B3"].alignment.horizontal == "left"
    assert facts["B3"].alignment.vertical == "top"
    assert facts["B4"].alignment.horizontal == "left"
    assert facts["A9"].value == "History"
    assert facts["A10"].alignment.horizontal == "right"
    assert facts["B10"].alignment.horizontal == "left"
    assert facts["B10"].alignment.indent == 1
    assert facts["B11"].alignment.indent == 1


def test_document_sheet_validation_widening_pre_epoch_and_deterministic_created() -> None:
    with pytest.raises(ValueError, match="span"):
        DocumentColumn("Bad", span=0)
    with pytest.raises(ValueError, match="at least one column"):
        DocumentBlock(columns=(), rows=())
    with pytest.raises(ValueError, match="expected 1"):
        DocumentBlock(columns=(DocumentColumn("A"),), rows=((text("x"), text("y")),))
    with pytest.raises(ValueError, match="Inconsistent"):
        DocumentSheet(
            name="Bad",
            title="Title",
            subtitles=(),
            sections=(
                DocumentSection(
                    heading="S1",
                    blocks=(DocumentBlock(columns=(DocumentColumn("A", span=3),), rows=()),),
                ),
                DocumentSection(
                    heading="S2",
                    blocks=(DocumentBlock(columns=(DocumentColumn("A", span=4),), rows=()),),
                ),
            ),
        )

    assert document_base_widths(2) == [21.0, 21.0]
    span_widths = [8.0, 8.0]
    document_widen(
        span_widths, 0, 2, MomentCell(datetime(2026, 9, 28, 8, 0), utc_offset="UTC+02:00")
    )
    assert sum(span_widths) >= 30.0
    already_wide = [20.0, 20.0]
    document_widen(already_wide, 0, 2, DayCell(date(2026, 9, 28)))
    assert already_wide == [20.0, 20.0]

    fixed = datetime(2026, 11, 10, 7, 0, tzinfo=UTC)
    doc = Workbook(
        title="Doc",
        constant_memory=False,
        created=fixed,
        sheets=(
            DocumentSheet(
                name="Doc",
                title="Title",
                subtitles=("Sub",),
                sections=(
                    DocumentSection(
                        heading="Edge",
                        blocks=(
                            DocumentBlock(
                                banner=DayCell(date(1890, 1, 1)),
                                columns=(
                                    DocumentColumn("Day"),
                                    DocumentColumn("Time"),
                                    DocumentColumn("Moment"),
                                    DocumentColumn("Pre"),
                                ),
                                rows=(
                                    (
                                        DayCell(date(1890, 1, 1)),
                                        TimeCell(datetime(1890, 1, 1, 8, 0)),
                                        MomentCell(datetime(2026, 9, 28, 8, 0)),
                                        MomentCell(datetime(1890, 1, 1, 8, 0)),
                                    ),
                                    (
                                        EMPTY,
                                        text("note"),
                                        number(1234567.89, decimals=2),
                                        EMPTY,
                                    ),
                                ),
                            ),
                        ),
                        notes=("A note.",),
                    ),
                ),
            ),
        ),
    )
    first, second = render(doc), render(doc)
    assert first == second
    loaded = load_workbook(BytesIO(first))
    sheet = loaded["Doc"]
    assert sheet["A6"].value == "1890-01-01"
    assert sheet["A8"].value == "1890-01-01"
    assert sheet["B8"].value == "1890-01-01 08:00"
    assert sheet["C8"].value == datetime(2026, 9, 28, 8, 0)
    assert sheet["D8"].value == "1890-01-01 08:00"
    assert sheet["A9"].value is None
    assert sheet["B9"].value == "note"
    assert sheet["C9"].value == 1234567.89
    assert sheet["A10"].value == "A note."


def test_lookup_cell_and_document_controls_validate_invariants() -> None:
    from pyracast.xlsx import ChoiceControl, DocumentControls, LookupCell

    with pytest.raises(ValueError, match="index"):
        LookupCell("hourly", -1, 1.0)
    with pytest.raises(ValueError, match="decimals"):
        LookupCell("hourly", 0, 1.0, decimals=6)
    with pytest.raises(ValueError, match="finite"):
        LookupCell("hourly", 0, float("nan"))

    ctrl = ChoiceControl("Outage", "Start of day")
    with pytest.raises(ValueError, match=r"1\.\.3"):
        DocumentControls("O", "E", "N", "T", "M", "Tab", (), (("Start", 0, None),), ((1.0,),))
    with pytest.raises(ValueError, match="choice"):
        DocumentControls("O", "E", "N", "T", "M", "Tab", (ctrl,), (), ((1.0, 2.0),))
    with pytest.raises(ValueError, match="threshold"):
        DocumentControls(
            "O", "E", "N", "T", "M", "Tab", (ctrl,), (("Start", -1, None),), ((1.0, 2.0),)
        )
    with pytest.raises(ValueError, match="serial"):
        DocumentControls("O", "E", "N", "T", "M", "Tab", (ctrl,), (("Bad", 0, 1.0),), ((1.0, 2.0),))
    with pytest.raises(ValueError, match="hourly state"):
        DocumentControls("O", "E", "N", "T", "M", "Tab", (ctrl,), (("Start", 0, None),), ())
    with pytest.raises(ValueError, match="hourly_states"):
        DocumentControls("O", "E", "N", "T", "M", "Tab", (ctrl,), (("Start", 0, None),), ((1.0,),))
    with pytest.raises(ValueError, match="quarter_states"):
        DocumentControls(
            "O",
            "E",
            "N",
            "T",
            "M",
            "Tab",
            (ctrl,),
            (("Start", 0, None),),
            ((1.0, 2.0),),
            quarter_states=((5, (1.0, 2.0)),),
        )
    with pytest.raises(TypeError, match="DocumentSheet"):
        render(
            Workbook(
                sheets=(
                    TableSheet(
                        name="Bad",
                        columns=(Column("V", ColumnKind.NUMBER),),
                        rows=((LookupCell("hourly", 0, 1.0),),),
                    ),
                )
            )
        )


def test_document_controls_and_lookup_cell_writer_guards() -> None:
    from pyracast.xlsx import ChoiceControl, DocumentControls, LookupCell

    ctrl = ChoiceControl(label="Full outage", default="Start of day")
    controls = DocumentControls(
        label_heading="Outage",
        choice_heading="End time",
        notice="Note",
        error_title="Title",
        error_message="Message",
        table_sheet_name="Table",
        controls=(ctrl,),
        choices=(("Start of day", 0, None),),
        hourly_states=((1.0, 0.0),),
        quarter_states=((0, (0.25, 0.0)),),
    )
    # LookupCell without DocumentSheet.controls is rejected.
    with pytest.raises(ValueError, match="controls"):
        render(
            Workbook(
                sheets=(
                    DocumentSheet(
                        name="NoControls",
                        title="Title",
                        subtitles=(),
                        sections=(
                            DocumentSection(
                                heading="H",
                                blocks=(
                                    DocumentBlock(
                                        columns=(DocumentColumn("A"), DocumentColumn("B")),
                                        rows=((TextCell("x"), LookupCell("hourly", 0, 1.0)),),
                                    ),
                                ),
                            ),
                        ),
                    ),
                )
            )
        )
    # LookupCell spanning > 1 column is rejected.
    with pytest.raises(ValueError, match="span multiple columns"):
        render(
            Workbook(
                sheets=(
                    DocumentSheet(
                        name="SpanLookup",
                        title="Title",
                        subtitles=(),
                        controls=controls,
                        sections=(
                            DocumentSection(
                                heading="H",
                                blocks=(
                                    DocumentBlock(
                                        columns=(DocumentColumn("A", span=2),),
                                        rows=((LookupCell("hourly", 0, 1.0),),),
                                    ),
                                ),
                            ),
                        ),
                    ),
                )
            )
        )
    # Out-of-range hourly and quarter LookupCell indices are rejected.
    for kind in ("hourly", "quarter"):
        with pytest.raises(ValueError, match="out of range"):
            render(
                Workbook(
                    sheets=(
                        DocumentSheet(
                            name="OOB",
                            title="Title",
                            subtitles=(),
                            controls=controls,
                            sections=(
                                DocumentSection(
                                    heading="H",
                                    blocks=(
                                        DocumentBlock(
                                            columns=(DocumentColumn("A"), DocumentColumn("B")),
                                            rows=((TextCell("x"), LookupCell(kind, 5, 1.0)),),
                                        ),
                                    ),
                                ),
                            ),
                        ),
                    )
                )
            )
    # DocumentControls requires at least 2 columns.
    with pytest.raises(ValueError, match="at least 2 columns"):
        render(
            Workbook(
                sheets=(
                    DocumentSheet(
                        name="OneCol",
                        title="Title",
                        subtitles=(),
                        controls=controls,
                        sections=(
                            DocumentSection(
                                heading="H",
                                blocks=(
                                    DocumentBlock(
                                        columns=(DocumentColumn("A"),),
                                        rows=((TextCell("x"),),),
                                    ),
                                ),
                            ),
                        ),
                    ),
                )
            )
        )
    # DocumentControls on a 2-column sheet writes label without merging (choice_col == 1).
    two_col = render(
        Workbook(
            sheets=(
                DocumentSheet(
                    name="TwoCol",
                    title="Title",
                    subtitles=(),
                    controls=controls,
                    sections=(
                        DocumentSection(
                            heading="H",
                            blocks=(
                                DocumentBlock(
                                    columns=(DocumentColumn("A"), DocumentColumn("B")),
                                    rows=((TextCell("x"), LookupCell("hourly", 0, 1.0)),),
                                ),
                            ),
                        ),
                    ),
                ),
            )
        )
    )
    wb = load_workbook(BytesIO(two_col), data_only=False)
    assert wb["TwoCol"]["A4"].value == "Full outage"
    assert wb["TwoCol"]["B4"].value == "Start of day"


def test_brand_mark_assets_match_app_icon_and_embed_only_in_document_sheets() -> None:
    from pathlib import Path
    from zipfile import ZipFile

    from pyracast.brand import MARK_PNG_PIXELS, mark_png, mark_svg

    icon_path = Path(__file__).resolve().parents[1] / "web" / "src" / "app" / "icon.svg"
    icon_text = icon_path.read_text(encoding="utf-8").strip()
    derived_svg = mark_svg()
    assert 'aria-hidden="true"' in derived_svg
    assert 'focusable="false"' in derived_svg
    assert icon_text[icon_text.index(">") + 1 : icon_text.rindex("</svg>")] in derived_svg
    png = mark_png()
    assert png.startswith(b"\x89PNG\r\n\x1a\n")
    assert int.from_bytes(png[16:20], "big") == MARK_PNG_PIXELS
    assert int.from_bytes(png[20:24], "big") == MARK_PNG_PIXELS

    # DocumentSheet with sections embeds the decorative PNG inside the spacer row.
    with_sections = render(
        Workbook(
            constant_memory=False,
            sheets=(
                DocumentSheet(
                    name="Doc",
                    title="Title",
                    subtitles=("Sub 1", "Sub 2"),
                    sections=(
                        DocumentSection(
                            heading="Section",
                            blocks=(
                                DocumentBlock(
                                    columns=(DocumentColumn("A"),),
                                    rows=((TextCell("x"),),),
                                ),
                            ),
                        ),
                    ),
                ),
            ),
        )
    )
    with ZipFile(BytesIO(with_sections)) as zf:
        assert zf.read("xl/media/image1.png") == png
        drawing = zf.read("xl/drawings/drawing1.xml").decode()
        assert "<xdr:row>3</xdr:row>" in drawing
        assert "adec:decorative" in drawing

    # Empty DocumentSheet (no controls, no sections) omits the drawing.
    empty_doc = render(
        Workbook(
            constant_memory=False,
            sheets=(DocumentSheet(name="Empty", title="Title", subtitles=(), sections=()),),
        )
    )
    with ZipFile(BytesIO(empty_doc)) as zf:
        assert not any(name.startswith("xl/media/") for name in zf.namelist())

    # TableSheet and FactsSheet do not embed drawings.
    non_doc = render(
        Workbook(
            sheets=(
                FactsSheet(name="Facts", header=("K", "V"), facts=(FactRow("A", text("1")),)),
                TableSheet(
                    name="Table",
                    columns=(Column("Col", ColumnKind.TEXT),),
                    rows=((text("1"),),),
                ),
            )
        )
    )
    with ZipFile(BytesIO(non_doc)) as zf:
        assert not any(name.startswith("xl/media/") for name in zf.namelist())
