import csv
import gzip
from collections.abc import Mapping, Sequence
from io import BytesIO, TextIOWrapper

from pyracast.xlsx import (
    Column,
    ColumnKind,
    TableSheet,
    Workbook,
    integer,
    render,
    text,
)

# Sheet, row, time, raw value, reason.
_KINDS = (
    ColumnKind.TEXT,
    ColumnKind.NUMBER,
    ColumnKind.TEXT,
    ColumnKind.TEXT,
    ColumnKind.TEXT,
)


def refused_rows_workbook(data: bytes, header: Sequence[str], reasons: Mapping[str, str]) -> bytes:
    """Build the download from the gzipped rows that the import stored."""
    columns = tuple(Column(title, kind) for title, kind in zip(header, _KINDS, strict=True))
    with gzip.open(BytesIO(data)) as stored:
        rows = (
            (text(name), integer(int(number)), text(stamp), text(value), text(reasons[code]))
            for name, number, stamp, value, code in csv.reader(
                TextIOWrapper(stored, encoding="utf-8", newline="")
            )
        )
        return render(
            Workbook(
                sheets=(TableSheet(name="Pyracast", columns=columns, rows=rows),),
                constant_memory=True,
            )
        )
