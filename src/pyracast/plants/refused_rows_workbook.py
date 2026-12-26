import csv
import gzip
from collections.abc import Mapping, Sequence
from io import BytesIO, TextIOWrapper

from pyracast.plants.excel import new_workbook, write_only_table_sheet

# Sheet, row, time, raw value, reason.
_WIDTHS = (18, 10, 24, 24, 40)


def refused_rows_workbook(data: bytes, header: Sequence[str], reasons: Mapping[str, str]) -> bytes:
    """Build the download from the gzipped rows that the import stored."""
    # Write-only: a file can have as many refused rows as the import accepts.
    workbook = new_workbook(write_only=True)
    columns = tuple((title, width, "") for title, width in zip(header, _WIDTHS, strict=True))
    with gzip.open(BytesIO(data)) as stored:
        rows = (
            (name, int(number), stamp, value, reasons[code])
            for name, number, stamp, value, code in csv.reader(
                TextIOWrapper(stored, encoding="utf-8", newline="")
            )
        )
        write_only_table_sheet(workbook, "Pyracast", columns, rows)
    output = BytesIO()
    workbook.save(output)
    return output.getvalue()
