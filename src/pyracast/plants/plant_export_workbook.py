from collections.abc import Iterator
from datetime import datetime
from io import BytesIO
from typing import IO
from zoneinfo import ZoneInfo

from django.utils.translation import gettext as _
from openpyxl import Workbook
from openpyxl.cell.cell import WriteOnlyCell
from openpyxl.utils import get_column_letter

from pyracast.plants.display_units import DisplayUnits
from pyracast.plants.excel import (
    DATE_FORMAT,
    LABEL_FONT,
    MOMENT_FORMAT,
    SECTION_FONT,
    TIME_FORMAT,
    WRAP_ALIGNMENT,
    CellValue,
    Column,
    configure_print,
    finite_float,
    finite_scaled,
    moment_cell,
    new_workbook,
    write_only_cell,
    write_only_header_cell,
    write_only_table_sheet,
)
from pyracast.plants.plant_export import (
    ExportDay,
    ExportInterval,
    ExportOutage,
    PlantExportData,
)
from pyracast.plants.report_identity import ReportIdentity, export_stem, safe_text, workbook_heading


def _identity(data: PlantExportData) -> ReportIdentity:
    return ReportIdentity(data.tenant_id, data.workspace_name, data.region_id, data.plant_name)


def plant_export_filename(data: PlantExportData) -> str:
    kind = _("data")
    stem = export_stem(_identity(data))
    if data.start_date is not None and data.end_date is not None:
        return f"{stem}-{data.start_date}-{data.end_date}-{kind}.xlsx"
    return f"{stem}-{kind}.xlsx"


def _interval_note(item: ExportInterval) -> str | None:
    parts: list[str] = []
    if item.outage:
        parts.append(_("Outage"))
    if item.curtailed:
        parts.append(_("Curtailed"))
    if item.provisional:
        parts.append(_("Provisional"))
    if item.calculated_afterwards:
        parts.append(_("Calculated afterwards"))
    return "; ".join(parts) if parts else None


def _day_note(day: ExportDay) -> str | None:
    if not day.intervals:
        return "; ".join((_("No data"), _("Outage"))) if day.has_outage else _("No data")
    parts: list[str] = []
    if day.is_today:
        if day.has_production:
            parts.append(_("So far"))
    elif day.is_past:
        if not day.has_production:
            parts.append(_("No production"))
        elif day.production_mwh is None:
            parts.append(_("Incomplete production"))
    if not day.has_forecast:
        parts.append(_("No forecast"))
    if day.has_unknown_outage:
        parts.append(_("Outage effect unknown"))
    elif day.has_outage:
        parts.append(_("Outage"))
    if day.provisional:
        parts.append(_("Provisional"))
    if day.calculated_afterwards:
        parts.append(_("Calculated afterwards"))
    return "; ".join(parts) if parts else None


def _has_dst_offset(intervals: Iterator[ExportInterval], zone: ZoneInfo) -> bool:
    for item in intervals:
        start = item.start.astimezone(zone)
        end = item.end.astimezone(zone)
        if (
            start.utcoffset() != end.utcoffset()
            or start.utcoffset() != start.replace(fold=1 - start.fold).utcoffset()
            or end.utcoffset() != end.replace(fold=1 - end.fold).utcoffset()
        ):
            return True
    return False


def _interval_columns(
    units: DisplayUnits, *, show_plan: bool, show_note: bool, wide_time: bool
) -> tuple[Column, ...]:
    energy_unit = {"unit": units.energy}
    hourly_format = units.excel_hourly_format
    return (
        (_("Date"), 12, DATE_FORMAT),
        (_("Start"), 26 if wide_time else 18, ""),
        (_("End"), 20 if wide_time else 10, ""),
        (_("Production (%(unit)s)") % energy_unit, 16, hourly_format),
        (_("Forecast (%(unit)s)") % energy_unit, 18, hourly_format),
        *(((_("Plan (%(unit)s)") % energy_unit, 16, hourly_format),) if show_plan else ()),
        *(((_("Note"), 24, ""),) if show_note else ()),
    )


