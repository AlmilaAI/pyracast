from collections.abc import Iterable, Iterator, Sequence
from datetime import date, datetime
from decimal import Decimal
from io import BytesIO
from math import isfinite
from typing import cast
from zoneinfo import ZoneInfo

from django.utils.formats import date_format
from django.utils.translation import gettext as _
from django.utils.translation import ngettext
from openpyxl import Workbook
from openpyxl.cell.cell import Cell
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter
from openpyxl.worksheet.table import Table, TableStyleInfo
from openpyxl.worksheet.worksheet import Worksheet

from pyracast.plants.day_reason import DayReason
from pyracast.plants.display_units import DisplayUnits
from pyracast.plants.performance import (
    ComparedDay,
    ComparedInterval,
    ComparisonResult,
    LeftOutCause,
)
from pyracast.plants.report_identity import (
    ReportIdentity,
    export_stem,
    safe_text,
    workbook_heading,
)

XLSX_MIME = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"

_DATE = "yyyy-mm-dd"
_MOMENT = "yyyy-mm-dd hh:mm"
HEADER_FONT = Font(bold=True, color="FFFFFF")
HEADER_FILL = PatternFill("solid", fgColor="09383A")
_LABEL_FONT = Font(bold=True)
_WRAP = Alignment(wrap_text=True, vertical="center")

type MomentCell = tuple[datetime | str, str]
type Value = date | int | float | Decimal | str | MomentCell | None
type Column = tuple[str, int, str]


def _identity(data: ComparisonResult) -> ReportIdentity:
    return ReportIdentity(data.tenant_id, data.workspace_name, data.region_id, data.plant_name)


def comparison_filename(data: ComparisonResult) -> str:
    kind = _("comparison")
    return f"{export_stem(_identity(data))}-{data.start_date}-{data.end_date}-{kind}.xlsx"


def _moment_cell(local: datetime, *, show_offset: bool = False) -> MomentCell:
    show_offset = show_offset or local.utcoffset() != local.replace(fold=1 - local.fold).utcoffset()
    wall_time = local.replace(tzinfo=None)
    if local.year < 1900:
        return (local if show_offset else wall_time).isoformat(), ""
    if show_offset:
        offset = local.isoformat()[len(wall_time.isoformat()) :]
        return wall_time, f'{_MOMENT}" (UTC{offset})"'
    return wall_time, _MOMENT


def _forecast_time(day: ComparedDay, zone: ZoneInfo) -> MomentCell | str | None:
    if day.forecast_calculated_afterwards:
        return _("Calculated afterwards")
    slot = day.forecast_slot_at
    return _moment_cell(slot.astimezone(zone)) if slot is not None else None


def _reason_label(reason: DayReason | None) -> str | None:
    if reason is None:
        return None
    labels: dict[DayReason, str] = {
        DayReason.FORECAST_NOT_AVAILABLE: _("No forecast"),
        DayReason.NO_FORECAST_AT_TIME: _("No forecast at this time"),
        DayReason.NO_FORECAST_BEFORE_1530: _("No forecast before 15:30"),
        DayReason.INCOMPLETE_OR_INVALID_DAY: _("Production missing"),
        DayReason.INVALID_FORECAST_DATA: _("Data unusable"),
        DayReason.OUTAGE_IMPACT_UNKNOWN: _("Outage effect unknown"),
        DayReason.PRODUCTION_NOT_IN_YET: _("Production not in yet"),
        DayReason.FULL_OUTAGE: _("Outage"),
        DayReason.CURTAILED: _("Curtailed"),
    }
    return labels[reason]


def _interval_status(interval: ComparedInterval) -> str | None:
    if interval.outage:
        return _("Outage")
    return _("Curtailed") if interval.curtailed else None


def _intervals_text(count: int, *, is_quarter: bool) -> str:
    text = (
        ngettext("%(count)d quarter hour", "%(count)d quarter hours", count)
        if is_quarter
        else ngettext("%(count)d hour", "%(count)d hours", count)
    )
    return text % {"count": count}


def _coverage_label(data: ComparisonResult, *, is_quarter: bool) -> str:
    if data.requested_days > 1 and data.compared_days < data.requested_days:
        days_text = _("%(days)d of %(requested)d days") % {
            "days": data.compared_days,
            "requested": data.requested_days,
        }
    else:
        days_text = ngettext("%(days)d day", "%(days)d days", data.compared_days) % {
            "days": data.compared_days
        }
    if data.compared_intervals < data.daylight_intervals:
        intervals = (
            _("%(count)d of %(daylight)d quarter hours")
            if is_quarter
            else _("%(count)d of %(daylight)d hours")
        )
        intervals_text = intervals % {
            "count": data.compared_intervals,
            "daylight": data.daylight_intervals,
        }
    else:
        intervals_text = _intervals_text(data.compared_intervals, is_quarter=is_quarter)
    label = f"{days_text} \u00b7 {intervals_text}"
    if data.all_provisional:
        return f"{label} \u00b7 {_('Provisional')}"
    return label


