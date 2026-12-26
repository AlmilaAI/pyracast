from collections.abc import Sequence
from datetime import datetime
from io import BytesIO
from typing import IO, Any

import xlsxwriter

from pyracast.xlsx.model import (
    EXCEL_EPOCH_YEAR,
    CellValue,
    Column,
    ColumnKind,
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
from pyracast.xlsx.widths import LANDSCAPE_WIDTH, WidthTracker, header_height

_PAPER_A4 = 9


def _column_layout(columns: Sequence[Column]) -> tuple[tuple[str, ...], tuple[int, ...]]:
    aligns = tuple("right" if col.kind is ColumnKind.NUMBER else "left" for col in columns)
    indents = tuple(
        1
        if i > 0 and columns[i - 1].kind is ColumnKind.NUMBER and col.kind is not ColumnKind.NUMBER
        else 0
        for i, col in enumerate(columns)
    )
    return aligns, indents


def _configure_print(sheet: Any, *, total_width: float) -> None:
    sheet.set_paper(_PAPER_A4)
    sheet.set_margins(left=0.5, right=0.5, top=0.7, bottom=0.7)
    if total_width > LANDSCAPE_WIDTH:
        sheet.set_landscape()
    sheet.fit_to_pages(1, 0)
    sheet.repeat_rows(0, 0)


def _apply_widths(sheet: Any, tracker: WidthTracker) -> None:
    for col, width in enumerate(tracker.xlsxwriter_widths()):
        sheet.set_column(col, col, width)


def _write_header_row(
    sheet: Any,
    row_idx: int,
    headings: Sequence[str],
    aligns: Sequence[str],
    indents: Sequence[int],
    styles: StyleRegistry,
    tracker: WidthTracker,
) -> None:
    sheet.set_row(row_idx, header_height(headings, indents))
    for col, (heading, align, indent) in enumerate(zip(headings, aligns, indents, strict=True)):
        sheet.write_string(
            row_idx, col, sanitize_text(heading), styles.header(align=align, indent=indent)
        )
        tracker.note_header(col, heading, indent=indent)


def _write_cell(
    sheet: Any,
    row: int,
    col: int,
    cell: CellValue,
    styles: StyleRegistry,
    *,
    align: str,
    indent: int,
) -> None:
    if isinstance(cell, EmptyCell):
        return
    if isinstance(cell, TextCell):
        sheet.write_string(
            row, col, sanitize_text(cell.value), styles.text(align=align, indent=indent)
        )
        return
    if isinstance(cell, NumberCell):
        sheet.write_number(
            row, col, cell.value, styles.number(cell.decimals, align=align, indent=indent)
        )
        return
    if isinstance(cell, DayCell):
        if cell.value.year < EXCEL_EPOCH_YEAR:
            sheet.write_string(
                row, col, cell.value.isoformat(), styles.text(align=align, indent=indent)
            )
        else:
            sheet.write_datetime(row, col, cell.value, styles.day(align=align, indent=indent))
        return
    if isinstance(cell, TimeCell):
        if isinstance(cell.value, datetime) and cell.value.year < EXCEL_EPOCH_YEAR:
            sheet.write_string(
                row,
                col,
                cell.value.isoformat(sep=" ", timespec="minutes"),
                styles.text(align=align, indent=indent),
            )
        else:
            sheet.write_datetime(
                row, col, cell.value, styles.time(cell.utc_offset, align=align, indent=indent)
            )
        return
    if cell.value.year < EXCEL_EPOCH_YEAR:
        sheet.write_string(
            row,
            col,
            cell.value.isoformat(sep=" ", timespec="minutes"),
            styles.text(align=align, indent=indent),
        )
    else:
        sheet.write_datetime(
            row, col, cell.value, styles.moment(cell.utc_offset, align=align, indent=indent)
        )


def _write_table_sheet(wb: Any, spec: TableSheet, name: str, styles: StyleRegistry) -> None:
    sheet = wb.add_worksheet(name)
    tracker = WidthTracker(len(spec.columns))
    aligns, indents = _column_layout(spec.columns)
    _write_header_row(
        sheet, 0, [column.heading for column in spec.columns], aligns, indents, styles, tracker
    )

    last_data_row = 0
    for row_idx, row in enumerate(spec.rows, start=1):
        for col, cell in enumerate(row):
            _write_cell(sheet, row_idx, col, cell, styles, align=aligns[col], indent=indents[col])
            tracker.note_cell(col, cell, indent=indents[col])
        last_data_row = row_idx

    sheet.freeze_panes(1, spec.freeze_columns)
    if spec.auto_filter and spec.columns:
        sheet.autofilter(0, 0, last_data_row, len(spec.columns) - 1)
    _apply_widths(sheet, tracker)
    _configure_print(sheet, total_width=tracker.total_width())


def _write_facts_sheet(wb: Any, spec: FactsSheet, name: str, styles: StyleRegistry) -> None:
    sheet = wb.add_worksheet(name)
    tracker = WidthTracker(2)
    _write_header_row(sheet, 0, spec.header, ("left", "left"), (0, 0), styles, tracker)
    sheet.freeze_panes(1, 0)
    row_idx = 1

    for fact in spec.facts:
        label_cell = TextCell(fact.label)
        _write_cell(sheet, row_idx, 0, label_cell, styles, align="left", indent=0)
        tracker.note_cell(0, label_cell)
        _write_cell(sheet, row_idx, 1, fact.value, styles, align="left", indent=0)
        tracker.note_cell(1, fact.value)
        row_idx += 1

    for table in spec.tables:
        row_idx += 1
        if table.title is not None:
            sheet.write_string(row_idx, 0, sanitize_text(table.title), styles.section())
            tracker.note_cell(0, TextCell(table.title))
            row_idx += 1
        aligns, indents = _column_layout(table.columns)
        _write_header_row(
            sheet,
            row_idx,
            [column.heading for column in table.columns],
            aligns,
            indents,
            styles,
            tracker,
        )
        row_idx += 1
        for row in table.rows:
            for col, cell in enumerate(row):
                _write_cell(
                    sheet, row_idx, col, cell, styles, align=aligns[col], indent=indents[col]
                )
                tracker.note_cell(col, cell, indent=indents[col])
            row_idx += 1

    _apply_widths(sheet, tracker)
    _configure_print(sheet, total_width=tracker.total_width())


def render_to(workbook: Workbook, target: IO[bytes]) -> None:
    options: dict[str, Any] = {
        "strings_to_formulas": False,
        "strings_to_urls": False,
        "strings_to_numbers": False,
    }
    # XlsxWriter silently disables constant_memory when in_memory is also set.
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
    output = BytesIO()
    render_to(workbook, output)
    return output.getvalue()
