from datetime import datetime
from io import BytesIO
from typing import IO, Any

import xlsxwriter

from pyracast.xlsx.model import (
    EXCEL_EPOCH_YEAR,
    CellValue,
    DayCell,
    EmptyCell,
    FactsSheet,
    NumberCell,
    TableSheet,
    TextCell,
    TimeCell,
    Workbook,
    sanitize_sheet_name,
    sanitize_text,
)
from pyracast.xlsx.styles import StyleRegistry
from pyracast.xlsx.widths import WidthTracker

_PAPER_A4 = 9


def _configure_print(sheet: Any, *, landscape: bool, repeat_row: int | None) -> None:
    sheet.set_paper(_PAPER_A4)
    if landscape:
        sheet.set_landscape()
    sheet.fit_to_pages(1, 0)
    sheet.hide_gridlines(0)
    if repeat_row is not None:
        sheet.repeat_rows(repeat_row, repeat_row)


def _apply_widths(sheet: Any, tracker: WidthTracker) -> None:
    for col, width in enumerate(tracker.xlsxwriter_widths()):
        sheet.set_column(col, col, width)


def _write_cell(sheet: Any, row: int, col: int, cell: CellValue, styles: StyleRegistry) -> None:
    if isinstance(cell, EmptyCell):
        return
    if isinstance(cell, TextCell):
        sheet.write_string(row, col, sanitize_text(cell.value), styles.text())
        return
    if isinstance(cell, NumberCell):
        sheet.write_number(row, col, cell.value, styles.number(cell.decimals))
        return
    if isinstance(cell, DayCell):
        if cell.value.year < EXCEL_EPOCH_YEAR:
            sheet.write_string(row, col, cell.value.isoformat(), styles.text())
        else:
            sheet.write_datetime(row, col, cell.value, styles.day())
        return
    if isinstance(cell, TimeCell):
        if isinstance(cell.value, datetime) and cell.value.year < EXCEL_EPOCH_YEAR:
            sheet.write_string(
                row, col, cell.value.isoformat(sep=" ", timespec="minutes"), styles.text()
            )
        else:
            sheet.write_datetime(row, col, cell.value, styles.time(cell.utc_offset))
        return
    if cell.value.year < EXCEL_EPOCH_YEAR:
        sheet.write_string(
            row, col, cell.value.isoformat(sep=" ", timespec="minutes"), styles.text()
        )
    else:
        sheet.write_datetime(row, col, cell.value, styles.moment(cell.utc_offset))


def _write_table_sheet(wb: Any, spec: TableSheet, name: str, styles: StyleRegistry) -> None:
    sheet = wb.add_worksheet(name)
    tracker = WidthTracker(len(spec.columns))
    row_idx = 0

    for line in spec.intro_lines:
        sheet.write_string(row_idx, 0, sanitize_text(line), styles.note())
        row_idx += 1

    if spec.facts:
        for fact in spec.facts:
            sheet.write_string(row_idx, 0, sanitize_text(fact.label), styles.label())
            tracker.note_label(0, fact.label)
            _write_cell(sheet, row_idx, 1, fact.value, styles)
            tracker.note_cell(1, fact.value)
            row_idx += 1
        row_idx += 1

    header_row = row_idx
    for col, column in enumerate(spec.columns):
        heading = column.heading
        sheet.write_string(header_row, col, sanitize_text(heading), styles.header())
        tracker.note_header(col, heading)
    row_idx += 1

    last_data_row = header_row
    for row in spec.rows:
        for col, cell in enumerate(row):
            _write_cell(sheet, row_idx, col, cell, styles)
            tracker.note_cell(col, cell)
        last_data_row = row_idx
        row_idx += 1

    sheet.freeze_panes(header_row + 1, spec.freeze_columns)
    if spec.auto_filter and spec.columns:
        sheet.autofilter(header_row, 0, last_data_row, len(spec.columns) - 1)
    _apply_widths(sheet, tracker)
    _configure_print(sheet, landscape=spec.landscape, repeat_row=header_row)


def _write_facts_sheet(wb: Any, spec: FactsSheet, name: str, styles: StyleRegistry) -> None:
    sheet = wb.add_worksheet(name)
    tracker = WidthTracker(2)
    row_idx = 0

    if spec.header is not None:
        sheet.write_string(row_idx, 0, sanitize_text(spec.header[0]), styles.header())
        sheet.write_string(row_idx, 1, sanitize_text(spec.header[1]), styles.header())
        tracker.note_header(0, spec.header[0])
        tracker.note_header(1, spec.header[1])
        sheet.freeze_panes(1, 0)
        row_idx += 1

    for fact in spec.facts:
        sheet.write_string(row_idx, 0, sanitize_text(fact.label), styles.label())
        tracker.note_label(0, fact.label)
        _write_cell(sheet, row_idx, 1, fact.value, styles)
        tracker.note_cell(1, fact.value)
        row_idx += 1

    for table in spec.tables:
        if row_idx > 0:
            row_idx += 1
        if table.title is not None:
            sheet.write_string(row_idx, 0, sanitize_text(table.title), styles.section())
            tracker.note_label(0, table.title)
            row_idx += 1
        for col, column in enumerate(table.columns):
            heading = column.heading
            sheet.write_string(row_idx, col, sanitize_text(heading), styles.header())
            tracker.note_header(col, heading)
        row_idx += 1
        for row in table.rows:
            for col, cell in enumerate(row):
                _write_cell(sheet, row_idx, col, cell, styles)
                tracker.note_cell(col, cell)
            row_idx += 1

    _apply_widths(sheet, tracker)
    _configure_print(
        sheet,
        landscape=spec.landscape,
        repeat_row=0 if spec.header is not None else None,
    )


def render_to(workbook: Workbook, target: IO[bytes]) -> None:
    """Render a domain Workbook to a binary stream using XlsxWriter."""
    options: dict[str, Any] = {
        "strings_to_formulas": False,
        "strings_to_urls": False,
        "strings_to_numbers": False,
    }
    if workbook.constant_memory:
        options["constant_memory"] = True
    else:
        options["in_memory"] = True
    wb = xlsxwriter.Workbook(target, options)
    wb.set_properties({"author": "Pyracast", "title": workbook.title})
    styles = StyleRegistry(wb)
    used_names: set[str] = set()
    try:
        for spec in workbook.sheets:
            name = sanitize_sheet_name(spec.name, used_names)
            if isinstance(spec, TableSheet):
                _write_table_sheet(wb, spec, name, styles)
            else:
                _write_facts_sheet(wb, spec, name, styles)
    finally:
        wb.close()


def render(workbook: Workbook) -> bytes:
    """Render a domain Workbook to bytes."""
    output = BytesIO()
    render_to(workbook, output)
    return output.getvalue()