def _error_total_label(name: str, units: DisplayUnits, *, is_quarter: bool) -> str:
    text = (
        _("%(name)s 15-minute error, total (%(unit)s)")
        if is_quarter
        else _("%(name)s hourly error, total (%(unit)s)")
    )
    return text % {"name": name, "unit": units.energy}


def _error_average_label(name: str, units: DisplayUnits, *, is_quarter: bool) -> str:
    text = (
        _("%(name)s 15-minute error, average (%(unit)s)")
        if is_quarter
        else _("%(name)s hourly error, average (%(unit)s)")
    )
    return text % {"name": name, "unit": units.energy}


def _compared_production_label(units: DisplayUnits, *, is_quarter: bool) -> str:
    text = (
        _("Production in compared quarter hours (%(unit)s)")
        if is_quarter
        else _("Production in compared hours (%(unit)s)")
    )
    return text % {"unit": units.energy}


def _finite_scaled(units: DisplayUnits, value: Decimal | None) -> Decimal | None:
    scaled = units.scale_decimal_mwh(value)
    if scaled is None or not scaled.is_finite() or not isfinite(float(scaled)):
        return None
    return scaled


def _summary_rows(
    data: ComparisonResult, units: DisplayUnits, *, is_quarter: bool
) -> tuple[tuple[str, Decimal | str | None, str], ...]:
    identity = _identity(data)
    period = f"{data.start_date}\u2013{data.end_date}"
    summary_format = units.excel_summary_format
    every_plan_copied = 0 < data.copied_plan_days == data.compared_days
    forecast_name = _("Pyracast and first KGÜP") if every_plan_copied else "Pyracast"
    rows: list[tuple[str, Decimal | str | None, str]] = [
        (_("Workspace"), identity.workspace_label, ""),
        (_("Plant"), identity.plant_label, ""),
        (_("Period"), period, ""),
        (_("Time zone"), data.timezone, ""),
        *([(_("Forecast time"), data.forecast_time, "")] if data.forecast_time else []),
        (_("Coverage"), _coverage_label(data, is_quarter=is_quarter), ""),
        (
            _error_total_label(forecast_name, units, is_quarter=is_quarter),
            _finite_scaled(units, data.forecast_error_total_mwh),
            summary_format,
        ),
        (
            _error_average_label(forecast_name, units, is_quarter=is_quarter),
            _finite_scaled(units, data.forecast_error_average_mwh),
            summary_format,
        ),
    ]
    if data.plan_state != "none" and not every_plan_copied:
        if data.plan_state == "late":
            plan_total: Decimal | str | None = _("After 15:30")
            plan_average: Decimal | str | None = _("After 15:30")
            plan_format = ""
        elif data.plan_state == "paired":
            plan_total = _finite_scaled(units, data.plan_error_total_mwh)
            plan_average = _finite_scaled(units, data.plan_error_average_mwh)
            plan_format = summary_format
        else:
            plan_total = None
            plan_average = None
            plan_format = summary_format
        rows.extend(
            (
                (
                    _error_total_label(_("First KGÜP"), units, is_quarter=is_quarter),
                    plan_total,
                    plan_format,
                ),
                (
                    _error_average_label(_("First KGÜP"), units, is_quarter=is_quarter),
                    plan_average,
                    plan_format,
                ),
            )
        )
    rows.append(
        (
            _compared_production_label(units, is_quarter=is_quarter),
            _finite_scaled(units, data.compared_production_mwh),
            summary_format,
        )
    )
    rows.extend((label, text, "") for label, text in _what_is_counted(data, is_quarter=is_quarter))
    return tuple(rows)


def _what_is_counted(data: ComparisonResult, *, is_quarter: bool) -> Iterator[tuple[str, str]]:
    """The file is forwarded without the screen that explains it."""
    yield (
        _("Error"),
        _("Absolute difference from production in every 15 minutes")
        if is_quarter
        else _("Absolute difference from production in every hour"),
    )
    sources = {source for day in data.days for source in day.production_sources}
    if sources:
        labels = {
            "settlement_injection": _("Settlement (UEVM)"),
            "realtime_generation": _("Provisional meter values"),
            "manual": _("Uploaded or typed in"),
        }
        named = (label for source, label in labels.items() if source in sources)
        yield _("Production"), "; ".join(named)
    if data.plan_state != "none":
        yield "KGÜP", _plan_text(data)
    if data.compared_intervals < data.daylight_intervals:
        yield _("Not counted"), _left_out_text(data, is_quarter=is_quarter)
    prepared_on = data.evaluated_at.astimezone(ZoneInfo(data.timezone))
    yield _("Prepared on"), date_format(prepared_on, "j F Y")


