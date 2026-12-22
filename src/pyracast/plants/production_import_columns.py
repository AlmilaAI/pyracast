"""Find the columns of a file that name the time of each row."""

import re
from collections.abc import Sequence
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from itertools import product
from zoneinfo import ZoneInfo

from pyracast.plants.production_import_reader import (
    HEADERS,
    FileRefused,
    Record,
    Table,
    plain,
)
from pyracast.plants.production_import_slots import reads_as_time

TIME_HEADINGS = {
    "time",
    "timestamp",
    "datetime",
    "date",
    "date time",
    "tarih",
    "tarih saat",
    "zaman",
    "saat",
}
HOUR_HEADINGS = {"hour", "saat", "time", "zaman"}
DAY_HEADINGS = {*TIME_HEADINGS, "day", "gun"} - {"saat"}


@dataclass(frozen=True, slots=True)
class TimeColumns:
    table: Table
    first: int
    last: int | None = None
    # The hour that stood beside its date; the table holds both in the first column.
    hour: int | None = None


def heading_keys(table: Table) -> list[str]:
    return [HEADERS.get(plain(c), plain(c)) for c in table.columns]


def time_columns(table: Table, keys: Sequence[str], zone: ZoneInfo) -> TimeColumns:
    if "start" in keys:
        return TimeColumns(table, keys.index("start"), keys.index("end") if "end" in keys else None)
    words = [" ".join(re.findall(r"[a-z0-9]+", key)) for key in keys]
    dated = [i for i, word in enumerate(words) if word in DAY_HEADINGS]
    clocked = [i for i, word in enumerate(words) if word in HOUR_HEADINGS]
    for day, hour in product(dated, clocked):
        if day != hour and (joined := _with_hours_joined(table, day, hour)):
            return TimeColumns(joined, day, hour=hour)
    named = [i for i, word in enumerate(words) if word in TIME_HEADINGS]
    found = (i for i in named or range(len(keys)) if _holds_times(table, i, zone))
    return TimeColumns(table, next(found, named[0] if named else 0))


def _holds_times(table: Table, index: int, zone: ZoneInfo) -> bool:
    return any(reads_as_time(record.text(index), zone) for record in table.rows)


def _with_hours_joined(table: Table, day: int, hour: int) -> Table | None:
    """Write the hour of one column into the date of another, unless the dates have hours."""
    rows = []
    dated = joined = False
    for record in table.rows:
        written = record.text(day).strip()
        if (date := _date(written)) is None:
            if re.search(r"\d:\d\d", written):
                return None
            rows.append(record)
            continue
        dated = True
        if (clock := _clock(record.text(hour).strip())) is None:
            stamp = f"{date:%Y-%m-%d} {record.text(hour)}"
        else:
            stamp = f"{date + clock:%Y-%m-%d %H:%M}"
            joined = True
        rows.append(_with_cell(record, day, stamp))
    if dated and table.holds_formulas(hour):
        raise FileRefused("formula_column")
    return replace(table, rows=rows) if joined else None


def _with_cell(record: Record, index: int, text: str) -> Record:
    return replace(record, cells=(*record.cells[:index], text, *record.cells[index + 1 :]))


def _date(text: str) -> datetime | None:
    """A date without an hour; a workbook writes one as midnight."""
    text = re.sub(r"[ T]0?0:00(:00)?$", "", text)
    for form in ("%Y-%m-%d", "%d.%m.%Y"):
        try:
            return datetime.strptime(text, form)
        except ValueError:
            continue
    return None


def _clock(text: str) -> timedelta | None:
    """An hour from 0 to 24, as 13, 13:00 or 13:00:00; a workbook writes 24:00 as one day."""
    if text == "1 day, 0:00:00":
        return timedelta(days=1)
    if not (found := re.fullmatch(r"(\d{1,2})(?::(\d\d)(?::00)?)?", text, re.ASCII)):
        return None
    clock = timedelta(hours=int(found[1]), minutes=int(found[2] or 0))
    return clock if clock <= timedelta(days=1) else None
