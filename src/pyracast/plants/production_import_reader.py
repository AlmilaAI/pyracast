import csv
import re
import unicodedata
import zlib
from codecs import BOM_UTF16_BE, BOM_UTF16_LE
from collections.abc import Generator, Iterable, Iterator, Sequence
from contextlib import closing
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from io import BytesIO, StringIO
from itertools import chain, islice
from math import isfinite
from typing import Any
from zipfile import BadZipFile, ZipFile
from zoneinfo import ZoneInfo

from openpyxl import load_workbook

from pyracast.plants.production_import_review import RefusalCode

MAX_PRODUCTION_IMPORT_BYTES = 7 * 1024 * 1024
MAX_IMPORT_ROWS = 100_000
MAX_IMPORT_COLUMNS = 64
MAX_CELL_CHARS = 512
MAX_XLSX_MEMBERS = 100
MAX_XLSX_UNCOMPRESSED_BYTES = 64 * 1024 * 1024
MAX_XLSX_COMPRESSION_RATIO = 100
CSV_SEPARATORS = (",", ";", "\t")
# How far a CSV is read under a separator to see whether it fits.
SEPARATOR_PROBE_ROWS = 20
# About what Excel itself allows; each one costs the reader a kilobyte of memory.
MAX_XLSX_CELL_STYLES = 65_536

# Headings and words are compared as `plain` text.
HEADERS = {
    "start": "start",
    "baslangic": "start",
    "starts at": "start",
    "end": "end",
    "bitis": "end",
    "ends at": "end",
    "actual (mwh)": "MWh",
    "actual (kwh)": "kWh",
    "gerceklesen (mwh)": "MWh",
    "gerceklesen (kwh)": "kWh",
    "energy kwh": "kWh",
    "energy mwh": "MWh",
    "status": "quality",
    "durum": "quality",
    "quality": "quality",
    "kaynak": "source",
    "source": "source",
}
QUALITIES = {
    "normal": "valid",
    "valid": "valid",
    "good": "valid",
    "ok": "valid",
    "outage": "outage",
    "kesinti": "outage",
    "production curtailed": "curtailed",
    "uretim kisildi": "curtailed",
    "kisildi": "curtailed",
    "curtailed": "curtailed",
    "invalid value": "invalid",
    "gecersiz deger": "invalid",
    "invalid": "invalid",
    "bad": "invalid",
    "different statuses": "mixed",
    "farkli durumlar": "mixed",
    "mixed": "mixed",
}

# The words our downloads write for a stored source.
SOURCES = {
    "uploaded file": "meter",
    "yuklenen dosya": "meter",
    "typed in": "operator",
    "elle girilen": "operator",
}

_DECIMAL_COMMA = re.compile(r"[+-]?(?:\d+,\d+|\d{1,3}(?:\.\d{3})+,\d+|[1-9]\d{0,2}(?:\.\d{3}){2,})")
_DECIMAL_POINT = re.compile(
    r"[+-]?(?:(?:\d+\.\d*|\.\d+)(?:[Ee][+-]?\d{1,2})?"
    r"|\d{1,3}(?:,\d{3})+\.\d+|[1-9]\d{0,2}(?:,\d{3}){2,})"
)
# 1,234 or 1.234: a thousand or a little over one.
_UNCLEAR_SEPARATOR = re.compile(r"[+-]?[1-9]\d{0,2}[.,]\d{3}")
# A date with or without its clock time, and nothing else in the cell.
_DATE_CELL = re.compile(
    r"(?:\d{4}-\d{1,2}-\d{1,2}|\d{1,2}\.\d{1,2}\.\d{4})(?:[ T][\d:.+ -]*Z?)?", re.ASCII
)
_CELL_STYLE = re.compile(rb"<(?:\w+:)?xf[\s/>]")


class FileRefusedError(ValueError):
    def __init__(self, code: RefusalCode, mixed_days: Sequence[date] = ()) -> None:
        super().__init__(code)
        self.code = code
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

    def is_title(self) -> bool:
        """A file needs a time and a value, so a line with one filled cell is a title."""
        return sum(bool(str(cell).strip()) for cell in self.cells) < 2

    def is_dated(self) -> bool:
        return any(_DATE_CELL.fullmatch(str(cell).strip()) for cell in self.cells)


@dataclass(frozen=True, slots=True)
class Table:
    columns: tuple[str, ...]
    rows: list[Record]
    # The decimal mark our own downloads have in a file of this kind; None if either is possible.
    download_decimal_comma: bool | None

    def numbers(self, index: int) -> list[Decimal | str]:
        """The number in each cell of a column, or the reason it cannot be read."""
        decimal_comma = self.decimal_comma(index)
        found: list[Decimal | str] = []
        for record in self.rows:
            try:
                found.append(number(record.cells[index], decimal_comma))
            except RowRefusedError as exc:
                found.append(str(exc))
        return found

    def decimal_comma(self, index: int) -> bool | None:
        """What the clear cells of a column prove about its unclear ones, if they agree."""
        cells = (record.cells[index] for record in self.rows)
        proofs = {_shows_decimal_comma(c.strip()) for c in cells if isinstance(c, str)} - {None}
        if not proofs and self._is_download():
            return self.download_decimal_comma
        return proofs.pop() if len(proofs) == 1 else None

    def _is_download(self) -> bool:
        return {"start", "end", "quality", "source"} <= {
            HEADERS.get(plain(c)) for c in self.columns
        }

    def holds_formulas(self, index: int) -> bool:
        written = [text for r in self.rows if (text := r.text(index).strip())]
        return 2 * sum(text.startswith("=") for text in written) > len(written)


