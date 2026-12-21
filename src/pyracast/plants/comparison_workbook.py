from collections.abc import Iterable, Iterator, Mapping, Sequence
from datetime import UTC, date, datetime
from decimal import Decimal
from io import BytesIO
from typing import Any, NotRequired, TypedDict, cast
from zoneinfo import ZoneInfo

from django.utils.translation import gettext as _
from openpyxl import Workbook
from openpyxl.cell.cell import Cell
from openpyxl.comments import Comment
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter
from openpyxl.worksheet.table import Table, TableStyleInfo
from openpyxl.worksheet.worksheet import Worksheet

from pyracast.epias import TIMEZONE
from pyracast.plants.compared_hours import DisplayedComparedHour
from pyracast.plants.display_units import DisplayUnits
from pyracast.plants.models import MeasurementBasis
from pyracast.plants.plan_comparison import PlanAvailability, PlanComparisonDay, PlanMode
from pyracast.plants.report_identity import (
    ReportIdentity,
    export_stem,
    limit_label,
    safe_text,
    workbook_heading,
)

XLSX_MIME = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"

_DATE = "yyyy-mm-dd"
_MOMENT = "yyyy-mm-dd hh:mm"
_HEADER_FONT = Font(bold=True, color="FFFFFF")
_HEADER_FILL = PatternFill("solid", fgColor="09383A")
_WRAP = Alignment(wrap_text=True, vertical="center")

type MomentCell = tuple[datetime | str, str]
type Value = date | int | float | Decimal | str | MomentCell | None
type Column = tuple[str, int, str]


class CountedGateHour(TypedDict):
    start: datetime
    end: datetime
    energy_mwh: float | None


class CountedGateData(TypedDict):
    gate: str
    gate_at: datetime
    availability_limit_at: datetime
    forecast_slot_at: datetime | None
    energy_mwh: float | None
    reason: str | None
    hours: Sequence[CountedGateHour]
    forecast_id: NotRequired[int | None]
    forecast_version_id: NotRequired[int | None]
    forecast_basis: NotRequired[dict[str, Any] | None]


class CountedDayData(TypedDict):
    sale: CountedGateData
    plan: CountedGateData


class ComparisonDay(TypedDict):
    forecast_id: int | None
    forecast_version_id: NotRequired[int | None]
    forecast_basis: dict[str, Any] | None
    date: date
    forecast_slot_at: datetime | None
    measured_energy_mwh: float | None
    predicted_energy_mwh: float | None
    error_mwh: float | None
    hours: Sequence[DisplayedComparedHour]
    provisional_production: NotRequired[str]
    interval_mae_mw: NotRequired[float | None]
    matched_intervals: NotRequired[int]
    plan_comparison: NotRequired[PlanComparisonDay | None]
    counted_forecasts: NotRequired[CountedDayData | None]


class WorkbookPlanSummary(TypedDict):
    mode: PlanMode
    availability: PlanAvailability


class ComparisonWorkbookData(TypedDict):
    tenant_id: int
    workspace_name: str
    region_id: int
    plant_name: str
    timezone: str
    start_date: date
    end_date: date
    comparison_interval_minutes: int
    days: Sequence[ComparisonDay]
    plan_comparison: NotRequired[WorkbookPlanSummary]
    display_units: NotRequired[DisplayUnits | Mapping[str, Any]]


def _identity(data: ComparisonWorkbookData) -> ReportIdentity:
    return ReportIdentity(
        data["tenant_id"], data["workspace_name"], data["region_id"], data["plant_name"]
    )


def comparison_filename(data: ComparisonWorkbookData) -> str:
    kind = _("comparison")
    return f"{export_stem(_identity(data))}-{data['start_date']}-{data['end_date']}-{kind}.xlsx"


def _moment_cell(local: datetime, *, show_offset: bool = False) -> MomentCell:
    show_offset = show_offset or local.utcoffset() != local.replace(fold=1 - local.fold).utcoffset()
    wall_time = local.replace(tzinfo=None)
    if local.year < 1900:
        return (local if show_offset else wall_time).isoformat(), ""
    if show_offset:
        offset = local.isoformat()[len(wall_time.isoformat()) :]
        return wall_time, f'{_MOMENT}" (UTC{offset})"'
    return wall_time, _MOMENT