def _interval_rows(
    intervals: Iterator[ExportInterval],
    units: DisplayUnits,
    zone: ZoneInfo,
    *,
    show_plan: bool,
    show_note: bool,
) -> Iterator[tuple[CellValue, ...]]:
    for item in intervals:
        start = item.start.astimezone(zone)
        end = item.end.astimezone(zone)
        crosses = start.utcoffset() != end.utcoffset()
        yield (
            item.day,
            moment_cell(start, show_offset=crosses, time_format=MOMENT_FORMAT),
            moment_cell(end, show_offset=crosses, time_format=TIME_FORMAT),
            finite_scaled(units, item.actual_mwh),
            finite_scaled(units, item.forecast_mwh),
            *((finite_scaled(units, item.plan_mwh),) if show_plan else ()),
            *((_interval_note(item),) if show_note else ()),
        )


def _daily_columns(units: DisplayUnits, *, show_plan: bool, show_note: bool) -> tuple[Column, ...]:
    energy_unit = {"unit": units.energy}
    summary_format = units.excel_summary_format
    return (
        (_("Date"), 12, DATE_FORMAT),
        (_("Production (%(unit)s)") % energy_unit, 16, summary_format),
        (_("Forecast (%(unit)s)") % energy_unit, 18, summary_format),
        *(((_("Plan (%(unit)s)") % energy_unit, 16, summary_format),) if show_plan else ()),
        *(((_("Note"), 28, ""),) if show_note else ()),
    )


def _daily_rows(
    data: PlantExportData, *, show_plan: bool, show_note: bool
) -> Iterator[tuple[CellValue, ...]]:
    units = data.display_units
    for day in data.days:
        yield (
            day.date,
            finite_scaled(units, day.production_mwh),
            finite_scaled(units, day.forecast_mwh),
            *((finite_scaled(units, day.plan_mwh),) if show_plan else ()),
            *((_day_note(day),) if show_note else ()),
        )


def _outage_kind_label(kind: str) -> str:
    return {
        "inverter": _("Inverter"),
        "panels": _("Panels"),
        "maintenance": _("Maintenance"),
        "grid": _("Grid"),
        "price": _("Price"),
        "other": _("Other"),
        "multiple": _("Multiple"),
    }.get(kind, kind)


def _outage_status_label(status: str) -> str:
    return {
        "planned": _("Planned"),
        "active": _("Active"),
        "resolved": _("Resolved"),
        "cancelled": _("Cancelled"),
    }.get(status, status)


def _outage_effect_label(effect: str) -> str:
    return {
        "plant_stopped": _("Plant stopped"),
        "stations_out": _("Inverter stations out"),
        "reduced_capacity": _("Less panel capacity in service"),
        "unknown": _("Effect unknown"),
    }.get(effect, effect)


def _outage_columns(units: DisplayUnits) -> tuple[Column, ...]:
    return (
        (_("Title"), 26, ""),
        (_("Type"), 14, ""),
        (_("Status"), 14, ""),
        (_("Start"), 22, ""),
        (_("End"), 22, ""),
        (_("Effect"), 24, ""),
        (_("Stations out"), 18, ""),
        (_("Panels in service (%(unit)s)") % {"unit": units.dc_power}, 22, ""),
        (_("Notes"), 36, ""),
    )


def _outage_moment(moment: datetime | None, other: datetime | None, zone: ZoneInfo) -> CellValue:
    if moment is None:
        return None
    local = moment.astimezone(zone)
    crosses = other is not None and local.utcoffset() != other.astimezone(zone).utcoffset()
    return moment_cell(local, show_offset=crosses, time_format=MOMENT_FORMAT)


def _outage_rows(
    outages: tuple[ExportOutage, ...], units: DisplayUnits, zone: ZoneInfo
) -> Iterator[tuple[CellValue, ...]]:
    for outage in outages:
        yield (
            outage.title or None,
            _outage_kind_label(outage.kind),
            _outage_status_label(outage.status),
            _outage_moment(outage.starts_at, outage.ends_at, zone),
            _outage_moment(outage.ends_at, outage.starts_at, zone),
            _outage_effect_label(outage.effect),
            ", ".join(str(station) for station in outage.stations_out) or None,
            finite_float(outage.available_dc_mw, scale=units.scale),
            outage.notes or None,
        )


