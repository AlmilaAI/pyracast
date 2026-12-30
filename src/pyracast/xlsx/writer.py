from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from io import BytesIO
from typing import IO, Any

import xlsxwriter
from xlsxwriter.utility import xl_col_to_name, xl_rowcol_to_cell

from pyracast.brand import MARK_PNG_PIXELS, mark_png
from pyracast.xlsx.model import (
    EXCEL_EPOCH_YEAR,
    CellValue,
    Column,
    ColumnKind,
    DayCell,
    DocumentBlock,
    DocumentControls,
    DocumentSheet,
    EmptyCell,
    FactsSheet,
    InternalLink,
    LookupCell,
    NumberCell,
    TableSheet,
    TextCell,
    TimeCell,
    Workbook,
    sanitize_sheet_name,
    sanitize_text,
)
from pyracast.xlsx.styles import (
    DATE_FORMAT,
    DOC_NOTE_BG,
    DOC_TINT_BG,
    DOC_WHITE_BG,
    TEXT_FORMAT,
    StyleRegistry,
    moment_format,
    number_format,
    time_format,
)
from pyracast.xlsx.widths import (
    LANDSCAPE_WIDTH,
    XLSXWRITER_MAX_WIDTH,
    WidthTracker,
    document_base_widths,
    document_row_height,
    document_title_height,
    document_widen,
    header_height,
)

_PAPER_A4 = 9
_MAX_INLINE_LIST_CHARS = 255
_DOC_MARK_PX = 18


def _sheet_ref(name: str) -> str:
    return f"'{name.replace(chr(39), chr(39) * 2)}'"


@dataclass(frozen=True, slots=True)
class _LookupContext:
    table_ref: str
    chosen_col: str
    hourly_count: int
    quarter_count: int

    def formula(self, cell: LookupCell) -> str:
        if cell.kind == "total":
            return (
                f"=ROUND(SUM({self.table_ref}!${self.chosen_col}$2:"
                f"${self.chosen_col}${self.hourly_count + 1}),{cell.decimals})"
            )
        if cell.kind == "hourly":
            if cell.index >= self.hourly_count:
                raise ValueError(f"LookupCell hourly index {cell.index} out of range")
            return f"=ROUND({self.table_ref}!${self.chosen_col}${cell.index + 2},{cell.decimals})"
        if cell.index >= self.quarter_count:
            raise ValueError(f"LookupCell quarter index {cell.index} out of range")
        row = self.hourly_count + 2 + cell.index
        return f"=ROUND({self.table_ref}!${self.chosen_col}${row},{cell.decimals})"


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
    if isinstance(cell, InternalLink):
        address = xl_rowcol_to_cell(cell.row, cell.column)
        sheet.write_url(
            row,
            col,
            f"internal:{_sheet_ref(cell.sheet)}!{address}",
            styles.link(align=align, indent=indent),
            sanitize_text(cell.value),
        )
        return
    if isinstance(cell, TextCell):
        sheet.write_string(
            row, col, sanitize_text(cell.value), styles.text(align=align, indent=indent)
        )
        return
    if isinstance(cell, NumberCell):
        sheet.write_number(
            row,
            col,
            cell.value,
            styles.number(cell.decimals, align=align, indent=indent, signed=cell.signed),
        )
        return
    if isinstance(cell, LookupCell):
        raise TypeError("LookupCell is only supported in DocumentSheet")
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


def _doc_cell_value_and_format(cell: CellValue) -> tuple[Any, str]:
    if isinstance(cell, EmptyCell):
        return None, TEXT_FORMAT
    if isinstance(cell, TextCell):
        return sanitize_text(cell.value), TEXT_FORMAT
    if isinstance(cell, (NumberCell, LookupCell)):
        return cell.value, number_format(cell.decimals)
    if isinstance(cell, DayCell):
        if cell.value.year < EXCEL_EPOCH_YEAR:
            return cell.value.isoformat(), TEXT_FORMAT
        return cell.value, DATE_FORMAT
    if isinstance(cell, TimeCell):
        if isinstance(cell.value, datetime) and cell.value.year < EXCEL_EPOCH_YEAR:
            return cell.value.isoformat(sep=" ", timespec="minutes"), TEXT_FORMAT
        return cell.value, time_format(cell.utc_offset)
    if cell.value.year < EXCEL_EPOCH_YEAR:
        return cell.value.isoformat(sep=" ", timespec="minutes"), TEXT_FORMAT
    return cell.value, moment_format(cell.utc_offset)


