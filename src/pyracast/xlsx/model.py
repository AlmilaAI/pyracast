import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from enum import Enum
from math import isfinite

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
class NumberCell:
    value: float
    decimals: int = 0

    def __post_init__(self) -> None:
        if not 0 <= self.decimals <= 5:
            raise ValueError(f"decimals must be in 0..5, got {self.decimals}")
        if not isfinite(self.value):
            raise ValueError("NumberCell requires a finite number")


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


type CellValue = TextCell | NumberCell | DayCell | TimeCell | MomentCell | EmptyCell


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


def number(value: int | float | Decimal | None, *, decimals: int = 0) -> NumberCell | EmptyCell:
    if value is None or isinstance(value, bool):
        return EMPTY
    numeric = float(value)
    if not isfinite(numeric):
        return EMPTY
    # Adding zero turns -0.0 into 0.0; Excel would show a minus sign.
    return NumberCell(numeric + 0.0, decimals)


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


@dataclass(frozen=True, slots=True)
class DocumentSheet:
    name: str
    title: str
    subtitles: tuple[str, ...]
    sections: tuple[DocumentSection, ...]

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
