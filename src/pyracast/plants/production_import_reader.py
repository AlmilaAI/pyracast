import csv
import re
import unicodedata
from collections.abc import Generator, Iterable, Iterator, Sequence
from contextlib import closing
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from io import BytesIO, StringIO
from math import isfinite
from typing import Any
from zipfile import BadZipFile, ZipFile
from zoneinfo import ZoneInfo

from openpyxl import load_workbook

MAX_PRODUCTION_IMPORT_BYTES = 7 * 1024 * 1024
MAX_IMPORT_ROWS = 100_000
MAX_IMPORT_COLUMNS = 64
MAX_CELL_CHARS = 512
MAX_XLSX_MEMBERS = 100
MAX_XLSX_UNCOMPRESSED_BYTES = 64 * 1024 * 1024
MAX_XLSX_COMPRESSION_RATIO = 100

HEADERS = {
    "start": "start",
    "başlang\u0131ç": "start",
    "starts_at": "start",
    "end": "end",
    "bitiş": "end",
    "ends_at": "end",
    "actual (mwh)": "MWh",
    "actual (kwh)": "kWh",
    "gerçekleşen (mwh)": "MWh",
    "gerçekleşen (kwh)": "kWh",
    "energy_kwh": "kWh",
    "energy_mwh": "MWh",
    "status": "quality",
    "durum": "quality",
    "quality": "quality",
    "kaynak": "source",
    "source": "source",
}
QUALITIES = {
    "normal": "valid",
    "valid": "valid",
    "outage": "outage",
    "kesinti": "outage",
    "production curtailed": "curtailed",
    "üretim k\u0131s\u0131ld\u0131": "curtailed",
    "k\u0131s\u0131ld\u0131": "curtailed",
    "curtailed": "curtailed",
    "invalid value": "invalid",
    "geçersiz değer": "invalid",
    "invalid": "invalid",
    "different statuses": "mixed",
    "farkl\u0131 durumlar": "mixed",
    "mixed": "mixed",
}

# The words our downloads write for a stored source.
SOURCES = {
    "uploaded file": "meter",
    "yüklenen dosya": "meter",
    "typed in": "operator",
    "elle girilen": "operator",
}


class FileRefusedError(ValueError):
    def __init__(self, code: str, mixed_days: Sequence[date] = ()) -> None:
        super().__init__(code)
        self.mixed_days = mixed_days


FileRefused = FileRefusedError


class RowRefusedError(ValueError):
    pass


type Cell = str | int | float


@dataclass(frozen=True, slots=True)
class Record:
    sheet: str
    number: int
    cells: tuple[Cell, ...]

    def text(self, index: int) -> str:
        return str(self.cells[index])


@dataclass(frozen=True, slots=True)
class Table:
    columns: tuple[str, ...]
    rows: list[Record]
    decimal_comma: bool


def formula_like(value: str) -> bool:
    for c in value:
        if c in "\t\r\n":
            return True
        if not c.isspace() and unicodedata.category(c) not in {"Cc", "Cf"}:
            return c in "=+-@\uff1d\uff0b\uff0d\uff20"
    return False


def unguarded(value: str) -> str:
    bare = value.lstrip("'")
    if (
        value.startswith("'")
        and formula_like(bare)
        and not re.fullmatch(r"[+-]?\d+(?:\.\d+)?", bare)
    ):
        return value[1:]
    return value


def number(cell: Cell, decimal_comma: bool) -> Decimal:
    decimal_comma = decimal_comma and isinstance(cell, str)
    value = str(cell).strip()
    if value.startswith("="):
        raise RowRefusedError("formula_cell")
    if decimal_comma and re.fullmatch(r"[+-]?[1-9]\d{0,2}(?:\.\d{3})+", value):
        raise RowRefusedError("unreadable_value")
    if decimal_comma and "," in value:
        if not re.fullmatch(r"[+-]?(?:\d+|\d{1,3}(?:\.\d{3})+),\d+", value):
            raise RowRefusedError("unreadable_value")
        value = value.replace(".", "").replace(",", ".")
    if not re.fullmatch(r"[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[Ee][+-]?\d{1,2})?", value):
        raise RowRefusedError("unreadable_value")
    parsed = Decimal(value)
    if not isfinite(parsed):
        raise RowRefusedError("unreadable_value")
    return parsed


def timestamp(value: str, zone: ZoneInfo) -> datetime:
    value = value.strip()
    if value.startswith("="):
        raise RowRefusedError("formula_cell")
    if value.endswith(("Z", "z")):
        raise RowRefusedError("timezone_mismatch")
    try:
        if dotted := re.fullmatch(
            r"(\d{1,2})\.(\d{1,2})\.(\d{4}) +(\d{1,2})(:\d\d.*)", value, re.ASCII
        ):
            day, month, year, hour, rest = dotted.groups()
            value = f"{year}-{month:>02}-{day:>02} {hour:>02}{rest}"
        if not re.match(r"\d{4}-\d\d-\d\d[ T]\d\d:\d\d", value):
            raise ValueError
        stamp = datetime.fromisoformat(value)
        if stamp.year < 1900 or stamp.year >= 9999:
            raise ValueError
    except ValueError as exc:
        raise RowRefusedError("unreadable_timestamp") from exc
    if stamp.tzinfo is not None:
        if stamp.astimezone(zone).utcoffset() != stamp.utcoffset():
            raise RowRefusedError("timezone_mismatch")
        return stamp.astimezone(UTC)
    local = stamp.replace(tzinfo=zone)
    if local.utcoffset() != local.replace(fold=1).utcoffset():
        raise RowRefusedError("ambiguous_local_time")
    return local.astimezone(UTC)