def _write_doc_cell(
    sheet: Any,
    row: int,
    col: int,
    span: int,
    fmt: Any,
    value: Any,
    *,
    cell: CellValue | None = None,
    lookup: _LookupContext | None = None,
) -> None:
    if isinstance(cell, LookupCell):
        if lookup is None:
            raise ValueError("LookupCell requires DocumentSheet.controls")
        if span > 1:
            raise ValueError("LookupCell cannot span multiple columns")
        sheet.write_formula(row, col, lookup.formula(cell), fmt, cell.value)
        return
    if span > 1:
        if isinstance(value, str):
            sheet.merge_range(row, col, row, col + span - 1, "", fmt)
            sheet.write_string(row, col, value, fmt)
        else:
            sheet.merge_range(row, col, row, col + span - 1, value, fmt)
        return
    if value is None:
        sheet.write_blank(row, col, None, fmt)
    elif isinstance(value, str):
        sheet.write_string(row, col, value, fmt)
    elif isinstance(value, (int, float)):
        sheet.write_number(row, col, value, fmt)
    else:
        sheet.write_datetime(row, col, value, fmt)


def _write_doc_row(
    sheet: Any,
    row_idx: int,
    cells: Sequence[tuple[CellValue, int]],
    widths: Sequence[float],
    styles: StyleRegistry,
    *,
    dark: bool = False,
    bg: str = DOC_WHITE_BG,
    style: Any = None,
    height: int | None = None,
    lookup: _LookupContext | None = None,
) -> None:
    col = 0
    measured: list[tuple[str, float]] = []
    for cell, span in cells:
        value, num_format = _doc_cell_value_and_format(cell)
        fmt = (
            style
            if style is not None
            else (styles.doc_header(num_format) if dark else styles.doc_cell(num_format, bg=bg))
        )
        _write_doc_cell(sheet, row_idx, col, span, fmt, value, cell=cell, lookup=lookup)
        if isinstance(value, str):
            measured.append((value, sum(widths[col : col + span])))
        col += span
    sheet.set_row(row_idx, height if height is not None else document_row_height(measured))


def _document_widths(spec: DocumentSheet) -> list[float]:
    col_count = next(
        (block.column_count for section in spec.sections for block in section.blocks),
        1,
    )
    widths = document_base_widths(col_count, interactive=spec.controls is not None)
    for section in spec.sections:
        for block in section.blocks:
            if block.banner is not None:
                document_widen(widths, 0, col_count, block.banner)
            for row in block.rows:
                col = 0
                for cell, column in zip(row, block.columns, strict=True):
                    document_widen(widths, col, column.span, cell)
                    col += column.span
    return widths


def _write_lookup_table(
    wb: Any,
    table_name: str,
    sheet_name: str,
    controls: DocumentControls,
    choice_refs: Sequence[str],
    styles: StyleRegistry,
) -> _LookupContext:
    table = wb.add_worksheet(table_name)
    table.very_hidden()
    sheet_ref = _sheet_ref(sheet_name)
    text_fmt = styles.text()
    int_fmt = styles.number(0)
    num_fmt = styles.number(5)

    state_count = 1 << len(controls.controls)
    state_start_col = 3
    last_state_col = xl_col_to_name(state_start_col + state_count - 1)
    chosen_col_idx = state_start_col + state_count
    chosen_col = xl_col_to_name(chosen_col_idx)

    table.write_string(0, 0, "Choice", text_fmt)
    table.write_string(0, 1, "Index", text_fmt)
    table.write_string(0, 2, "Serial", text_fmt)
    for mask in range(state_count):
        table.write_string(0, state_start_col + mask, f"S{mask}", text_fmt)
    table.write_string(0, chosen_col_idx, "Chosen", text_fmt)

    choice_labels = [sanitize_text(label) for label, _, _ in controls.choices]
    for row_idx, (label, threshold, serial) in enumerate(controls.choices, start=1):
        table.write_string(row_idx, 0, sanitize_text(label), text_fmt)
        table.write_number(row_idx, 1, threshold, int_fmt)
        table.write_number(row_idx, 2, -1.0 if serial is None else serial, num_fmt)
    last_choice_excel = len(controls.choices) + 1

    picked_excel_rows: list[int] = []
    picked_start = len(controls.choices) + 2
    for idx, choice_ref in enumerate(choice_refs):
        row_idx = picked_start + idx
        table.write_string(row_idx, 0, f"P{idx + 1}", text_fmt)
        cell_ref = f"{sheet_ref}!{choice_ref}"
        serial_match = f"ABS(MOD({cell_ref},1)-$C$2:$C${last_choice_excel})<1/172800"
        text_match = f"EXACT($A$2:$A${last_choice_excel},{cell_ref})"
        # Match either exact label text or a pasted positive Excel time/datetime serial;
        # anything else resolves to #N/A so invalid input is visible rather than silently 0.
        formula = (
            f"=IF(ISERROR({cell_ref}),NA(),"
            f"IF(ISNUMBER({cell_ref}),"
            f"IF(AND({cell_ref}>0,MOD({cell_ref},1)>1/172800,"
            f"SUMPRODUCT(({serial_match})*1)=1),"
            f"SUMPRODUCT(({serial_match})*$B$2:$B${last_choice_excel}),NA()),"
            f"IF(SUMPRODUCT({text_match}*1)=1,"
            f"SUMPRODUCT({text_match}*$B$2:$B${last_choice_excel}),NA())))"
        )
        table.write_formula(row_idx, 1, formula, int_fmt, 0)
        picked_excel_rows.append(row_idx + 1)

    def chosen_formula(excel_row: int, hour_idx: int) -> str:
        bits = "+".join(
            f"IF($B${picked_row}>{hour_idx},{1 << bit},0)"
            for bit, picked_row in enumerate(picked_excel_rows)
        )
        return f"=INDEX($D${excel_row}:${last_state_col}${excel_row},1+{bits})"

    for hour_idx, states in enumerate(controls.hourly_states):
        row_idx = hour_idx + 1
        for mask, energy in enumerate(states):
            table.write_number(row_idx, state_start_col + mask, energy, num_fmt)
        table.write_formula(
            row_idx, chosen_col_idx, chosen_formula(row_idx + 1, hour_idx), num_fmt, states[0]
        )

    hourly_count = len(controls.hourly_states)
    for q_idx, (hour_idx, states) in enumerate(controls.quarter_states):
        row_idx = hourly_count + 1 + q_idx
        for mask, energy in enumerate(states):
            table.write_number(row_idx, state_start_col + mask, energy, num_fmt)
        table.write_formula(
            row_idx, chosen_col_idx, chosen_formula(row_idx + 1, hour_idx), num_fmt, states[0]
        )

    label_width = max(
        16.0,
        min(
            XLSXWRITER_MAX_WIDTH, float(max((len(label) for label in choice_labels), default=8) + 3)
        ),
    )
    table.set_column(0, 0, label_width)
    table.set_column(1, chosen_col_idx, 16.0)
    table.set_paper(_PAPER_A4)
    table.fit_to_pages(1, 0)
    return _LookupContext(
        table_ref=_sheet_ref(table_name),
        chosen_col=chosen_col,
        hourly_count=hourly_count,
        quarter_count=len(controls.quarter_states),
    )


