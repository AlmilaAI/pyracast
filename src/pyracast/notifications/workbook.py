from __future__ import annotations

import re
from collections.abc import Callable, Sequence
from datetime import date, datetime, timedelta
from io import BytesIO
from typing import TYPE_CHECKING, cast
from zoneinfo import ZoneInfo

from django.utils.translation import gettext as _
from django.utils.translation import pgettext
from openpyxl import Workbook
from openpyxl.cell.cell import Cell
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter
from openpyxl.worksheet.properties import PageSetupProperties
from openpyxl.worksheet.worksheet import Worksheet

from pyracast.irradiance import local_day_bounds
from pyracast.notifications.formats import day_text, utc_offset
from pyracast.notifications.presentation import Figure, figure, interval_value
from pyracast.notifications.report_notes import day_notes, update_status_line
from pyracast.plants.intervals import require_forecast_interval
from pyracast.plants.report_identity import workbook_heading

if TYPE_CHECKING:
    from pyracast.notifications.presentation import ForecastReport, ReportDay, ReportInterval

type Value = str | float | date | datetime | None

_ILLEGAL_XML = re.compile(r"[\x00-\x08\x0b-\x0c\x0e-\x1f\ud800-\udfff￾￿]")
_INK = "09383A"
_WHITE = "FFFFFF"
_TINT = "DDEBEA"
_NOTE = "F1F5F9"
_CENTRED = Alignment(horizontal="center", vertical="center", wrap_text=True)
_LINE_POINTS = 15
_TITLE_CHARACTERS = 24
_TITLE_LINE_POINTS = 19


def _clean(value: str) -> str:
    return _ILLEGAL_XML.sub("", value)


def _quoted(value: str) -> str:
    return '"' + _clean(value).replace("\\", "\\\\").replace('"', '\\"') + '"'


def _quarters(character: str) -> int:
    if character in "MWmw@":
        return 6
    return 5 if character.isupper() else 4


def _line_count(line: str, room: int, width: Callable[[str], int]) -> int:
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


def _lines(text: str, room: int, width: Callable[[str], int]) -> int:
    return sum(_line_count(line, room, width) for line in text.split("\n"))


def _row(
    sheet: Worksheet,
    row: int,
    widths: Sequence[int],
    fill: str,
    cells: Sequence[tuple[Value, int, str]],
) -> Cell:
    lines, column = 1, 1
    for value, span, shown in cells:
        cell = cast(Cell, sheet.cell(row, column))
        if isinstance(value, str):
            text = _clean(value)
            cell.value = text
            cell.data_type = "s"
            room = sum(widths[column - 1 : column - 1 + span]) - 2
            lines = max(lines, _lines(text, room, len))
        else:
            cell.value = value
            cell.number_format = shown
            lines = max(lines, shown.count("\n") + 1)
        if span > 1:
            sheet.merge_cells(
                start_row=row, start_column=column, end_row=row, end_column=column + span - 1
            )
        column += span
    dark = fill == _INK
    for column in range(1, len(widths) + 1):
        styled = sheet.cell(row, column)
        styled.font = Font(size=11 if dark else 12, bold=dark, color=_WHITE if dark else _INK)
        styled.fill = PatternFill("solid", fgColor=fill)
        styled.alignment = _CENTRED
    sheet.row_dimensions[row].height = min(409, lines * _LINE_POINTS + 10)
    return cast(Cell, sheet.cell(row, 1))


def _notes(report: ForecastReport, figures: list[Figure], outage: bool) -> list[str]:
    notes = [_("Newer forecast data was not available.")] if report.stale else []
    if outage:
        notes.append(_("The Forecast column includes the recorded full outage."))
    for day, shown in zip(report.days, figures, strict=True):
        values = {"date": day_text(day.day)}
        if shown.gap == "missing":
            notes.append(_("%(date)s: no forecast data.") % values)
        elif shown.gap == "incomplete":
            notes.append(
                _("%(date)s: data is missing for part of the day; no daily total.") % values
            )
        elif shown.outage in ("excluded", "unknown"):
            notes.append(_("%(date)s: the recorded outage is not included.") % values)
    details = [" · ".join(day_notes(day, report.display_units)) for day in report.days]
    if len(set(details)) == 1 and details[0]:
        notes.append(details[0])
    else:
        notes.extend(
            f"{day_text(day.day)}: {line}"
            for day, line in zip(report.days, details, strict=True)
            if line
        )
    today = report.days[0].day
    updates = [
        update_status_line(day, timezone=report.timezone, today=today) for day in report.days
    ]
    if any(updates):
        if len(set(updates)) == 1:
            notes.append(updates[0])
        else:
            notes.extend(
                f"{day_text(day.day)}: {line}"
                for day, line in zip(report.days, updates, strict=True)
                if line
            )
    return notes