def _workbook_value(cell: Any) -> Any:
    # Our downloads tell a repeated or changing hour apart only by the offset in its number format.
    value = cell.value
    if isinstance(value, datetime) and (
        offset := re.search(r"\(UTC([+-]\d\d:\d\d)\)", cell.number_format)
    ):
        return datetime.fromisoformat(f"{value.isoformat()}{offset[1]}")
    return value


def _checked_rows(rows: Iterable[tuple[int, Iterable[Any]]], sheet: str) -> Iterator[Record]:
    for n, row in rows:
        if n > MAX_IMPORT_ROWS + 1:
            raise FileRefused("file_limits")
        cells: list[Cell] = []
        for cell in row:
            if isinstance(cell, datetime):
                rounded = (cell + timedelta(seconds=30)).replace(second=0, microsecond=0)
                if abs(rounded - cell) <= timedelta(seconds=1):
                    cell = rounded
            value = "" if cell is None else str(cell)
            if len(cells) >= MAX_IMPORT_COLUMNS or len(value) > MAX_CELL_CHARS or "\0" in value:
                raise FileRefused("file_limits")
            cells.append(cell if isinstance(cell, int | float) else value)
        while cells and not str(cells[-1]).strip():
            cells.pop()
        if cells:
            yield Record(sheet, n, tuple(cells))


def _csv_rows(text: str, delimiter: str) -> Iterator[tuple[int, list[str]]]:
    reader = csv.reader(StringIO(text, newline=""), delimiter=delimiter, strict=True)
    line = 1
    for row in reader:
        yield line, row
        line = reader.line_num + 1


def _workbook(data: bytes) -> Generator[Iterator[Record]]:
    with ZipFile(BytesIO(data)) as archive:
        entries = archive.infolist()
        if len(entries) > MAX_XLSX_MEMBERS or len(set(archive.namelist())) != len(entries):
            raise FileRefused("file_limits")
        remaining = MAX_XLSX_UNCOMPRESSED_BYTES
        for entry in entries:
            if entry.file_size > min(remaining, entry.compress_size * MAX_XLSX_COMPRESSION_RATIO):
                raise FileRefused("file_limits")
            with archive.open(entry) as stream:
                tail = b""
                while chunk := stream.read(65536):
                    remaining -= len(chunk)
                    block = tail + chunk.replace(b"\x00", b"")
                    if remaining < 0 or b"<!DOCTYPE" in block or b"<!ENTITY" in block:
                        raise FileRefused("file_limits")
                    tail = block[-16:]
    # Cached formula results would make formula cells indistinguishable from measurements.
    with closing(
        load_workbook(BytesIO(data), read_only=True, data_only=False, keep_links=False)
    ) as book:
        for sheet in book.worksheets:
            # Formatting can inflate the declared range, and some writers understate it.
            sheet.reset_dimensions()
            rows = ([_workbook_value(cell) for cell in row] for row in sheet.iter_rows())
            yield _checked_rows(enumerate(rows, 1), sheet.title)


def _combine(sheets: Iterable[Iterator[Record]], decimal_comma: bool) -> Table:
    columns: tuple[str, ...] = ()
    records: list[Record] = []
    for sheet in sheets:
        first = next(sheet, None)
        if first is None:
            continue
        header = tuple(str(c).strip() for c in first.cells)
        named = [i for i, name in enumerate(header) if name]
        unnamed = [i for i, name in enumerate(header) if not name]
        names = tuple(header[i] for i in named)
        normalized = tuple(c.casefold() for c in names)
        if len(set(normalized)) != len(names) or (
            columns and normalized != tuple(c.casefold() for c in columns)
        ):
            raise FileRefused("incompatible_columns")
        columns = columns or names
        for row in sheet:
            if len(records) >= MAX_IMPORT_ROWS:
                raise FileRefused("file_limits")
            if len(row.cells) > len(header) or any(
                str(row.cells[i]).strip() for i in unnamed if i < len(row.cells)
            ):
                raise FileRefused("incompatible_columns")
            cells = row.cells + ("",) * (len(header) - len(row.cells))
            if unnamed:
                cells = tuple(cells[i] for i in named)
            records.append(Record(row.sheet, row.number, cells))
    if not records:
        raise FileRefused("empty_file")
    return Table(columns, records, decimal_comma)


def read_file(data: bytes, file_format: str) -> Table:
    if not 0 < len(data) <= MAX_PRODUCTION_IMPORT_BYTES:
        raise FileRefused("file_limits")
    try:
        if file_format == "csv":
            text = data.decode("utf-8-sig")
            first = text.lstrip().partition("\n")[0]
            delimiter = ";" if first.count(";") > first.count(",") else ","
            return _combine([_checked_rows(_csv_rows(text, delimiter), "CSV")], delimiter == ";")
        with closing(_workbook(data)) as sheets:
            return _combine(sheets, decimal_comma=True)
    except FileRefused:
        raise
    except (
        csv.Error,
        ValueError,
        TypeError,
        KeyError,
        IndexError,
        OverflowError,
        BadZipFile,
        OSError,
        SyntaxError,
        RuntimeError,
    ) as exc:
        raise FileRefused("unreadable_file") from exc
