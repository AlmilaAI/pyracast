from collections.abc import Iterable, Sequence
from datetime import date, datetime
from decimal import Decimal
from math import isfinite
from typing import Any, cast

from openpyxl import Workbook
from openpyxl.cell.cell import Cell, WriteOnlyCell
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter
from openpyxl.worksheet._write_only import WriteOnlyWorksheet
from openpyxl.worksheet.properties import PageSetupProperties
from openpyxl.worksheet.table import Table, TableStyleInfo
from openpyxl.worksheet.worksheet import Worksheet

from pyracast.plants.display_units import DisplayUnits
from pyracast.plants.report_identity import safe_text

XLSX_MIME = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"

DATE_FORMAT = "yyyy-mm-dd"
TIME_FORMAT = "hh:mm"
MOMENT_FORMAT = "yyyy-mm-dd hh:mm"
TEXT_FORMAT = "@"

HEADER_FONT = Font(bold=True, color="FFFFFF")
HEADER_FILL = PatternFill("solid", fgColor="09383A")
LABEL_FONT = Font(bold=True)
NOTE_FONT = Font(italic=True, color="4B5563")
SECTION_FONT = Font(size=12, bold=True, color="09383A")
WRAP_ALIGNMENT = Alignment(wrap_text=True, vertical="center")
TEXT_ALIGNMENT = Alignment(horizontal="left", vertical="center", wrap_text=True, indent=1)

type MomentCell = tuple[datetime | str, str]
type CellValue = date | int | float | Decimal | str | MomentCell | None
type Column = tuple[str, int, str]


def new_workbook(*, title: str = "", write_only: bool = False) -> Workbook:
    workbook = Workbook(write_only=write_only)
    workbook.properties.creator = workbook.properties.lastModifiedBy = "Pyracast"
    if title:
        workbook.properties.title = title
    return workbook


def configure_print(sheet: Worksheet | WriteOnlyWorksheet, *, landscape: bool = False) -> None:
    target = cast(Any, sheet)
    target.sheet_properties.pageSetUpPr = PageSetupProperties(fitToPage=True)
    target.page_setup.fitToWidth = 1
    target.page_setup.fitToHeight = 0
    if landscape:
        target.page_setup.orientation = "landscape"
    target.print_options.gridLines = True


def moment_cell(
    local: datetime, *, show_offset: bool = False, time_format: str = MOMENT_FORMAT
) -> MomentCell:
    show_offset = show_offset or local.utcoffset() != local.replace(fold=1 - local.fold).utcoffset()
    wall_time = local.replace(tzinfo=None)
    if local.year < 1900:
        return (local if show_offset else wall_time).isoformat(), ""
    if show_offset:
        offset = local.isoformat()[len(wall_time.isoformat()) :]
        return wall_time, f'{time_format}" (UTC{offset})"'
    return wall_time, time_format


def finite_scaled(units: DisplayUnits, value: Decimal | None) -> Decimal | None:
    scaled = units.scale_decimal_mwh(value)
    if scaled is None or not scaled.is_finite() or not isfinite(float(scaled)):
        return None
    return scaled


def finite_float(value: float | None, *, scale: int = 1) -> float | None:
    if value is None or not isfinite(value):
        return None
    scaled = value * scale if scale != 1 else value
    return scaled if isfinite(scaled) else None


def write_only_text_cell(sheet: WriteOnlyWorksheet, value: str) -> Cell:
    cell = WriteOnlyCell(sheet, safe_text(value))
    cell.data_type = "s"
    cell.number_format = TEXT_FORMAT
    cell.alignment = TEXT_ALIGNMENT
    return cell


def write_only_header_cell(sheet: WriteOnlyWorksheet, title: str) -> Cell:
    cell = WriteOnlyCell(sheet, safe_text(title))
    cell.data_type = "s"
    cell.font = HEADER_FONT
    cell.fill = HEADER_FILL
    cell.alignment = WRAP_ALIGNMENT
    return cell