def _data_cell(
    local: datetime, columns: int, day_format: str, *, offset: bool
) -> tuple[Value, int, str]:
    suffix = _quoted(f" ({utc_offset(local)})") if offset else ""
    return (
        local.replace(tzinfo=None),
        columns,
        _quoted(f"{_('Forecast data')}: ") + f"{day_format} hh:mm" + suffix,
    )


def _title_height(name: str) -> int:
    lines = _lines(name, _TITLE_CHARACTERS * 4, _quarters)
    return min(409, lines * _TITLE_LINE_POINTS + 4)


def _top(
    sheet: Worksheet,
    report: ForecastReport,
    widths: Sequence[int],
    day_format: str,
    shared_slot: datetime | None,
) -> None:
    full = len(widths)
    title = _row(sheet, 1, widths, _WHITE, [(workbook_heading(report), full, "")])
    title.font = Font(size=14, bold=True, color=_INK)
    sheet.row_dimensions[1].height = _title_height(cast(str, title.value))
    _row(sheet, 2, widths, _WHITE, [(_("Generation forecast · Pyracast"), full, "")])
    zone = ZoneInfo(report.timezone)
    if shared_slot is not None:
        reference = shared_slot.astimezone(zone)
        _row(sheet, 4, widths, _WHITE, [_data_cell(reference, full, day_format, offset=False)])
    else:
        reference = datetime.combine(report.days[-1].day, datetime.min.time(), zone)
    zone_text = f"{_('Time zone')}: {report.timezone} ({utc_offset(reference)})"
    _row(sheet, 5, widths, _WHITE, [(zone_text, full, "")])
    _row(sheet, 6, widths, _WHITE, [(f"{_('Unit')}: {report.unit}", full, "")])


def _heading(sheet: Worksheet, row: int, widths: Sequence[int], title: str) -> None:
    _row(sheet, row, widths, _WHITE, [(title, len(widths), "")]).font = Font(
        size=12, bold=True, color=_INK
    )


def _daily(
    sheet: Worksheet,
    report: ForecastReport,
    figures: list[Figure],
    widths: Sequence[int],
    *,
    outage: bool,
    day_format: str,
) -> int:
    units = report.display_units
    total_format = units.excel_summary_format
    _heading(sheet, 8, widths, _("Daily totals"))
    titles = [(_("Forecast (%(unit)s)") % {"unit": units.energy}, 1, "")]
    if outage:
        titles.append((_("Without full outage (%(unit)s)") % {"unit": units.energy}, 1, ""))
    _row(sheet, 9, widths, _INK, [(_("Date"), 2, ""), *titles])
    row = 9
    for position, (day, shown) in enumerate(zip(report.days, figures, strict=True)):
        row += 1
        cells: list[tuple[Value, int, str]] = [
            (day.day, 2, day_format),
            (units.round_summary(shown.value), 1, total_format),
        ]
        if outage:
            without = shown.without_outage if shown.outage == "included" else shown.value
            cells.append((units.round_summary(without), 1, total_format))
        _row(sheet, row, widths, _TINT if position % 2 else _WHITE, cells)
    for note in _notes(report, figures, outage):
        row += 1
        _row(sheet, row, widths, _NOTE, [(note, len(widths), "")])
    return row


def _time(moment: datetime, zone: ZoneInfo, *, offset: bool) -> tuple[Value, int, str]:
    local = moment.astimezone(zone)
    shown = "hh:mm" + (_quoted("\n" + utc_offset(local)) if offset else "")
    return local.replace(tzinfo=None), 1, shown


