import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from enum import Enum
from math import isfinite
from typing import Literal

XLSX_MIME = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"

MAX_CELL_CHARS = 32_767
MAX_SHEET_NAME = 31
EXCEL_EPOCH_YEAR = 1900

_INVALID_XML_CHARS = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff\ufffe\uffff]")
_INVALID_SHEET_CHARS = re.compile(r"[\\/?*\[\]:]")
_VALID_UTC_OFFSET = re.compile(r"^UTC[+-]\d\d:\d\d$")


class ColumnKind(Enum):
    TEXT = "text"
    NUMBER = "number"
    DAY = "day"
    TIME = "time"
    MOMENT = "moment"


@dataclass(frozen=True, slots=True)
class EmptyCell:
    pass


EMPTY = EmptyCell()


@dataclass(frozen=True, slots=True)
class TextCell:
    value: str


@dataclass(frozen=True, slots=True)
class InternalLink(TextCell):
    sheet: str
    row: int
    column: int

    def __post_init__(self) -> None:
        if self.sheet != sanitize_sheet_name(self.sheet, set()):
            raise ValueError("Expected a generated worksheet name")
        if not (0 <= self.row < 1048576 and 0 <= self.column < 16384):
            raise ValueError("Destination outside the worksheet")


@dataclass(frozen=True, slots=True)
class NumberCell:
    value: float
    decimals: int = 0
    signed: bool = False

    def __post_init__(self) -> None:
        if not 0 <= self.decimals <= 5:
            raise ValueError(f"decimals must be in 0..5, got {self.decimals}")
        if not isfinite(self.value):
            raise ValueError("NumberCell requires a finite number")


@dataclass(frozen=True, slots=True)
class LookupCell:
    """Numeric cell whose formula reads a DocumentSheet's return-hour table, with stored result."""

    kind: Literal["total", "hourly", "quarter"]
    index: int
    value: float
    decimals: int = 0

    def __post_init__(self) -> None:
        if self.index < 0:
            raise ValueError(f"index must be >= 0, got {self.index}")
        if not 0 <= self.decimals <= 5:
            raise ValueError(f"decimals must be in 0..5, got {self.decimals}")
        if not isfinite(self.value):
            raise ValueError("LookupCell requires a finite number")


@dataclass(frozen=True, slots=True)
class DayCell:
    value: date


@dataclass(frozen=True, slots=True)
class TimeCell:
    value: datetime | time
    utc_offset: str | None = None

    def __post_init__(self) -> None:
        if self.utc_offset is not None and not _VALID_UTC_OFFSET.fullmatch(self.utc_offset):
            raise ValueError(f"Invalid UTC offset label: {self.utc_offset!r}")


@dataclass(frozen=True, slots=True)
class MomentCell:
    value: datetime
    utc_offset: str | None = None

    def __post_init__(self) -> None:
        if self.utc_offset is not None and not _VALID_UTC_OFFSET.fullmatch(self.utc_offset):
            raise ValueError(f"Invalid UTC offset label: {self.utc_offset!r}")


type CellValue = TextCell | NumberCell | LookupCell | DayCell | TimeCell | MomentCell | EmptyCell


def sanitize_text(value: str) -> str:
    cleaned = _INVALID_XML_CHARS.sub("", value)
    if len(cleaned) > MAX_CELL_CHARS:
        return cleaned[: MAX_CELL_CHARS - 1] + "\u2026"
    return cleaned


def sanitize_sheet_name(name: str, used: set[str]) -> str:
    cleaned = _INVALID_SHEET_CHARS.sub(" ", name).strip(" '")
    base = cleaned[:MAX_SHEET_NAME].strip(" '") or "Sheet"
    candidate = base
    suffix_index = 2
    while candidate.casefold() in used:
        suffix = f" ({suffix_index})"
        candidate = base[: MAX_SHEET_NAME - len(suffix)].rstrip(" '") + suffix
        suffix_index += 1
    used.add(candidate.casefold())
    return candidate