def _write_doc_controls(
    wb: Any,
    sheet: Any,
    row_idx: int,
    sheet_name: str,
    controls: DocumentControls,
    widths: Sequence[float],
    styles: StyleRegistry,
    used_names: set[str],
) -> tuple[int, _LookupContext]:
    full = len(widths)
    if full < 2:
        raise ValueError("DocumentControls requires at least 2 columns")
    table_name = sanitize_sheet_name(controls.table_sheet_name, used_names)
    choice_col = full - 1
    choice_col_letter = xl_col_to_name(choice_col)
    choice_labels = [sanitize_text(label) for label, _, _ in controls.choices]
    inline_len = sum(len(label) for label in choice_labels) + max(0, len(choice_labels) - 1)
    validation_source: list[str] | str = (
        choice_labels
        if inline_len <= _MAX_INLINE_LIST_CHARS
        else f"={_sheet_ref(table_name)}!$A$2:$A${len(choice_labels) + 1}"
    )

    row_idx += 1
    _write_doc_row(
        sheet,
        row_idx,
        [(TextCell(controls.label_heading), full - 1), (TextCell(controls.choice_heading), 1)],
        widths,
        styles,
        dark=True,
    )
    row_idx += 1

    first_choice_row = row_idx
    choice_refs: list[str] = []
    label_width = sum(widths[:choice_col])
    picker_width = widths[choice_col]
    for control in controls.controls:
        label = sanitize_text(control.label)
        default = sanitize_text(control.default)
        label_fmt = styles.doc_heading()
        if choice_col > 1:
            sheet.merge_range(row_idx, 0, row_idx, choice_col - 1, "", label_fmt)
        sheet.write_string(row_idx, 0, label, label_fmt)
        sheet.write_string(row_idx, choice_col, default, styles.doc_choice())
        height = max(30, document_row_height([(label, label_width), (default, picker_width)]))
        sheet.set_row(row_idx, height)
        sheet.data_validation(
            row_idx,
            choice_col,
            row_idx,
            choice_col,
            {
                "validate": "list",
                "source": validation_source,
                "error_title": sanitize_text(controls.error_title),
                "error_message": sanitize_text(controls.error_message),
            },
        )
        choice_refs.append(f"${choice_col_letter}${row_idx + 1}")
        row_idx += 1

    _write_doc_row(
        sheet, row_idx, [(TextCell(controls.notice), full)], widths, styles, bg=DOC_NOTE_BG
    )
    row_idx += 1
    sheet.set_selection(first_choice_row, choice_col, first_choice_row, choice_col)
    lookup = _write_lookup_table(wb, table_name, sheet_name, controls, choice_refs, styles)
    return row_idx, lookup