def _interval_section(
    sheet: Worksheet,
    report: ForecastReport,
    entries: Sequence[tuple[ReportDay, Figure, tuple[ReportInterval, ...]]],
    widths: Sequence[int],
    *,
    heading: str,
    after: int,
    outage: bool,
    day_format: str,
    individual_slots: bool,
) -> int:
    units = report.display_units
    hourly_format = units.excel_hourly_format
    zone = ZoneInfo(report.timezone)
    titles: list[tuple[Value, int, str]] = [
        (_("From"), 1, ""),
        (_("To"), 1, ""),
        (_("Forecast (%(unit)s)") % {"unit": units.energy}, 1, ""),
    ]
    if outage:
        titles.append((_("Without full outage (%(unit)s)") % {"unit": units.energy}, 1, ""))
    row = after + 2
    _heading(sheet, row, widths, heading)
    for position, (day, shown, items) in enumerate(entries):
        start, end = local_day_bounds(day.day, report.timezone)
        offset = end - start != timedelta(days=1)
        fill = _TINT if position % 2 else _WHITE
        row += 2
        _row(sheet, row, widths, _INK, [(day.day, len(widths), day_format)])
        if individual_slots and day.slot_at is not None:
            row += 1
            local = day.slot_at.astimezone(zone)
            _row(
                sheet, row, widths, fill, [_data_cell(local, len(widths), day_format, offset=True)]
            )
        row += 1
        _row(sheet, row, widths, _INK, titles)
        for item in items:
            row += 1
            cells = [
                _time(item.start, zone, offset=offset),
                _time(item.end, zone, offset=offset),
                (units.round_hourly(interval_value(item, shown)), 1, hourly_format),
            ]
            if outage:
                cells.append(
                    (units.round_hourly(item.energy) if item.complete else None, 1, hourly_format)
                )
            _row(sheet, row, widths, fill, cells)
    return row


def build_workbook(report: ForecastReport) -> bytes:
    require_forecast_interval(report.resolution_minutes)
    figures = [figure(day) for day in report.days]
    outage = any(shown.outage == "included" for shown in figures)
    widths = (9, 9, 12, 12) if outage else (9, 9, 24)
    day_format = pgettext("Excel date format", "dd mmm yyyy")
    workbook = Workbook()
    workbook.properties.creator = "Pyracast"
    workbook.properties.lastModifiedBy = "Pyracast"
    workbook.properties.title = workbook_heading(report, " " + day_text(report.days[-1].day))
    sheet = cast(Worksheet, workbook.active)
    sheet.title = pgettext("workbook sheet", "Forecast")
    for column, width in enumerate(widths, 1):
        sheet.column_dimensions[get_column_letter(column)].width = width
    shared_slot = report.shared_slot_at
    _top(sheet, report, widths, day_format, shared_slot)
    last = _daily(sheet, report, figures, widths, outage=outage, day_format=day_format)
    hourly_entries = [
        (day, shown, day.intervals) for day, shown in zip(report.days, figures, strict=True)
    ]
    last = _interval_section(
        sheet,
        report,
        hourly_entries,
        widths,
        heading=_("Hourly values"),
        after=last,
        outage=outage,
        day_format=day_format,
        individual_slots=shared_slot is None,
    )
    quarter_entries = [
        (day, shown, day.quarter_intervals)
        for day, shown in zip(report.days, figures, strict=True)
        if day.quarter_intervals
    ]
    if quarter_entries:
        last = _interval_section(
            sheet,
            report,
            quarter_entries,
            widths,
            heading=_("15-minute values"),
            after=last,
            outage=outage,
            day_format=day_format,
            individual_slots=shared_slot is None,
        )
    sheet.sheet_view.showGridLines = False
    sheet.sheet_view.showRowColHeaders = False
    sheet.sheet_view.zoomScale = 100
    sheet.sheet_view.zoomScaleNormal = 100
    sheet.sheet_properties.pageSetUpPr = PageSetupProperties(fitToPage=True)
    sheet.page_setup.fitToWidth = 1
    sheet.page_setup.fitToHeight = 0
    sheet.print_options.horizontalCentered = True
    sheet.print_area = f"A1:{get_column_letter(len(widths))}{last}"
    output = BytesIO()
    workbook.save(output)
    return output.getvalue()
