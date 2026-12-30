import math
from collections.abc import Callable, Sequence
from datetime import datetime

from pyracast.xlsx.model import (
    EXCEL_EPOCH_YEAR,
    CellValue,
    DayCell,
    EmptyCell,
    LookupCell,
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

_DOC_LINE_POINTS = 15
_DOC_TITLE_CHARACTERS = 24
_DOC_TITLE_LINE_POINTS = 19


def _max_part_len(value: str, *, words: bool = False) -> int:
    parts = value.split() if words else value.splitlines()
    return max((len(part) for part in parts), default=0)


def shown_length(cell: CellValue) -> int:
    if isinstance(cell, EmptyCell):
        return 0
    if isinstance(cell, TextCell):
        return _max_part_len(sanitize_text(cell.value))
    if isinstance(cell, (NumberCell, LookupCell)):
        sign = isinstance(cell, NumberCell) and cell.signed and cell.value > 0
        return len(f"{cell.value:,.{cell.decimals}f}") + int(sign)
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


def _quarters(character: str) -> int:
    if character in "MWmw@":
        return 6
    return 5 if character.isupper() else 4


def _measured_line_count(line: str, room: int, width: Callable[[str], int]) -> int:
    lines, used = 1, 0
    for word in line.strip(" ").split(" "):
        size = sum(map(width, word))
        gap = width(" ") if used else 0
        if used + gap + size <= room:
            used += gap + size
        elif size <= room:
            lines, used = lines + 1, size
        else:
            if used:
                lines, used = lines + 1, 0
            for character in word:
                if used and used + width(character) > room:
                    lines, used = lines + 1, 0
                used += width(character)
    return lines


def _measured_lines(text: str, room: int, width: Callable[[str], int]) -> int:
    return sum(_measured_line_count(line, room, width) for line in text.split("\n"))


def document_base_widths(column_count: int, *, interactive: bool = False) -> list[float]:
    if column_count == 3:
        return [11.0, 11.0, 20.0]
    if column_count == 4:
        return [9.0, 9.0, 11.0, 13.0] if interactive else [11.0, 11.0, 10.0, 10.0]
    per_col = min(XLSXWRITER_MAX_WIDTH, max(MIN_WIDTH, round(42.0 / max(1, column_count))))
    return [float(per_col)] * max(1, column_count)


def document_widen(widths: list[float], col: int, span: int, cell: CellValue) -> None:
    if isinstance(cell, (EmptyCell, TextCell)):
        return
    shown = shown_length(cell)
    if span == 1:
        if shown > widths[col]:
            widths[col] = min(XLSXWRITER_MAX_WIDTH, max(widths[col], cell_display_width(cell)))
        return
    current = sum(widths[col : col + span])
    if shown > current:
        needed = cell_display_width(cell) - current
        extra = needed / span
        for i in range(col, col + span):
            widths[i] = min(XLSXWRITER_MAX_WIDTH, widths[i] + extra)


def document_title_height(title: str) -> int:
    lines = _measured_lines(sanitize_text(title), _DOC_TITLE_CHARACTERS * 4, _quarters)
    return min(MAX_ROW_HEIGHT, lines * _DOC_TITLE_LINE_POINTS + 4)


def document_row_height(entries: Sequence[tuple[str, float]]) -> int:
    lines = max(
        (
            _measured_lines(sanitize_text(text), max(1, int(room) - 2), len)
            for text, room in entries
        ),
        default=1,
    )
    return min(MAX_ROW_HEIGHT, lines * _DOC_LINE_POINTS + 10)