def _write_document_block(
    sheet: Any,
    row_idx: int,
    block: DocumentBlock,
    block_idx: int,
    widths: Sequence[float],
    styles: StyleRegistry,
    *,
    lookup: _LookupContext | None = None,
) -> int:
    full = len(widths)
    if block.banner is not None:
        row_idx += 1
        _write_doc_row(sheet, row_idx, [(block.banner, full)], widths, styles, dark=True)
        row_idx += 1
    header_cells = [(TextCell(column.heading), column.span) for column in block.columns]
    _write_doc_row(sheet, row_idx, header_cells, widths, styles, dark=True)
    row_idx += 1
    for pos, row in enumerate(block.rows):
        tinted = (block_idx % 2 == 1) if block.banner is not None else (pos % 2 == 1)
        bg = DOC_TINT_BG if tinted else DOC_WHITE_BG
        row_cells = [(cell, column.span) for cell, column in zip(row, block.columns, strict=True)]
        _write_doc_row(sheet, row_idx, row_cells, widths, styles, bg=bg, lookup=lookup)
        row_idx += 1
    return row_idx


def _insert_document_mark(sheet: Any, row_idx: int) -> None:
    scale = _DOC_MARK_PX / MARK_PNG_PIXELS
    sheet.insert_image(
        row_idx,
        0,
        "pyracast-mark.png",
        {
            "image_data": BytesIO(mark_png()),
            "x_offset": 0,
            "y_offset": 1,
            "x_scale": scale,
            "y_scale": scale,
            "object_position": 2,
            "decorative": True,
        },
    )


def _write_document_sheet(
    wb: Any, spec: DocumentSheet, name: str, styles: StyleRegistry, used_names: set[str]
) -> None:
    sheet = wb.add_worksheet(name)
    widths = _document_widths(spec)
    full = len(widths)
    for col, width in enumerate(widths):
        sheet.set_column(col, col, width)

    row_idx = 0
    _write_doc_row(
        sheet,
        row_idx,
        [(TextCell(spec.title), full)],
        widths,
        styles,
        style=styles.doc_title(),
        height=document_title_height(spec.title),
    )
    row_idx += 1
    for subtitle in spec.subtitles:
        _write_doc_row(sheet, row_idx, [(TextCell(subtitle), full)], widths, styles)
        row_idx += 1

    if spec.controls is not None or spec.sections:
        _insert_document_mark(sheet, row_idx)

    lookup: _LookupContext | None = None
    if spec.controls is not None:
        row_idx, lookup = _write_doc_controls(
            wb, sheet, row_idx, name, spec.controls, widths, styles, used_names
        )

    def write_note(row: int, text: str) -> None:
        _write_doc_row(sheet, row, [(TextCell(text), full)], widths, styles, bg=DOC_NOTE_BG)

    for section in spec.sections:
        row_idx += 1
        _write_doc_row(
            sheet,
            row_idx,
            [(TextCell(section.heading), full)],
            widths,
            styles,
            style=styles.doc_heading(),
        )
        row_idx += 1
        if section.leading_note:
            write_note(row_idx, section.leading_note)
            row_idx += 1
        for block_idx, block in enumerate(section.blocks):
            row_idx = _write_document_block(
                sheet, row_idx, block, block_idx, widths, styles, lookup=lookup
            )
        for note in section.notes:
            write_note(row_idx, note)
            row_idx += 1

    sheet.hide_gridlines(2)
    sheet.hide_row_col_headers()
    sheet.set_zoom(100)
    sheet.set_paper(_PAPER_A4)
    sheet.fit_to_pages(1, 0)
    sheet.center_horizontally()
    sheet.print_area(0, 0, max(0, row_idx - 1), full - 1)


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
    properties: dict[str, Any] = {"author": "Pyracast", "title": workbook.title}
    if workbook.created is not None:
        properties["created"] = workbook.created
    wb.set_properties(properties)
    styles = StyleRegistry(wb)
    used_names: set[str] = set()
    try:
        for spec in workbook.sheets:
            name = sanitize_sheet_name(spec.name, used_names)
            if isinstance(spec, TableSheet):
                _write_table_sheet(wb, spec, name, styles)
            elif isinstance(spec, FactsSheet):
                _write_facts_sheet(wb, spec, name, styles)
            else:
                _write_document_sheet(wb, spec, name, styles, used_names)
    finally:
        wb.close()


def render(workbook: Workbook) -> bytes:
    output = BytesIO()
    render_to(workbook, output)
    return output.getvalue()