def _forecast_time(day: ComparisonDay, zone: ZoneInfo) -> MomentCell | None:
    slot = day["forecast_slot_at"]
    return _moment_cell(slot.astimezone(zone)) if slot is not None else None


def _slot_cell(slot: datetime | None, zone: ZoneInfo) -> MomentCell | None:
    return _moment_cell(slot.astimezone(zone)) if slot is not None else None


def _daily_rows(
    data: ComparisonWorkbookData,
    zone: ZoneInfo,
    units: DisplayUnits,
    *,
    automatic: bool,
    include_plan: bool,
    is_quarter: bool,
    has_counted_gates: bool = False,
) -> Iterator[tuple[Value, ...]]:
    scale = units.scale_mwh
    for day in data["days"]:
        plan = day.get("plan_comparison") if include_plan else None
        paired_plan = (
            plan if plan is not None and plan["forecast_hourly_mae_mwh"] is not None else None
        )
        if has_counted_gates:
            counted = day.get("counted_forecasts")
            sale = counted["sale"] if counted is not None else None
            plan_gate = counted["plan"] if counted is not None else None
            plan_scores: tuple[Value, ...] = (
                (
                    scale(plan["planned_energy_mwh"]) if plan else None,
                    scale(plan["forecast_error_mwh"]) if plan else None,
                    scale(plan["plan_error_mwh"]) if plan else None,
                    scale(paired_plan["forecast_hourly_mae_mwh"]) if paired_plan else None,
                    scale(plan["plan_hourly_mae_mwh"]) if plan else None,
                    paired_plan["matched_hours"]
                    if paired_plan
                    else (plan["matched_hours"] if plan else 0),
                )
                if include_plan
                else ()
            )
            yield (
                day["date"],
                scale(day["measured_energy_mwh"]),
                scale(day["predicted_energy_mwh"]),
                scale(day["error_mwh"]),
                scale(day.get("interval_mae_mw")),
                day.get("matched_intervals", 0),
                scale(sale["energy_mwh"]) if sale is not None else None,
                _slot_cell(sale["forecast_slot_at"], TIMEZONE) if sale is not None else None,
                scale(plan_gate["energy_mwh"]) if plan_gate is not None else None,
                _slot_cell(plan_gate["forecast_slot_at"], TIMEZONE)
                if plan_gate is not None
                else None,
                *plan_scores,
                _("Yes") if day.get("provisional_production", "none") != "none" else None,
                _forecast_time(day, zone),
            )
            continue
        totals = (
            day["date"],
            scale(day["measured_energy_mwh"]),
            scale(day["predicted_energy_mwh"]),
            *((scale(plan["planned_energy_mwh"]) if plan else None,) if include_plan else ()),
            scale(day["error_mwh"]),
        )
        if not automatic:
            yield *totals, _forecast_time(day, zone)
            continue
        if is_quarter:
            quarter_plan_scores: tuple[Value, ...] = (
                (
                    scale(paired_plan["forecast_hourly_mae_mwh"]) if paired_plan else None,
                    scale(plan["plan_hourly_mae_mwh"]) if plan else None,
                    paired_plan["matched_hours"]
                    if paired_plan
                    else (plan["matched_hours"] if plan else 0),
                )
                if include_plan
                else ()
            )
            yield (
                *totals,
                *((scale(plan["plan_error_mwh"]) if plan else None,) if include_plan else ()),
                scale(day.get("interval_mae_mw")),
                day.get("matched_intervals", 0),
                *quarter_plan_scores,
                _("Yes") if day.get("provisional_production", "none") != "none" else None,
                _forecast_time(day, zone),
            )
            continue
        yield (
            *totals,
            *((scale(plan["plan_error_mwh"]) if plan else None,) if include_plan else ()),
            scale(
                paired_plan["forecast_hourly_mae_mwh"]
                if paired_plan
                else day.get("interval_mae_mw")
            ),
            *((scale(plan["plan_hourly_mae_mwh"]) if plan else None,) if include_plan else ()),
            paired_plan["matched_hours"] if paired_plan else day.get("matched_intervals", 0),
            _("Yes") if day.get("provisional_production", "none") != "none" else None,
            _forecast_time(day, zone),
        )


