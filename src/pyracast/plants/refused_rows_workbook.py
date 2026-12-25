import csv
import gzip
from collections.abc import Mapping, Sequence
from io import BytesIO, TextIOWrapper
from xml.sax.saxutils import escape
from zipfile import ZIP_DEFLATED, ZipFile

from openpyxl import Workbook
from openpyxl.cell.cell import Cell, WriteOnlyCell
from openpyxl.styles import Alignment
from openpyxl.utils import get_column_letter
from openpyxl.worksheet._write_only import WriteOnlyWorksheet

from pyracast.plants.comparison_workbook import HEADER_FILL, HEADER_FONT
from pyracast.plants.report_identity import safe_text

# Sheet, row, time, raw value, reason.
_WIDTHS = (18, 10, 24, 24, 40)
_FLUSH_ROWS = 4096


def _text(sheet: WriteOnlyWorksheet, value: str) -> Cell:
    cell = WriteOnlyCell(sheet, safe_text(value))
    cell.data_type = "s"
    return cell


def _title(sheet: WriteOnlyWorksheet, value: str) -> Cell:
    cell = _text(sheet, value)
    cell.font = HEADER_FONT
    cell.fill = HEADER_FILL
    cell.alignment = Alignment(wrap_text=True, vertical="center")
    return cell


def _header_workbook(header: Sequence[str]) -> bytes:
    workbook = Workbook(write_only=True)
    workbook.properties.creator = workbook.properties.lastModifiedBy = "Pyracast"
    sheet = workbook.create_sheet("Pyracast")
    sheet.freeze_panes = "A2"
    for column, width in enumerate(_WIDTHS, 1):
        sheet.column_dimensions[get_column_letter(column)].width = width
    sheet.append([_title(sheet, title) for title in header])
    output = BytesIO()
    workbook.save(output)
    return output.getvalue()


def _inline_cell(ref: str, value: str) -> str:
    text = safe_text(value)
    if not text:
        return f'<c r="{ref}" t="inlineStr" />'
    space = ' xml:space="preserve"' if text != text.strip() else ""
    return f'<c r="{ref}" t="inlineStr"><is><t{space}>{escape(text)}</t></is></c>'


def refused_rows_workbook(data: bytes, header: Sequence[str], reasons: Mapping[str, str]) -> bytes:
    """Build the download from the gzipped rows that the import stored."""
    template = _header_workbook(header)
    escaped_reasons = {code: escape(safe_text(label)) for code, label in reasons.items()}
    output = BytesIO()
    with (
        ZipFile(BytesIO(template)) as source,
        ZipFile(output, "w", ZIP_DEFLATED, compresslevel=1) as target,
    ):
        for info in source.infolist():
            if info.filename != "xl/worksheets/sheet1.xml":
                target.writestr(info, source.read(info.filename))
        sheet_xml = source.read("xl/worksheets/sheet1.xml").decode("utf-8")
        prefix, suffix = sheet_xml.split("</sheetData>", 1)
        with (
            target.open("xl/worksheets/sheet1.xml", "w") as sheet_out,
            gzip.open(BytesIO(data)) as stored,
        ):
            sheet_out.write(prefix.encode("utf-8"))
            buffered: list[str] = []
            for row_index, (name, number, stamp, value, code) in enumerate(
                csv.reader(TextIOWrapper(stored, encoding="utf-8", newline="")),
                2,
            ):
                buffered.append(
                    f'<row r="{row_index}">'
                    f"{_inline_cell(f'A{row_index}', name)}"
                    f'<c r="B{row_index}" t="n"><v>{int(number)}</v></c>'
                    f"{_inline_cell(f'C{row_index}', stamp)}"
                    f"{_inline_cell(f'D{row_index}', value)}"
                    f'<c r="E{row_index}" t="inlineStr"><is><t>{escaped_reasons[code]}</t></is></c>'
                    "</row>"
                )
                if len(buffered) >= _FLUSH_ROWS:
                    sheet_out.write("".join(buffered).encode("utf-8"))
                    buffered.clear()
            if buffered:
                sheet_out.write("".join(buffered).encode("utf-8"))
            sheet_out.write(("</sheetData>" + suffix).encode("utf-8"))
    return output.getvalue()
