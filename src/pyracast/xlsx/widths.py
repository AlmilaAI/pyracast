import math
from collections.abc import Sequence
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
# XlsxWriter adds ~0.71 XML padding to set_column widths >= 1, so 39.28 writes width="40".
XLSXWRITER_MAX_WIDTH = 39.28
HEADER_WRAP = 20
MAX_ROW_HEIGHT = 409
LANDSCAPE_WIDTH = 78.0

# Worst-case localized short month ("28 Sept 2026") and UTC offset suffix (" (UTC+02:00)").
_DAY_SHOWN = len("28 Sept 2026")
_TIME_SHOWN = len("23:45")
_MOMENT_SHOWN = len("28 Sept 2026 23:45")
_OFFSET_EXTRA = len(" (UTC+02:00)")


def _max_part_len(value: str, *, words: bool = False) -> int:
    parts = value.split() if words else value.splitlines()
    return max((len(part) for part in parts), default=0)


def shown_length(cell: CellValue) -> int:
    if isinstance(cell, EmptyCell):
        return 0
    if isinstance(cell, TextCell):
        return _max_part_len(sanitize_text(cell.value))
    if isinstance(cell, NumberCell):
        return len(f"{cell.value:,.{cell.decimals}f}")
    if isinstance(cell, DayCell):
        return len(cell.value.isoformat()) if cell.value.year < EXCEL_EPOCH_YEAR else _DAY_SHOWN
    if isinstance(cell, TimeCell):
        if isinstance(cell.value, datetime) and cell.value.year < EXCEL_EPOCH_YEAR:
            return len(cell.value.isoformat(sep=" ", timespec="minutes"))
        return _TIME_SHOWN + (_OFFSET_EXTRA if cell.utc_offset else 0)
    if cell.value.year < EXCEL_EPOCH_YEAR:
        return len(cell.value.isoformat(sep=" ", timespec="minutes"))
    return _MOMENT_SHOWN + (_OFFSET_EXTRA if cell.utc_offset else 0)


def header_display_width(heading: str, *, indent: int = 0) -> float:
    cleaned = sanitize_text(heading)
    header_chars = min(len(cleaned), max(HEADER_WRAP, _max_part_len(cleaned, words=True)))
    return float(math.ceil(header_chars * 1.15) + 2 + (2 if indent else 0))


def cell_display_width(cell: CellValue, *, indent: int = 0) -> float:
    shown = shown_length(cell)
    if not shown:
        return 0.0
    return float(math.ceil(shown * 1.12) + 2 + (2 if indent else 0))


def wrapped_lines(text: str, width: float) -> int:
    usable = max(1, int(width) - 2)
    lines = 0
    for paragraph in text.split("\n"):
        col = 0
        count = 1
        for word in paragraph.split():
            if col == 0:
                col = len(word)
            elif col + 1 + len(word) <= usable:
                col += 1 + len(word)
            else:
                count += 1
                col = len(word)
            if col > usable:
                extra = math.ceil((col - usable) / usable)
                count += extra
                col -= extra * usable
        lines += count
    return max(1, lines)


def header_height(headings: Sequence[str], indents: Sequence[int]) -> int:
    lines = max(
        (
            wrapped_lines(
                sanitize_text(heading),
                min(MAX_WIDTH, max(MIN_WIDTH, header_display_width(heading, indent=indent))),
            )
            for heading, indent in zip(headings, indents, strict=True)
        ),
        default=1,
    )
    return min(MAX_ROW_HEIGHT, max(24, lines * 16 + 8))


class WidthTracker:
    def __init__(self, column_count: int = 0) -> None:
        self._widths: list[float] = [0.0] * column_count

    def _ensure(self, col: int) -> None:
        if col >= len(self._widths):
            self._widths.extend([0.0] * (col + 1 - len(self._widths)))

    def note_width(self, col: int, width: float) -> None:
        self._ensure(col)
        if width > self._widths[col]:
            self._widths[col] = width

    def note_header(self, col: int, heading: str, *, indent: int = 0) -> None:
        self.note_width(col, header_display_width(heading, indent=indent))

    def note_cell(self, col: int, cell: CellValue, *, indent: int = 0) -> None:
        self.note_width(col, cell_display_width(cell, indent=indent))

    def xlsxwriter_widths(self) -> list[float]:
        return [min(XLSXWRITER_MAX_WIDTH, max(MIN_WIDTH, width)) for width in self._widths]

    def total_width(self) -> float:
        return sum(self.xlsxwriter_widths())
