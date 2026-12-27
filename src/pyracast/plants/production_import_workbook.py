"""Isolated workbook reader: bytes in on stdin, plain sheet rows out on stdout."""

import json
import os
import re
import sys
import zlib
from collections.abc import Iterable, Sequence
from contextlib import closing
from datetime import datetime, timedelta
from io import BytesIO
from math import isfinite
from typing import Any, TextIO
from zipfile import BadZipFile, ZipFile

lazy from openpyxl import load_workbook

from pyracast.background.child import LIMIT_EXIT, limit_child, program

MAX_XLSX_MEMBERS = 100
MAX_XLSX_UNCOMPRESSED_BYTES = 64 * 1024 * 1024
MAX_XLSX_COMPRESSION_RATIO = 100
# About what Excel itself allows; each one costs the reader a kilobyte of memory.
MAX_XLSX_CELL_STYLES = 65_536

# Measured on honest 100,000-row workbooks (~59 MB RSS / ~147 MB virtual, <=12 s wide).
WORKBOOK_ADDRESS_SPACE_BYTES = 320 * 1024 * 1024
WORKBOOK_CPU_SECONDS = 60
WORKBOOK_WALL_SECONDS = 75.0
WORKBOOK_OOM_SCORE_ADJ = 500
PROGRAM = program("pyracast.plants.production_import_workbook")

_CELL_STYLE = re.compile(rb"<(?:\w+:)?xf[\s/>]")
_UTC_OFFSET = re.compile(r"\(UTC([+-]\d\d:\d\d)\)")
_FLUSH_ROWS = 500


class WorkbookReaderLostError(Exception):
    """The workbook reader process ended unexpectedly before answering."""


class _RefusedError(ValueError):
    pass


def _check_archive(data: bytes) -> None:
    with ZipFile(BytesIO(data)) as archive:
        entries = archive.infolist()
        if len(entries) > MAX_XLSX_MEMBERS or len(set(archive.namelist())) != len(entries):
            raise _RefusedError("file_limits")
        remaining = MAX_XLSX_UNCOMPRESSED_BYTES
        styles = 0
        for entry in entries:
            if entry.file_size > min(remaining, entry.compress_size * MAX_XLSX_COMPRESSION_RATIO):
                raise _RefusedError("file_limits")
            with archive.open(entry) as stream:
                tail = b""
                while chunk := stream.read(65536):
                    remaining -= len(chunk)
                    block = tail + chunk.replace(b"\x00", b"")
                    if remaining < 0 or b"<!DOCTYPE" in block or b"<!ENTITY" in block:
                        raise _RefusedError("file_limits")
                    if entry.filename == "xl/styles.xml":
                        styles += len(_CELL_STYLE.findall(block)) - len(_CELL_STYLE.findall(tail))
                        if styles > MAX_XLSX_CELL_STYLES:
                            raise _RefusedError("file_limits")
                    tail = block[-16:]


def _workbook_value(cell: Any) -> Any:
    # Our downloads tell a repeated or changing hour apart only by the offset in its number format.
    value = cell.value
    if isinstance(value, datetime) and (offset := _UTC_OFFSET.search(cell.number_format)):
        return datetime.fromisoformat(f"{value.isoformat()}{offset[1]}")
    return value


def _row_cells(
    row: Iterable[Any], max_columns: int, max_cell_chars: int
) -> list[str | int | float]:
    cells: list[str | int | float] = []
    for raw in row:
        cell = _workbook_value(raw)
        if isinstance(cell, datetime):
            rounded = (cell + timedelta(seconds=30)).replace(second=0, microsecond=0)
            if abs(rounded - cell) <= timedelta(seconds=1):
                cell = rounded
        value = "" if cell is None else str(cell)
        if len(cells) >= max_columns or len(value) > max_cell_chars:
            raise _RefusedError("file_limits")
        if isinstance(cell, int | float) and (isinstance(cell, int) or isfinite(cell)):
            cells.append(cell)
        else:
            cells.append(value)
    while cells and not str(cells[-1]).strip():
        cells.pop()
    return cells


def stream_workbook(
    data: bytes,
    *,
    max_rows: int,
    max_columns: int,
    max_cell_chars: int,
    out: TextIO,
) -> None:
    _check_archive(data)
    # Cached formula results would make formula cells indistinguishable from measurements.
    with closing(
        load_workbook(BytesIO(data), read_only=True, data_only=False, keep_links=False)
    ) as book:
        for sheet in book.worksheets:
            if sheet.sheet_state != "visible":
                continue
            # Formatting can inflate the declared range, and some writers understate it.
            sheet.reset_dimensions()
            out.write(json.dumps(["s", sheet.title]) + "\n")
            buffered: list[tuple[int, list[str | int | float]]] = []
            for number, row in enumerate(sheet.iter_rows(), 1):
                if number > max_rows + 1:
                    raise _RefusedError("file_limits")
                cells = _row_cells(row, max_columns, max_cell_chars)
                if cells:
                    buffered.append((number, cells))
                    if len(buffered) >= _FLUSH_ROWS:
                        out.write(json.dumps(["r", buffered], allow_nan=False) + "\n")
                        buffered.clear()
            if buffered:
                out.write(json.dumps(["r", buffered], allow_nan=False) + "\n")


def main(argv: Sequence[str] | None = None) -> None:
    args = sys.argv[1:] if argv is None else argv
    max_rows, max_columns, max_cell_chars = (int(value) for value in args[:3])
    limit_child(
        address_space_bytes=WORKBOOK_ADDRESS_SPACE_BYTES,
        cpu_seconds=WORKBOOK_CPU_SECONDS,
        nice=True,
        oom_score_adj=WORKBOOK_OOM_SCORE_ADJ,
    )
    try:
        data = sys.stdin.buffer.read()
        stream_workbook(
            data,
            max_rows=max_rows,
            max_columns=max_columns,
            max_cell_chars=max_cell_chars,
            out=sys.stdout,
        )
    except MemoryError:
        os._exit(LIMIT_EXIT)
    except _RefusedError as error:
        sys.stdout.write(json.dumps(["e", str(error)]) + "\n")
    except (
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
    ):
        sys.stdout.write(json.dumps(["e", "unreadable_file"]) + "\n")
    sys.stdout.flush()


if __name__ == "__main__":
    main()