def _basis_label(basis: str | None) -> str | None:
    if basis is None:
        return None
    return {
        "net_export": _("Net export"),
        "ac_generation": _("AC generation"),
    }.get(basis, basis)


def _mounting_label(mounting: str | None) -> str | None:
    if mounting is None:
        return None
    return {
        "fixed": _("Fixed"),
        "tracking": _("Tracking"),
        "dual_axis": _("Dual-axis"),
        "multiple_arrays": _("Multiple arrays"),
        "other": _("Other"),
    }.get(mounting, mounting)


def _licence_label(licence_kind: str) -> str:
    return {
        "licensed": _("Licensed"),
        "unlicensed": _("Unlicensed"),
    }.get(licence_kind, licence_kind)


def _seller_label(seller: str, seller_other: str | None) -> str:
    if seller == "other" and seller_other:
        return seller_other
    return {
        "self": _("Plant's own company"),
        "aggregator": _("Aggregator"),
        "incumbent_supplier": _("Incumbent supplier"),
        "none": _("None"),
        "other": _("Other"),
    }.get(seller, seller)


def _scheme_label(scheme: str | None) -> str | None:
    if scheme is None:
        return None
    return {
        "market": _("Market"),
        "yekdem": "YEKDEM",
        "yeka": "YEKA",
        "unlicensed_purchase": _("Unlicensed surplus purchase"),
        "other": _("Other"),
    }.get(scheme, scheme)


def _write_plant_sheet(workbook: Workbook, data: PlantExportData, zone: ZoneInfo) -> None:
    units = data.display_units
    identity = _identity(data)
    sheet = workbook.create_sheet(_("Plant"))
    configure_print(sheet)
    for col, width in enumerate((24, 24, 22, 20, 18, 18), 1):
        sheet.column_dimensions[get_column_letter(col)].width = width

    period = (
        f"{data.start_date}\u2013{data.end_date}"
        if data.start_date is not None and data.end_date is not None
        else _("No data")
    )
    interval_label = _("15 minutes") if data.forecast_interval_minutes == 15 else _("Hourly")
    market_code_text = None
    if data.market_code is not None:
        market_code_text = (
            f"{data.market_code.registered_name} \u00b7 {data.market_code.code}"
            if data.market_code.registered_name
            else data.market_code.code
        )
    facts: list[tuple[str, CellValue, str]] = [
        (_("Workspace"), identity.workspace_label, ""),
        (_("Plant"), identity.plant_label, ""),
        (_("Period"), period, ""),
        (_("Prepared on"), data.evaluated_at.astimezone(zone).date(), DATE_FORMAT),
        (_("Latitude"), finite_float(data.latitude), ""),
        (_("Longitude"), finite_float(data.longitude), ""),
        (_("Time zone"), data.timezone, ""),
        (_("Meter point"), _basis_label(data.measurement_basis), ""),
        (_("Forecast interval"), interval_label, ""),
        (_("Production start"), data.production_start, DATE_FORMAT),
    ]
    if market_code_text is not None:
        facts.append(("EIC", market_code_text, ""))

    for label, value, number_format in facts:
        label_cell = WriteOnlyCell(sheet, safe_text(label))
        label_cell.data_type = "s"
        label_cell.font = LABEL_FONT
        label_cell.alignment = WRAP_ALIGNMENT
        sheet.append([label_cell, write_only_cell(sheet, value, number_format)])

    if data.capacity_steps:
        sheet.append([])
        section = WriteOnlyCell(sheet, safe_text(_("Capacity history")))
        section.data_type = "s"
        section.font = SECTION_FONT
        sheet.append([section])
        cap_headers = (
            _("Effective from"),
            _("Panel capacity (%(unit)s)") % {"unit": units.dc_power},
            _("Inverter capacity (%(unit)s)") % {"unit": units.ac_power},
            _("Export limit (%(unit)s)") % {"unit": units.power},
            _("Inverter stations"),
            _("Mounting"),
        )
        sheet.append([write_only_header_cell(sheet, heading) for heading in cap_headers])
        for step in data.capacity_steps:
            sheet.append(
                [
                    write_only_cell(sheet, step.first_day, DATE_FORMAT),
                    write_only_cell(sheet, finite_float(step.dc_capacity_mw, scale=units.scale)),
                    write_only_cell(
                        sheet, finite_float(step.inverter_capacity_mw, scale=units.scale)
                    ),
                    write_only_cell(sheet, finite_float(step.export_limit_mw, scale=units.scale)),
                    write_only_cell(sheet, step.inverter_station_count, "0"),
                    write_only_cell(sheet, _mounting_label(step.mounting)),
                ]
            )

    if data.regime_steps:
        sheet.append([])
        section = WriteOnlyCell(sheet, safe_text(_("Licence and sales")))
        section.data_type = "s"
        section.font = SECTION_FONT
        sheet.append([section])
        regime_headers = (
            _("Effective from"),
            _("Licence"),
            _("Seller"),
            _("Support scheme"),
            _("Scheme ends on"),
        )
        sheet.append([write_only_header_cell(sheet, heading) for heading in regime_headers])
        for regime in data.regime_steps:
            sheet.append(
                [
                    write_only_cell(sheet, regime.first_day, DATE_FORMAT),
                    write_only_cell(sheet, _licence_label(regime.licence_kind)),
                    write_only_cell(sheet, _seller_label(regime.seller, regime.seller_other)),
                    write_only_cell(sheet, _scheme_label(regime.scheme)),
                    write_only_cell(sheet, regime.scheme_ends_on, DATE_FORMAT),
                ]
            )