def _format_utc_offset(offset: timedelta) -> str:
    total_minutes = int(offset.total_seconds() // 60)
    sign = "+" if total_minutes >= 0 else "-"
    hours, minutes = divmod(abs(total_minutes), 60)
    return f"UTC{sign}{hours:02d}:{minutes:02d}"


def _utc_offset_if_needed(value: datetime, *, show_offset: bool) -> str | None:
    offset = value.utcoffset()
    if offset is None:
        return None
    ambiguous = offset != value.replace(fold=1 - value.fold).utcoffset()
    return _format_utc_offset(offset) if (show_offset or ambiguous) else None


def _pre_epoch_text(value: datetime, *, show_offset: bool) -> TextCell:
    offset = value.utcoffset()
    ambiguous = offset is not None and offset != value.replace(fold=1 - value.fold).utcoffset()
    shown = value if (show_offset or ambiguous) else value.replace(tzinfo=None)
    return TextCell(shown.isoformat())


def text(value: str | None) -> TextCell | EmptyCell:
    if value is None:
        return EMPTY
    return TextCell(value)


def number(
    value: int | float | Decimal | None, *, decimals: int = 0, signed: bool = False
) -> NumberCell | EmptyCell:
    if value is None or isinstance(value, bool):
        return EMPTY
    numeric = float(value)
    if not isfinite(numeric):
        return EMPTY
    # Adding zero turns -0.0 into 0.0; Excel would show a minus sign.
    return NumberCell(numeric + 0.0, decimals, signed)


def integer(value: int | None) -> NumberCell | EmptyCell:
    return number(value, decimals=0)


def day(value: date | None) -> DayCell | TextCell | EmptyCell:
    if value is None:
        return EMPTY
    target = value.date() if isinstance(value, datetime) else value
    if target.year < EXCEL_EPOCH_YEAR:
        return TextCell(target.isoformat())
    return DayCell(target)


def clock_time(
    value: datetime | time | None, *, show_offset: bool = False
) -> TimeCell | TextCell | EmptyCell:
    if value is None:
        return EMPTY
    if isinstance(value, datetime):
        if value.year < EXCEL_EPOCH_YEAR:
            return _pre_epoch_text(value, show_offset=show_offset)
        offset = _utc_offset_if_needed(value, show_offset=show_offset)
        return TimeCell(value.replace(tzinfo=None), utc_offset=offset)
    return TimeCell(value)


def moment(
    value: datetime | None, *, show_offset: bool = False
) -> MomentCell | TextCell | EmptyCell:
    if value is None:
        return EMPTY
    if value.year < EXCEL_EPOCH_YEAR:
        return _pre_epoch_text(value, show_offset=show_offset)
    offset = _utc_offset_if_needed(value, show_offset=show_offset)
    return MomentCell(value.replace(tzinfo=None), utc_offset=offset)


@dataclass(frozen=True, slots=True)
class Column:
    title: str
    kind: ColumnKind
    unit: str | None = None
    decimals: int = 0

    def __post_init__(self) -> None:
        if not 0 <= self.decimals <= 5:
            raise ValueError(f"decimals must be in 0..5, got {self.decimals}")

    @property
    def heading(self) -> str:
        return f"{self.title} ({self.unit})" if self.unit else self.title


@dataclass(frozen=True, slots=True)
class FactRow:
    label: str
    value: CellValue


@dataclass(frozen=True, slots=True)
class TableBlock:
    columns: tuple[Column, ...]
    rows: Iterable[Sequence[CellValue]]
    title: str | None = None


@dataclass(frozen=True, slots=True)
class TableSheet:
    name: str
    columns: tuple[Column, ...]
    rows: Iterable[Sequence[CellValue]]
    freeze_columns: int = 0
    auto_filter: bool = False


@dataclass(frozen=True, slots=True)
class FactsSheet:
    name: str
    header: tuple[str, str]
    facts: tuple[FactRow, ...]
    tables: tuple[TableBlock, ...] = ()


@dataclass(frozen=True, slots=True)
class DocumentColumn:
    heading: str
    span: int = 1

    def __post_init__(self) -> None:
        if self.span < 1:
            raise ValueError(f"span must be >= 1, got {self.span}")


@dataclass(frozen=True, slots=True)
class DocumentBlock:
    columns: tuple[DocumentColumn, ...]
    rows: tuple[tuple[CellValue, ...], ...]
    banner: CellValue | None = None

    def __post_init__(self) -> None:
        if not self.columns:
            raise ValueError("DocumentBlock requires at least one column")
        expected = len(self.columns)
        for row in self.rows:
            if len(row) != expected:
                raise ValueError(f"Row has {len(row)} cells, expected {expected}")

    @property
    def column_count(self) -> int:
        return sum(column.span for column in self.columns)


@dataclass(frozen=True, slots=True)
class DocumentSection:
    heading: str
    blocks: tuple[DocumentBlock, ...]
    notes: tuple[str, ...] = ()
    leading_note: str = ""


@dataclass(frozen=True, slots=True)
class ChoiceControl:
    label: str
    default: str


@dataclass(frozen=True, slots=True)
class DocumentControls:
    """Return-hour pickers above a DocumentSheet and the precomputed state table behind them.

    `hourly_states[h]` holds 2^k unrounded values in display units for daylight hour `h`
    (bit j = 1 while control j's outage is still running). `quarter_states[q]` holds
    `(hour_index, values)` for each listed quarter-hour.
    """

    label_heading: str
    choice_heading: str
    notice: str
    error_title: str
    error_message: str
    table_sheet_name: str
    controls: tuple[ChoiceControl, ...]
    choices: tuple[tuple[str, int, float | None], ...]
    hourly_states: tuple[tuple[float, ...], ...]
    quarter_states: tuple[tuple[int, tuple[float, ...]], ...] = ()

    def __post_init__(self) -> None:
        if not 1 <= len(self.controls) <= 3:
            raise ValueError("DocumentControls requires 1..3 controls")
        if not self.choices:
            raise ValueError("DocumentControls requires at least one choice")
        for _, threshold, serial in self.choices:
            if threshold < 0:
                raise ValueError("DocumentControls choice threshold must be >= 0")
            if serial is not None and (not isfinite(serial) or not 0.0 < serial < 1.0):
                raise ValueError("DocumentControls choice serial must be in (0, 1)")
        if not self.hourly_states:
            raise ValueError("DocumentControls requires at least one hourly state row")
        expected = 1 << len(self.controls)
        for row in self.hourly_states:
            if len(row) != expected or not all(isfinite(v) for v in row):
                raise ValueError("Invalid hourly_states row")
        for hour_index, row in self.quarter_states:
            if (
                not 0 <= hour_index < len(self.hourly_states)
                or len(row) != expected
                or not all(isfinite(v) for v in row)
            ):
                raise ValueError("Invalid quarter_states row")


@dataclass(frozen=True, slots=True)
class DocumentSheet:
    name: str
    title: str
    subtitles: tuple[str, ...]
    sections: tuple[DocumentSection, ...]
    controls: DocumentControls | None = None

    def __post_init__(self) -> None:
        counts = {block.column_count for section in self.sections for block in section.blocks}
        if len(counts) > 1:
            raise ValueError(f"Inconsistent DocumentBlock column counts: {sorted(counts)}")


type Sheet = TableSheet | FactsSheet | DocumentSheet


@dataclass(frozen=True, slots=True)
class Workbook:
    sheets: tuple[Sheet, ...]
    title: str = ""
    constant_memory: bool = True
    created: datetime | None = None