def write_only_cell(
    sheet: WriteOnlyWorksheet, value: CellValue, number_format: str = ""
) -> Cell | None:
    if value is None:
        return None
    cell_value: date | int | float | Decimal | str
    if isinstance(value, tuple):
        cell_value, number_format = value
    elif isinstance(value, date) and not isinstance(value, datetime) and value.year < 1900:
        cell_value = value.isoformat()
    else:
        cell_value = value
    if isinstance(cell_value, str):
        return write_only_text_cell(sheet, cell_value)
    cell = WriteOnlyCell(sheet, cast(Any, cell_value))
    if number_format:
        cell.number_format = number_format
    return cell


def write_only_note_cell(sheet: WriteOnlyWorksheet, text: str) -> Cell:
    cell = WriteOnlyCell(sheet, safe_text(text))
    cell.data_type = "s"
    cell.font = NOTE_FONT
    return cell


def write_only_table_sheet(
    workbook: Workbook,
    title: str,
    columns: Sequence[Column],
    rows: Iterable[Sequence[CellValue]],
    *,
    intro_lines: Sequence[str] = (),
    freeze_panes: str | None = None,
    landscape: bool = False,
) -> WriteOnlyWorksheet:
    sheet = cast(WriteOnlyWorksheet, workbook.create_sheet(title))
    header_row = len(intro_lines) + 1
    sheet.freeze_panes = freeze_panes or f"A{header_row + 1}"
    configure_print(sheet, landscape=landscape)
    dimensions = cast(Any, sheet).column_dimensions
    for index, (_heading, width, _number_format) in enumerate(columns, 1):
        dimensions[get_column_letter(index)].width = width
    for line in intro_lines:
        sheet.append([write_only_note_cell(sheet, line)])
    sheet.append([write_only_header_cell(sheet, heading) for heading, _width, _fmt in columns])
    formats = tuple(number_format for _heading, _width, number_format in columns)
    for row in rows:
        sheet.append(
            [
                write_only_cell(sheet, value, number_format)
                for value, number_format in zip(row, formats, strict=True)
            ]
        )
    return sheet


def write_table_sheet(
    sheet: Worksheet,
    table_name: str,
    columns: Sequence[Column],
    rows: Iterable[Sequence[CellValue]],
    *,
    header_row: int = 1,
) -> None:
    sheet.freeze_panes = f"A{header_row + 1}"
    for index, (title, width, _format) in enumerate(columns, 1):
        sheet.column_dimensions[get_column_letter(index)].width = width
        header = sheet.cell(header_row, index, title)
        header.font = HEADER_FONT
        header.fill = HEADER_FILL
        header.alignment = WRAP_ALIGNMENT
    sheet.row_dimensions[header_row].height = 29
    for row_index, row in enumerate(rows, header_row + 1):
        for index, ((_title, _width, number_format), value) in enumerate(
            zip(columns, row, strict=True), 1
        ):
            if value is None:
                continue
            cell = cast(Cell, sheet.cell(row_index, index))
            cell_value: date | int | float | Decimal | str
            if isinstance(value, tuple):
                cell_value, number_format = value
            elif isinstance(value, date) and value.year < 1900:
                cell_value = value.isoformat()
            else:
                cell_value = value
            cell.value = safe_text(cell_value) if isinstance(cell_value, str) else cell_value
            if isinstance(cell_value, str):
                cell.data_type = "s"
                cell.alignment = WRAP_ALIGNMENT
            else:
                cell.number_format = number_format
    if sheet.max_row > header_row:
        end_column = get_column_letter(len(columns))
        table = Table(displayName=table_name, ref=f"A{header_row}:{end_column}{sheet.max_row}")
        table.tableStyleInfo = TableStyleInfo(name="TableStyleMedium2", showRowStripes=True)
        sheet.add_table(table)