def _hourly_rows(
    data: ComparisonWorkbookData,
    zone: ZoneInfo,
    units: DisplayUnits,
    *,
    automatic: bool,
    include_plan: bool,
) -> Iterator[tuple[Value, ...]]:
    scale = units.scale_mwh
    for day in data["days"]:
        slot = _forecast_time(day, zone)
        plan = day.get("plan_comparison") if include_plan else None
        plan_hours = {
            (hour["start"].astimezone(UTC), hour["end"].astimezone(UTC)): hour
            for hour in (plan["hours"] if plan else ())
        }
        forecast_hours = {
            (hour.start.astimezone(UTC), hour.end.astimezone(UTC)): hour for hour in day["hours"]
        }
        for key in sorted(forecast_hours.keys() | plan_hours.keys()):
            start, end = (moment.astimezone(zone) for moment in key)
            hour, plan_hour = forecast_hours.get(key), plan_hours.get(key)
            actual = hour.measured_energy_mwh if hour else None
            forecast = hour.predicted_energy_mwh if hour else None
            provisional = hour.provisional_production if hour else False
            planned = plan_hour["planned_energy_mwh"] if plan_hour else None
            if actual is None and plan_hour is not None:
                actual = plan_hour["actual_energy_mwh"]
                provisional = plan_hour["provisional_production"]
            crosses_transition = start.utcoffset() != end.utcoffset()
            forecast_difference = (
                hour.error_mwh
                if hour is not None
                else (plan_hour["forecast_error_mwh"] if plan_hour is not None else None)
            )
            plan_difference = plan_hour["plan_error_mwh"] if plan_hour is not None else None
            values = (
                _moment_cell(start, show_offset=crosses_transition),
                _moment_cell(end, show_offset=crosses_transition),
                scale(actual),
                scale(forecast),
                *((scale(planned),) if include_plan else ()),
                scale(forecast_difference),
            )
            yield (
                *values,
                *((scale(plan_difference),) if include_plan else ()),
                *((_("Yes") if provisional else None,) if automatic else ()),
                slot if hour else None,
            )


