import csv
import gzip
from collections.abc import Mapping, Sequence
from io import BytesIO, TextIOWrapper

from openpyxl import Workbook
from openpyxl.cell.cell import WriteOnlyCell
from openpyxl.styles import Alignment
from openpyxl.utils import get_column_letter
from openpyxl.worksheet._write_only import WriteOnlyWorksheet

from pyracast.plants.comparison_workbook import HEADER_FILL, HEADER_FONT
from pyracast.plants.report_identity import safe_text

# Sheet, row, time, raw value, reason code, reason.
_WIDTHS = (18, 10, 24, 24, 28, 40)


def _text(sheet: WriteOnlyWorksheet, value: str) -> WriteOnlyCell:
    cell = WriteOnlyCell(sheet, safe_text(value))
    cell.data_type = "s"
    return cell


def _title(sheet: WriteOnlyWorksheet, value: str) -> WriteOnlyCell:
    cell = _text(sheet, value)
    cell.font = HEADER_FONT
    cell.fill = HEADER_FILL
    cell.alignment = Alignment(wrap_text=True, vertical="center")
    return cell


def refused_rows_workbook(data: bytes, header: Sequence[str], reasons: Mapping[str, str]) -> bytes:
    """Build the download from the gzipped rows that the import stored."""
    # Write-only: a file can have as many refused rows as the import accepts.
    workbook = Workbook(write_only=True)
    workbook.properties.creator = workbook.properties.lastModifiedBy = "Pyracast"
    sheet = workbook.create_sheet("Pyracast")
    sheet.freeze_panes = "A2"
    for column, width in enumerate(_WIDTHS, 1):
        sheet.column_dimensions[get_column_letter(column)].width = width
    sheet.append([_title(sheet, title) for title in header])
    with gzip.open(BytesIO(data)) as stored:
        for name, number, stamp, value, code in csv.reader(
            TextIOWrapper(stored, encoding="utf-8", newline="")
        ):
            sheet.append(
                [
                    _text(sheet, name),
                    int(number),
                    _text(sheet, stamp),
                    _text(sheet, value),
                    _text(sheet, code),
                    _text(sheet, reasons[code]),
                ]
            )
    output = BytesIO()
    workbook.save(output)
    return output.getvalue()