def plain(text: str) -> str:
    """Lower case without accents, underscores and line breaks."""
    decomposed = unicodedata.normalize("NFKD", " ".join(text.casefold().replace("_", " ").split()))
    return "".join(c for c in decomposed if not unicodedata.combining(c)).replace("\u0131", "i")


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


def _shows_decimal_comma(value: str) -> bool | None:
    """Whether a number written as text has a decimal comma; None if it does not tell."""
    if _UNCLEAR_SEPARATOR.fullmatch(value):
        return None
    if _DECIMAL_COMMA.fullmatch(value):
        return True
    return False if _DECIMAL_POINT.fullmatch(value) else None


def number(cell: Cell, decimal_comma: bool | None) -> Decimal:
    """Read one cell; `decimal_comma` settles a cell such as 1,234 that does not tell itself."""
    value = str(cell).strip()
    if value.startswith("="):
        raise RowRefusedError("formula_cell")
    if isinstance(cell, str):
        unclear = _UNCLEAR_SEPARATOR.fullmatch(value)
        comma = decimal_comma if unclear else _shows_decimal_comma(value)
        if unclear and comma is None:
            raise RowRefusedError("unreadable_value")
        if comma is not None:
            value = value.replace("." if comma else ",", "").replace(",", ".")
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
            if len(cells) >= MAX_IMPORT_COLUMNS or len(value) > MAX_CELL_CHARS:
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
        styles = 0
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
                    if entry.filename == "xl/styles.xml":
                        styles += len(_CELL_STYLE.findall(block)) - len(_CELL_STYLE.findall(tail))
                        if styles > MAX_XLSX_CELL_STYLES:
                            raise FileRefused("file_limits")
                    tail = block[-16:]
    # Cached formula results would make formula cells indistinguishable from measurements.
    with closing(
        load_workbook(BytesIO(data), read_only=True, data_only=False, keep_links=False)
    ) as book:
        for sheet in book.worksheets:
            if sheet.sheet_state != "visible":
                continue
            # Formatting can inflate the declared range, and some writers understate it.
            sheet.reset_dimensions()
            rows = ([_workbook_value(cell) for cell in row] for row in sheet.iter_rows())
            yield _checked_rows(enumerate(rows, 1), sheet.title)


def _headings(sheet: Iterator[Record]) -> Record | None:
    """Pass over the title lines of a sheet up to its headings."""
    return next((row for row in sheet if not row.is_title()), None)


def _combine(sheets: Iterable[Iterator[Record]], download_decimal_comma: bool | None) -> Table:
    columns: tuple[str, ...] = ()
    records: list[Record] = []
    blank = True
    for sheet in sheets:
        if (first := next(sheet, None)) is None:
            continue
        blank = False
        headings = _headings(chain([first], sheet))
        if headings is None:
            continue
        if headings is not first and headings.is_dated():
            raise FileRefused("column_without_heading")
        header = tuple(str(c).strip() for c in headings.cells)
        named = [i for i, name in enumerate(header) if name]
        unnamed = [i for i, name in enumerate(header) if not name]
        names = tuple(header[i] for i in named)
        normalized = tuple(c.casefold() for c in names)
        if columns and normalized != tuple(c.casefold() for c in columns):
            raise FileRefused("sheets_differ")
        if len(set(normalized)) != len(names):
            raise FileRefused("repeated_heading")
        columns = columns or names
        for row in sheet:
            if len(records) >= MAX_IMPORT_ROWS:
                raise FileRefused("file_limits")
            if len(row.cells) > len(header) or any(
                str(row.cells[i]).strip() for i in unnamed if i < len(row.cells)
            ):
                raise FileRefused("column_without_heading")
            cells = row.cells + ("",) * (len(header) - len(row.cells))
            if unnamed:
                cells = tuple(cells[i] for i in named)
            records.append(Record(row.sheet, row.number, cells))
    if not records:
        raise FileRefused("empty_file" if columns or blank else "no_production_column")
    return Table(columns, records, download_decimal_comma)


def _decoded(data: bytes) -> str:
    if data.startswith((BOM_UTF16_LE, BOM_UTF16_BE)):
        return data.decode("utf-16")
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError:
        # Excel saves "CSV" in the code page of its Windows, Turkish for our plants.
        return data.decode("cp1254")


def _csv_text(data: bytes) -> str:
    text = _decoded(data)
    if "\0" in text:
        raise FileRefused("unreadable_file")
    return text


def _fits(text: str, delimiter: str) -> bool:
    """Whether a separator parts the headings and, below them, the date from its value."""
    rows = _checked_rows(_csv_rows(text, delimiter), "CSV")
    try:
        return _headings(rows) is not None and any(
            row.is_dated() and not row.is_title() for row in islice(rows, SEPARATOR_PROBE_ROWS)
        )
    except csv.Error, FileRefused:
        return False


def _separator(text: str) -> str:
    """The separator of the first line, unless only another one fits: a title may have its own."""
    first = text.lstrip().partition("\n")[0]
    by_count = sorted(CSV_SEPARATORS, key=first.count, reverse=True)
    return next((separator for separator in by_count if _fits(text, separator)), by_count[0])


def read_file(data: bytes, file_format: str) -> Table:
    if not 0 < len(data) <= MAX_PRODUCTION_IMPORT_BYTES:
        raise FileRefused("file_limits")
    try:
        if file_format == "csv":
            text = _csv_text(data)
            delimiter = _separator(text)
            return _combine(
                [_checked_rows(_csv_rows(text, delimiter), "CSV")],
                download_decimal_comma={",": False, ";": True}.get(delimiter),
            )
        with closing(_workbook(data)) as sheets:
            return _combine(sheets, download_decimal_comma=True)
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
        zlib.error,
        OSError,
        SyntaxError,
        RuntimeError,
    ) as exc:
        raise FileRefused("unreadable_file") from exc
