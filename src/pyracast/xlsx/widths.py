from datetime import datetime

from pyracast.xlsx.model import (
    EXCEL_EPOCH_YEAR,
    CellValue,
    DayCell,
    EmptyCell,
    NumberCell,
    TextCell,
    TimeCell,
    sanitize_text,
)

MIN_WIDTH = 8.0
MAX_WIDTH = 40.0
# XlsxWriter adds ~0.71 character units of XML padding to set_column widths >= 1.
XLSXWRITER_MAX_WIDTH = 39.28

# Worst-case localized dd mmm yyyy (e.g. "28 Sept 2026" = 12 chars) plus substitute-font margin.
_DAY_SHOWN = 13
_TIME_SHOWN = 5
_MOMENT_SHOWN = 19
_OFFSET_EXTRA = 12  # " (UTC+02:00)"
_NUMERIC_CUSHION = 3
_TEXT_CUSHION = 3
_HEADER_CUSHION = 3


def text_display_width(value: str, *, cushion: int = _TEXT_CUSHION) -> float:
    cleaned = sanitize_text(value)
    if not cleaned:
        return 0.0
    longest = max((len(line) for line in cleaned.splitlines()), default=0)
    return float(longest + cushion)


def header_display_width(heading: str) -> float:
    return text_display_width(heading, cushion=_HEADER_CUSHION)


def cell_display_width(cell: CellValue) -> float:
    if isinstance(cell, EmptyCell):
        return 0.0
    if isinstance(cell, TextCell):
        return text_display_width(cell.value)
    if isinstance(cell, NumberCell):
        formatted = f"{cell.value:,.{cell.decimals}f}"
        return float(len(formatted) + _NUMERIC_CUSHION)
    if isinstance(cell, DayCell):
        if cell.value.year < EXCEL_EPOCH_YEAR:
            return text_display_width(cell.value.isoformat())
        return float(_DAY_SHOWN + _NUMERIC_CUSHION)
    if isinstance(cell, TimeCell):
        if isinstance(cell.value, datetime) and cell.value.year < EXCEL_EPOCH_YEAR:
            return text_display_width(cell.value.isoformat(sep=" ", timespec="minutes"))
        extra = _OFFSET_EXTRA if cell.utc_offset else 0
        return float(_TIME_SHOWN + extra + _NUMERIC_CUSHION)
    if cell.value.year < EXCEL_EPOCH_YEAR:
        return text_display_width(cell.value.isoformat(sep=" ", timespec="minutes"))
    extra = _OFFSET_EXTRA if cell.utc_offset else 0
    return float(_MOMENT_SHOWN + extra + _NUMERIC_CUSHION)


class WidthTracker:
    """Tracks the required display width for each column in O(columns) memory."""

    def __init__(self, column_count: int = 0) -> None:
        self._widths: list[float] = [0.0] * column_count

    def _ensure(self, col: int) -> None:
        if col >= len(self._widths):
            self._widths.extend([0.0] * (col + 1 - len(self._widths)))

    def note_width(self, col: int, width: float) -> None:
        self._ensure(col)
        if width > self._widths[col]:
            self._widths[col] = width

    def note_header(self, col: int, heading: str) -> None:
        self.note_width(col, header_display_width(heading))

    def note_label(self, col: int, label: str) -> None:
        self.note_width(col, text_display_width(label, cushion=_HEADER_CUSHION))

    def note_cell(self, col: int, cell: CellValue) -> None:
        self.note_width(col, cell_display_width(cell))

    def xlsxwriter_widths(self) -> list[float]:
        return [min(XLSXWRITER_MAX_WIDTH, max(MIN_WIDTH, width)) for width in self._widths]