def _quarter_rows(
    data: ComparisonWorkbookData,
    zone: ZoneInfo,
    units: DisplayUnits,
    *,
    automatic: bool,
) -> Iterator[tuple[Value, ...]]:
    scale = units.scale_mwh
    for day in data["days"]:
        slot = _forecast_time(day, zone)
        for hour in day["hours"]:
            start = hour.start.astimezone(zone)
            end = hour.end.astimezone(zone)
            crosses_transition = start.utcoffset() != end.utcoffset()
            yield (
                _moment_cell(start, show_offset=crosses_transition),
                _moment_cell(end, show_offset=crosses_transition),
                scale(hour.measured_energy_mwh),
                scale(hour.predicted_energy_mwh),
                scale(hour.error_mwh),
                *((_("Yes") if hour.provisional_production else None,) if automatic else ()),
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
        header.font = _HEADER_FONT
        header.fill = _HEADER_FILL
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


def _plan_forecast_type(plan: PlanComparisonDay) -> str | None:
    if plan["forecast_issued_at"] is not None:
        return _("Issued")
    if plan["forecast_calculated_at"] is not None:
        return (
            _("Model forecast (settings assumed)")
            if plan["forecast_configuration_assumed"]
            else _("Model forecast")
        )
    return None


def _plan_rows(
    plan_entries: Sequence[tuple[PlanComparisonDay, CountedDayData | None]],
    zone: ZoneInfo,
    units: DisplayUnits,
    *,
    official: bool,
    priced: bool,
    automatic: bool,
    has_counted_gates: bool = False,
) -> Iterator[tuple[Value, ...]]:
    scale = units.scale_mwh
    for plan, counted in plan_entries:
        cutoff = _moment_cell(plan["comparison_cutoff_at"].astimezone(zone))
        if automatic and has_counted_gates:
            sale = counted["sale"] if counted is not None else None
            sale_hours = (
                {
                    (h["start"].astimezone(UTC), h["end"].astimezone(UTC)): h["energy_mwh"]
                    for h in sale["hours"]
                }
                if sale is not None
                else {}
            )
            sale_slot_cell = (
                _slot_cell(sale["forecast_slot_at"], zone) if sale is not None else None
            )
            plan_slot_cell = _slot_cell(plan["forecast_slot_at"], zone)
            forecast_type = _plan_forecast_type(plan)
            published = _slot_cell(plan["forecast_issued_at"], zone)
            calculated = _slot_cell(plan["forecast_calculated_at"], zone)
            for hour in plan["hours"]:
                start, end = hour["start"].astimezone(zone), hour["end"].astimezone(zone)
                sale_energy = sale_hours.get(
                    (hour["start"].astimezone(UTC), hour["end"].astimezone(UTC))
                )
                yield (
                    _moment_cell(start, show_offset=start.utcoffset() != end.utcoffset()),
                    scale(hour["planned_energy_mwh"]),
                    scale(hour["actual_energy_mwh"]),
                    scale(sale_energy),
                    scale(hour["forecast_energy_mwh"]),
                    scale(hour["deviation_reduction_mwh"]),
                    cutoff,
                    sale_slot_cell,
                    plan_slot_cell,
                    forecast_type,
                    published,
                    calculated,
                )
            continue
        if automatic:
            forecast_type = _plan_forecast_type(plan)
            published = _slot_cell(plan["forecast_issued_at"], zone)
            slot_cell = _slot_cell(plan["forecast_slot_at"], zone)
            calculated = _slot_cell(plan["forecast_calculated_at"], zone)
            for hour in plan["hours"]:
                start, end = hour["start"].astimezone(zone), hour["end"].astimezone(zone)
                yield (
                    _moment_cell(start, show_offset=start.utcoffset() != end.utcoffset()),
                    scale(hour["planned_energy_mwh"]),
                    scale(hour["actual_energy_mwh"]),
                    scale(hour["forecast_energy_mwh"]),
                    scale(hour["deviation_reduction_mwh"]),
                    cutoff,
                    forecast_type,
                    published,
                    slot_cell,
                    calculated,
                )
            continue
        slot = (
            plan["forecast_issued_at"] or plan["forecast_slot_at"]
            if official
            else plan["forecast_slot_at"]
        )
        reference = _slot_cell(slot, zone)
        for hour in plan["hours"]:
            start, end = hour["start"].astimezone(zone), hour["end"].astimezone(zone)
            row = (
                _moment_cell(start, show_offset=start.utcoffset() != end.utcoffset()),
                scale(hour["planned_energy_mwh"]),
                scale(hour["actual_energy_mwh"]),
                scale(hour["forecast_energy_mwh"]),
                scale(hour["deviation_reduction_mwh"]),
                cutoff,
                reference,
            )
            if priced:
                yield *row, hour["savings"], hour["currency"]
            else:
                yield row


def _plan_sheet(
    workbook: Workbook,
    data: ComparisonWorkbookData,
    zone: ZoneInfo,
    units: DisplayUnits,
    *,
    has_counted_gates: bool = False,
) -> None:
    plan_entries = [
        (plan, day.get("counted_forecasts"))
        for day in data["days"]
        if (plan := day.get("plan_comparison")) is not None
    ]
    if not plan_entries:
        return
    plans = [plan for plan, _ in plan_entries]
    summary = data.get("plan_comparison")
    automatic = summary is not None and summary["mode"] == "automatic"
    historical = summary is not None and summary["mode"] == "historical"
    official = plans[0]["source"] == "epias_first_kgup"
    if official:
        zone = TIMEZONE
    priced = (
        not official
        and not automatic
        and any(hour["savings"] is not None for plan in plans for hour in plan["hours"])
    )
    if official:
        title = _("First KGÜP simulation") if historical else _("First KGÜP")
    else:
        title = _("Plan simulation") if historical else _("Submitted plan")
    sheet = workbook.create_sheet(title)
    energy_unit = {"unit": units.energy}
    energy_format = units.excel_hourly_format
    if automatic and has_counted_gates:
        columns: list[Column] = [
            (_("Hour starting"), 34, ""),
            (_("First plan (KGÜP) (%(unit)s)") % energy_unit, 26, energy_format),
            (_("Actual (%(unit)s)") % energy_unit, 20, energy_format),
            (_("Forecast at sale · 12:30 (%(unit)s)") % energy_unit, 30, energy_format),
            (
                _("Forecast at plan submission · 15:30 (%(unit)s)") % energy_unit,
                36,
                energy_format,
            ),
            (_("Reduction in deviation (%(unit)s)") % energy_unit, 29, energy_format),
            (_("Comparison cutoff"), 34, ""),
            (_("Sale forecast time"), 34, ""),
            (_("Plan submission forecast time"), 34, ""),
            (_("Forecast type"), 42, ""),
            (_("Forecast publication time"), 34, ""),
            (_("Calculation time"), 34, ""),
        ]
    elif automatic:
        columns = [
            (_("Hour starting"), 34, ""),
            (_("First KGÜP (%(unit)s)") % energy_unit, 22, energy_format),
            (_("Actual (%(unit)s)") % energy_unit, 20, energy_format),
            (_("Pyracast (%(unit)s)") % energy_unit, 28, energy_format),
            (_("Reduction in deviation (%(unit)s)") % energy_unit, 29, energy_format),
            (_("Comparison cutoff"), 34, ""),
            (_("Forecast type"), 42, ""),
            (_("Forecast publication time"), 34, ""),
            (_("Forecast time"), 34, ""),
            (_("Calculation time"), 34, ""),
        ]
    else:
        columns = [
            (_("Hour starting"), 34, ""),
            (
                _("First KGÜP (%(unit)s)") % energy_unit
                if official
                else _("Plant plan (%(unit)s)") % energy_unit,
                22,
                energy_format,
            ),
            (_("Actual (%(unit)s)") % energy_unit, 20, energy_format),
            (
                _("Simulated forecast (%(unit)s)") % energy_unit
                if historical
                else _("Pyracast (%(unit)s)") % energy_unit,
                28,
                energy_format,
            ),
            (_("Reduction in deviation (%(unit)s)") % energy_unit, 29, energy_format),
            (_("Comparison cutoff") if official else _("Plan submission time"), 34, ""),
            (
                _("Forecast publication time")
                if official and not historical
                else _("Forecast time"),
                34,
                "",
            ),
        ]
        if priced:
            columns.extend(
                [(_("Estimated cost reduction"), 28, "#,##0.00"), (_("Currency"), 14, "")]
            )
    _sheet(
        sheet,
        "PlantPlanComparison",
        columns,
        _plan_rows(
            plan_entries,
            zone,
            units,
            official=official,
            priced=priced,
            automatic=automatic,
            has_counted_gates=has_counted_gates,
        ),
    )
    if official and any(not plan["measurement_basis_matches"] for plan in plans):
        reduction_col = get_column_letter(6 if (automatic and has_counted_gates) else 5)
        sheet[f"{reduction_col}1"].comment = Comment(
            _("Deviation requires a verified common metering basis and all three hourly values."),
            "Pyracast",
        )
    if historical or automatic:
        comment_column = 9 if automatic else 7
        first_row = 2
        for plan in plans:
            calculated = plan["forecast_calculated_at"]
            if plan["hours"] and calculated is not None:
                when = calculated.astimezone(zone).isoformat(sep=" ", timespec="minutes")
                note = _("Simulation calculated on %(moment)s.") % {"moment": when}
                if plan["forecast_configuration_assumed"]:
                    note += " " + _("Uses plant settings approved after the forecast time.")
                sheet.cell(first_row, comment_column).comment = Comment(note, "Pyracast")
            first_row += len(plan["hours"])


def _forecast_type(basis: Mapping[str, object]) -> str:
    if not basis["simulated"]:
        return _("Issued")
    return (
        _("Model forecast (settings assumed)")
        if basis["configuration_assumed"]
        else _("Model forecast")
    )


def _basis_rows(
    data: ComparisonWorkbookData, zone: ZoneInfo, units: DisplayUnits
) -> Iterator[tuple[Value, ...]]:
    for day in data["days"]:
        day_key = (day["forecast_id"], day.get("forecast_version_id"))
        choices: list[tuple[str, datetime | None, dict[str, Any] | None]] = [
            (_("Daily comparison"), day["forecast_slot_at"], day["forecast_basis"])
        ]
        counted = day.get("counted_forecasts")
        if counted is not None:
            for gate, label in (
                (counted["sale"], _("Forecast at sale · 12:30")),
                (counted["plan"], _("Forecast at plan submission · 15:30")),
            ):
                if (gate.get("forecast_id"), gate.get("forecast_version_id")) != day_key:
                    choices.append((label, gate["forecast_slot_at"], gate.get("forecast_basis")))
        else:
            plan = day.get("plan_comparison")
            if plan and (plan["forecast_id"], plan.get("forecast_version_id")) != day_key:
                choices.append(
                    (_("Plan comparison"), plan["forecast_slot_at"], plan["forecast_basis"])
                )
        for label, slot, basis in choices:
            if not basis or not slot:
                continue
            yield (
                day["date"],
                label,
                _moment_cell(slot.astimezone(zone)),
                _forecast_type(basis),
                units.scale_mwh(basis["panel_capacity_mwp"]),
                units.scale_mwh(basis["limit_mw"]),
                limit_label(basis["limit_kind"]) if basis["limit_kind"] else None,
                str(MeasurementBasis(basis["measurement_basis"]).label),
                date.fromisoformat(basis["history_from"]) if basis["history_from"] else None,
                date.fromisoformat(basis["history_through"]) if basis["history_through"] else None,
                basis["meter_days"],
            )


def _basis_sheet(
    workbook: Workbook, data: ComparisonWorkbookData, zone: ZoneInfo, units: DisplayUnits
) -> None:
    identity = _identity(data)
    period = f"{data['start_date']}\u2013{data['end_date']}"
    workbook.properties.creator = workbook.properties.lastModifiedBy = "Pyracast"
    workbook.properties.title = workbook_heading(identity, " " + period)
    sheet = workbook.create_sheet(_("Forecast basis"))
    for index, (label, text) in enumerate(
        (
            (_("Workspace"), identity.workspace_label),
            (_("Plant"), identity.plant_label),
            (_("Period"), period),
            (_("Time zone"), data["timezone"]),
            (_("Unit"), units.energy),
        ),
        1,
    ):
        sheet.cell(index, 1, label).font = Font(bold=True)
        sheet.merge_cells(start_row=index, end_row=index, start_column=2, end_column=6)
        cell = sheet.cell(index, 2, text)
        cell.data_type = "s"
        cell.alignment = _WRAP
        sheet.row_dimensions[index].height = 18 * (1 + len(text) // 80)
    _sheet(
        sheet,
        "ForecastBasis",
        (
            (_("Date"), 18, _DATE),
            (_("Applies to"), 26, ""),
            (_("Forecast time"), 34, ""),
            (_("Forecast type"), 42, ""),
            (_("Panel capacity (%(unit)s)") % {"unit": units.dc_power}, 22, "General"),
            (_("Power limit (%(unit)s)") % {"unit": units.power}, 22, "General"),
            (_("Limit basis"), 26, ""),
            (_("Meter point"), 34, ""),
            (_("History from"), 20, _DATE),
            (_("History through"), 20, _DATE),
            (_("Measured history days"), 22, "0"),
        ),
        _basis_rows(data, zone, units),
        header_row=7,
    )


def _daily_columns(
    units: DisplayUnits,
    *,
    automatic: bool,
    include_plan: bool,
    is_quarter: bool,
    has_counted_gates: bool = False,
) -> tuple[Column, ...]:
    energy_unit = {"unit": units.energy}
    power_unit = {"unit": units.power}
    summary_format = units.excel_summary_format
    if has_counted_gates:
        ordinary_scores: tuple[Column, ...] = (
            (
                (
                    _("Pyracast average 15-minute error (%(unit)s)") % power_unit,
                    26,
                    summary_format,
                ),
                (_("Quarter hours compared"), 18, "0"),
            )
            if is_quarter
            else (
                (_("Pyracast average hourly error (%(unit)s)") % power_unit, 24, summary_format),
                (_("Hours compared"), 16, "0"),
            )
        )
        paired_columns: tuple[Column, ...] = (
            (
                (_("First plan (KGÜP) (%(unit)s)") % energy_unit, 26, summary_format),
                (_("Plan submission \u2212 actual (%(unit)s)") % energy_unit, 30, summary_format),
                (_("Plan \u2212 actual (%(unit)s)") % energy_unit, 27, summary_format),
                (
                    _("Plan submission average hourly error (%(unit)s)") % power_unit,
                    30,
                    summary_format,
                ),
                (
                    _("Plant plan average hourly error (%(unit)s)") % power_unit,
                    24,
                    summary_format,
                ),
                (_("Plan hours compared"), 18, "0"),
            )
            if include_plan
            else ()
        )
        return (
            (_("Date"), 15, _DATE),
            (_("Actual (%(unit)s)") % energy_unit, 20, summary_format),
            (_("Pyracast (%(unit)s)") % energy_unit, 20, summary_format),
            (_("Pyracast \u2212 actual (%(unit)s)") % energy_unit, 29, summary_format),
            *ordinary_scores,
            (_("Forecast at sale · 12:30 (%(unit)s)") % energy_unit, 30, summary_format),
            (_("Sale forecast time"), 34, ""),
            (_("Forecast at plan submission · 15:30 (%(unit)s)") % energy_unit, 36, summary_format),
            (_("Plan submission forecast time"), 34, ""),
            *paired_columns,
            (_("Provisional"), 14, ""),
            (_("Forecast time"), 34, ""),
        )
    daily_plan_column = (
        ((_("Plant plan (KGÜP), %(unit)s") % energy_unit, 26, summary_format),)
        if include_plan
        else ()
    )
    daily_plan_difference = (
        ((_("Plan \u2212 actual (%(unit)s)") % energy_unit, 27, summary_format),)
        if include_plan
        else ()
    )
    if is_quarter:
        daily_scores: tuple[Column, ...] = (
            (_("Pyracast average 15-minute error (%(unit)s)") % power_unit, 26, summary_format),
            (_("Quarter hours compared"), 18, "0"),
            *(
                (
                    (
                        _("Pyracast average hourly error (%(unit)s)") % power_unit,
                        24,
                        summary_format,
                    ),
                    (
                        _("Plant plan average hourly error (%(unit)s)") % power_unit,
                        24,
                        summary_format,
                    ),
                    (_("Hours compared"), 16, "0"),
                )
                if include_plan
                else ()
            ),
            (_("Provisional"), 14, ""),
        )
    else:
        daily_scores = (
            (_("Pyracast average hourly error (%(unit)s)") % power_unit, 24, summary_format),
            *(
                (
                    (
                        _("Plant plan average hourly error (%(unit)s)") % power_unit,
                        24,
                        summary_format,
                    ),
                )
                if include_plan
                else ()
            ),
            (_("Hours compared"), 16, "0"),
            (_("Provisional"), 14, ""),
        )
    return (
        (_("Date"), 15, _DATE),
        (_("Actual (%(unit)s)") % energy_unit, 20, summary_format),
        (_("Pyracast (%(unit)s)") % energy_unit, 20, summary_format),
        *daily_plan_column,
        (_("Pyracast \u2212 actual (%(unit)s)") % energy_unit, 29, summary_format),
        *daily_plan_difference,
        *(daily_scores if automatic else ()),
        (_("Forecast time"), 34, ""),
    )


def _hourly_columns(
    units: DisplayUnits, *, automatic: bool, include_plan: bool
) -> tuple[Column, ...]:
    energy_unit = {"unit": units.energy}
    hourly_format = units.excel_hourly_format
    hourly_plan_column = (
        ((_("Plant plan (KGÜP), %(unit)s") % energy_unit, 26, hourly_format),)
        if include_plan
        else ()
    )
    hourly_plan_difference = (
        ((_("Plan \u2212 actual (%(unit)s)") % energy_unit, 27, hourly_format),)
        if include_plan
        else ()
    )
    return (
        (_("Start"), 34, ""),
        (_("End"), 34, ""),
        (_("Actual (%(unit)s)") % energy_unit, 20, hourly_format),
        (_("Pyracast (%(unit)s)") % energy_unit, 20, hourly_format),
        *hourly_plan_column,
        (_("Pyracast \u2212 actual (%(unit)s)") % energy_unit, 29, hourly_format),
        *hourly_plan_difference,
        *(((_("Provisional"), 14, ""),) if automatic else ()),
        (_("Forecast time"), 34, ""),
    )


def _quarter_columns(units: DisplayUnits, *, automatic: bool) -> tuple[Column, ...]:
    energy_unit = {"unit": units.energy}
    hourly_format = units.excel_hourly_format
    return (
        (_("Start"), 34, ""),
        (_("End"), 34, ""),
        (_("Actual (%(unit)s)") % energy_unit, 20, hourly_format),
        (_("Pyracast (%(unit)s)") % energy_unit, 20, hourly_format),
        (_("Pyracast \u2212 actual (%(unit)s)") % energy_unit, 29, hourly_format),
        *(((_("Provisional"), 14, ""),) if automatic else ()),
        (_("Forecast time"), 34, ""),
    )


def comparison_workbook(data: ComparisonWorkbookData) -> bytes:
    units = DisplayUnits.from_payload(data.get("display_units"))
    is_quarter = data["comparison_interval_minutes"] == 15
    workbook = Workbook()
    daily = cast(Worksheet, workbook.active)
    daily.title = _("Daily comparison")
    zone = ZoneInfo(data["timezone"])
    summary = data.get("plan_comparison")
    mode = summary["mode"] if summary is not None else "live"
    automatic = mode == "automatic"
    include_plan = (
        summary is not None
        and automatic
        and summary["availability"] == "available"
        and any(day.get("plan_comparison") is not None for day in data["days"])
    )
    has_counted_gates = automatic and any(
        day.get("counted_forecasts") is not None for day in data["days"]
    )
    _sheet(
        daily,
        "DailyComparison",
        _daily_columns(
            units,
            automatic=automatic,
            include_plan=include_plan,
            is_quarter=is_quarter,
            has_counted_gates=has_counted_gates,
        ),
        _daily_rows(
            data,
            zone,
            units,
            automatic=automatic,
            include_plan=include_plan,
            is_quarter=is_quarter,
            has_counted_gates=has_counted_gates,
        ),
    )
    if is_quarter:
        intervals_sheet = workbook.create_sheet(_("15-minute comparison"))
        _sheet(
            intervals_sheet,
            "QuarterComparison",
            _quarter_columns(units, automatic=automatic),
            _quarter_rows(data, zone, units, automatic=automatic),
        )
    else:
        hourly = workbook.create_sheet(_("Hourly comparison"))
        hourly_include_plan = include_plan and not has_counted_gates
        _sheet(
            hourly,
            "HourlyComparison",
            _hourly_columns(units, automatic=automatic, include_plan=hourly_include_plan),
            _hourly_rows(data, zone, units, automatic=automatic, include_plan=hourly_include_plan),
        )
    if not automatic or is_quarter or has_counted_gates:
        _plan_sheet(workbook, data, zone, units, has_counted_gates=has_counted_gates)
    _basis_sheet(workbook, data, zone, units)
    output = BytesIO()
    workbook.save(output)
    return output.getvalue()