def _plan_text(data: ComparisonResult) -> str:
    first_version = _("The first version filed for the day")
    if not 0 < data.copied_plan_days < data.compared_days:
        return first_version
    copied = _("the same as the Pyracast forecast on %(copied)d of %(days)d days") % {
        "copied": data.copied_plan_days,
        "days": data.compared_days,
    }
    return f"{first_version}; {copied}"


def _left_out_text(data: ComparisonResult, *, is_quarter: bool) -> str:
    left_out = data.left_out_intervals()
    labels: dict[LeftOutCause, str] = {
        "outage": _("outage %(count)d"),
        "curtailed": _("curtailment %(count)d"),
        "missing": _("missing data %(count)d"),
    }
    causes = ", ".join(
        label % {"count": left_out[cause]} for cause, label in labels.items() if left_out[cause]
    )
    return f"{_intervals_text(left_out.total(), is_quarter=is_quarter)} ({causes})"


def _write_summary(
    sheet: Worksheet,
    rows: Sequence[tuple[str, Decimal | str | None, str]],
    *,
    merge_end_column: int,
) -> int:
    for row_index, (label, value, number_format) in enumerate(rows, 1):
        label_cell = sheet.cell(row_index, 1, label)
        label_cell.font = _LABEL_FONT
        label_cell.alignment = _WRAP
        height = 18 * (1 + len(label) // 40)
        if isinstance(value, str):
            sheet.merge_cells(
                start_row=row_index,
                end_row=row_index,
                start_column=2,
                end_column=merge_end_column,
            )
            value_cell = sheet.cell(row_index, 2, safe_text(value))
            value_cell.data_type = "s"
            value_cell.alignment = _WRAP
            height = max(height, 18 * (1 + len(value) // 80))
        elif value is not None:
            value_cell = sheet.cell(row_index, 2, value)
            value_cell.number_format = number_format
        sheet.row_dimensions[row_index].height = height
    return len(rows) + 2


def _shows_updates(data: ComparisonResult) -> bool:
    return any(day.forecast_updated_at is not None for day in data.days)


def _day_columns(
    units: DisplayUnits, *, show_plan_columns: bool, show_updates: bool, is_quarter: bool
) -> tuple[Column, ...]:
    summary_format = units.excel_summary_format
    count_title = _("Compared quarter hours") if is_quarter else _("Compared hours")
    plan_column: tuple[Column, ...] = (
        ((_error_total_label("KGÜP", units, is_quarter=is_quarter), 24, summary_format),)
        if show_plan_columns
        else ()
    )
    return (
        (_("Date"), 40, _DATE),
        (_("Forecast time"), 26, ""),
        *(((_("Updated"), 26, ""),) if show_updates else ()),
        (count_title, 22, "0"),
        (_compared_production_label(units, is_quarter=is_quarter), 24, summary_format),
        (_error_total_label("Pyracast", units, is_quarter=is_quarter), 24, summary_format),
        *plan_column,
        (_("Provisional"), 14, ""),
        (_("Status"), 28, ""),
    )


def _day_rows(
    data: ComparisonResult, zone: ZoneInfo, units: DisplayUnits, *, show_plan_columns: bool
) -> Iterator[tuple[Value, ...]]:
    show_updates = _shows_updates(data)
    for day in data.days:
        updated = day.forecast_updated_at
        update_cell: tuple[Value, ...] = (
            (None if updated is None else _moment_cell(updated.astimezone(zone)),)
            if show_updates
            else ()
        )
        plan_cell: tuple[Value, ...] = (
            (_finite_scaled(units, day.plan_error_total_mwh),) if show_plan_columns else ()
        )
        yield (
            day.date,
            _forecast_time(day, zone),
            *update_cell,
            day.compared_intervals,
            _finite_scaled(units, day.compared_production_mwh),
            _finite_scaled(units, day.forecast_error_total_mwh),
            *plan_cell,
            _("Yes") if day.provisional_production != "none" else None,
            _("Same") if day.plan_is_compared_forecast else _reason_label(day.reason),
        )


def _interval_columns(units: DisplayUnits, *, show_plan_columns: bool) -> tuple[Column, ...]:
    energy_unit = {"unit": units.energy}
    hourly_format = units.excel_hourly_format
    plan_columns: tuple[Column, ...] = (
        (
            (_("KGÜP (%(unit)s)") % energy_unit, 18, hourly_format),
            (_("KGÜP \u2212 actual (%(unit)s)") % energy_unit, 24, hourly_format),
        )
        if show_plan_columns
        else ()
    )
    return (
        (_("Start"), 26, ""),
        (_("End"), 26, ""),
        (_("Actual (%(unit)s)") % energy_unit, 20, hourly_format),
        (_("Pyracast (%(unit)s)") % energy_unit, 20, hourly_format),
        (_("Pyracast \u2212 actual (%(unit)s)") % energy_unit, 26, hourly_format),
        *plan_columns,
        (_("Status"), 14, ""),
        (_("Provisional"), 14, ""),
        (_("Forecast time"), 26, ""),
    )


def _interval_rows(
    data: ComparisonResult, zone: ZoneInfo, units: DisplayUnits, *, show_plan_columns: bool
) -> Iterator[tuple[Value, ...]]:
    for day in data.days:
        slot = _forecast_time(day, zone)
        for hour in day.hours:
            start = hour.start.astimezone(zone)
            end = hour.end.astimezone(zone)
            crosses_transition = start.utcoffset() != end.utcoffset()
            plan_cells: tuple[Value, ...] = (
                (
                    _finite_scaled(units, hour.planned_energy_mwh),
                    _finite_scaled(units, hour.plan_error_mwh) if hour.scored else None,
                )
                if show_plan_columns
                else ()
            )
            yield (
                _moment_cell(start, show_offset=crosses_transition),
                _moment_cell(end, show_offset=crosses_transition),
                _finite_scaled(units, hour.actual_energy_mwh),
                _finite_scaled(units, hour.forecast_energy_mwh),
                _finite_scaled(units, hour.forecast_error_mwh) if hour.scored else None,
                *plan_cells,
                _interval_status(hour),
                _("Yes") if hour.provisional_production else None,
                slot,
            )


def _sheet(
    sheet: Worksheet,
    table_name: str,
    columns: Sequence[Column],
    rows: Iterable[tuple[Value, ...]],
    *,
    header_row: int = 1,
) -> None:
    sheet.freeze_panes = f"A{header_row + 1}"
    for index, (title, width, _format) in enumerate(columns, 1):
        sheet.column_dimensions[get_column_letter(index)].width = width
        header = sheet.cell(header_row, index, title)
        header.font = HEADER_FONT
        header.fill = HEADER_FILL
        header.alignment = _WRAP
    sheet.row_dimensions[header_row].height = 29
    for row_index, row in enumerate(rows, header_row + 1):
        for index, ((_title, _width, number_format), value) in enumerate(
            zip(columns, row, strict=True), 1
        ):
            if value is None:
                continue
            cell = cast(Cell, sheet.cell(row_index, index))
            cell_value: date | int | float | Decimal | str
            if isinstance(value, tuple):
                cell_value, number_format = value
            elif isinstance(value, date) and value.year < 1900:
                cell_value = value.isoformat()
            else:
                cell_value = value
            cell.value = safe_text(cell_value) if isinstance(cell_value, str) else cell_value
            if isinstance(cell_value, str):
                cell.data_type = "s"
                cell.alignment = _WRAP
            else:
                cell.number_format = number_format
    if sheet.max_row > header_row:
        end_column = get_column_letter(len(columns))
        table = Table(displayName=table_name, ref=f"A{header_row}:{end_column}{sheet.max_row}")
        table.tableStyleInfo = TableStyleInfo(name="TableStyleMedium2", showRowStripes=True)
        sheet.add_table(table)


def comparison_workbook(data: ComparisonResult) -> bytes:
    units = data.display_units
    is_quarter = data.comparison_interval_minutes == 15
    show_plan_columns = data.plan_state in {"paired", "missing"}
    zone = ZoneInfo(data.timezone)
    identity = _identity(data)
    period = f"{data.start_date}\u2013{data.end_date}"

    workbook = Workbook()
    workbook.properties.creator = workbook.properties.lastModifiedBy = "Pyracast"
    workbook.properties.title = workbook_heading(identity, " " + period)

    days_sheet = cast(Worksheet, workbook.active)
    days_sheet.title = _("Days")
    day_cols = _day_columns(
        units,
        show_plan_columns=show_plan_columns,
        show_updates=_shows_updates(data),
        is_quarter=is_quarter,
    )
    header_row = _write_summary(
        days_sheet,
        _summary_rows(data, units, is_quarter=is_quarter),
        merge_end_column=len(day_cols),
    )
    _sheet(
        days_sheet,
        "ComparisonDays",
        day_cols,
        _day_rows(data, zone, units, show_plan_columns=show_plan_columns),
        header_row=header_row,
    )

    intervals_sheet = workbook.create_sheet(_("15 minutes") if is_quarter else _("Hours"))
    _sheet(
        intervals_sheet,
        "ComparisonIntervals",
        _interval_columns(units, show_plan_columns=show_plan_columns),
        _interval_rows(data, zone, units, show_plan_columns=show_plan_columns),
    )

    output = BytesIO()
    workbook.save(output)
    return output.getvalue()