def write_plant_export_workbook(data: PlantExportData, target: IO[bytes]) -> None:
    units = data.display_units
    zone = ZoneInfo(data.timezone)
    identity = _identity(data)
    suffix = (
        f" {data.start_date}\u2013{data.end_date}"
        if data.start_date is not None and data.end_date is not None
        else ""
    )
    workbook = new_workbook(title=workbook_heading(identity, suffix), write_only=True)

    show_plan = data.has_plan
    show_interval_note = any(
        _interval_note(item) is not None for day in data.days for item in day.intervals
    )
    wide_time = _has_dst_offset((item for day in data.days for item in day.intervals), zone)
    intro_lines = [
        _(
            "Forecast (%(unit)s): past days show the morning-before forecast; "
            "today and later show the latest forecast."
        )
        % {"unit": units.energy}
    ]
    if data.quarter_hours_omitted:
        intro_lines.append(_("Quarter-hour values are included for ranges up to 366 days."))
    write_only_table_sheet(
        workbook,
        _("Hours"),
        _interval_columns(
            units, show_plan=show_plan, show_note=show_interval_note, wide_time=wide_time
        ),
        _interval_rows(
            (item for day in data.days for item in day.intervals),
            units,
            zone,
            show_plan=show_plan,
            show_note=show_interval_note,
        ),
        intro_lines=intro_lines,
    )

    if data.has_quarter_intervals:
        show_quarter_note = any(
            _interval_note(item) is not None for day in data.days for item in day.quarter_intervals
        )
        wide_quarter_time = _has_dst_offset(
            (item for day in data.days for item in day.quarter_intervals), zone
        )
        write_only_table_sheet(
            workbook,
            _("15 minutes"),
            _interval_columns(
                units, show_plan=False, show_note=show_quarter_note, wide_time=wide_quarter_time
            ),
            _interval_rows(
                (item for day in data.days for item in day.quarter_intervals),
                units,
                zone,
                show_plan=False,
                show_note=show_quarter_note,
            ),
        )

    show_day_note = any(_day_note(day) is not None for day in data.days)
    write_only_table_sheet(
        workbook,
        _("Daily"),
        _daily_columns(units, show_plan=show_plan, show_note=show_day_note),
        _daily_rows(data, show_plan=show_plan, show_note=show_day_note),
    )

    write_only_table_sheet(
        workbook,
        _("Outages"),
        _outage_columns(units),
        _outage_rows(data.outages, units, zone),
        landscape=True,
    )

    _write_plant_sheet(workbook, data, zone)
    workbook.save(target)


def plant_export_workbook(data: PlantExportData) -> bytes:
    output = BytesIO()
    write_plant_export_workbook(data, output)
    return output.getvalue()
