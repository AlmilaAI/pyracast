from collections.abc import Iterator
from datetime import datetime
from decimal import Decimal
from typing import IO
from zoneinfo import ZoneInfo

from django.utils.translation import gettext as _
from django.utils.translation import pgettext

from pyracast.plants.display_units import DisplayUnits
from pyracast.plants.plant_export import (
    ExportDay,
    ExportInterval,
    ExportOutage,
    PlantExportData,
)
from pyracast.plants.report_identity import (
    ReportIdentity,
    export_stem,
    time_zone_label,
    workbook_heading,
)
from pyracast.xlsx import (
    CellValue,
    Column,
    ColumnKind,
    FactRow,
    FactsSheet,
    Sheet,
    TableBlock,
    TableSheet,
    Workbook,
    clock_time,
    day,
    integer,
    moment,
    number,
    render,
    render_to,
    text,
)


def _identity(data: PlantExportData) -> ReportIdentity:
    return ReportIdentity(data.tenant_id, data.workspace_name, data.region_id, data.plant_name)


def plant_export_filename(data: PlantExportData) -> str:
    kind = _("data")
    stem = export_stem(_identity(data))
    if data.start_date is not None and data.end_date is not None:
        return f"{stem}-{data.start_date}-{data.end_date}-{kind}.xlsx"
    return f"{stem}-{kind}.xlsx"


def _scaled_decimal(units: DisplayUnits, value: Decimal | None, *, decimals: int) -> CellValue:
    return number(units.scale_decimal_mwh(value), decimals=decimals)


def _scaled_power(units: DisplayUnits, value: float | None) -> CellValue:
    if value is None:
        return number(None)
    return number(value * units.scale, decimals=units.summary_decimals)


def _interval_note(item: ExportInterval) -> str | None:
    parts: list[str] = []
    if item.outage:
        parts.append(_("Outage"))
    if item.curtailed:
        parts.append(_("Curtailed"))
    if item.provisional:
        parts.append(_("Provisional"))
    if item.calculated_afterwards:
        parts.append(_("Model forecast"))
    return "; ".join(parts) if parts else None


def _day_note(day_row: ExportDay) -> str | None:
    if not day_row.intervals:
        return "; ".join((_("No data"), _("Outage"))) if day_row.has_outage else _("No data")
    parts: list[str] = []
    if day_row.is_today:
        if day_row.has_production:
            parts.append(_("So far"))
    elif day_row.is_past:
        if not day_row.has_production:
            parts.append(_("No production"))
        elif day_row.production_mwh is None:
            parts.append(_("Incomplete production"))
    if not day_row.has_forecast:
        parts.append(_("No forecast"))
    if day_row.has_unknown_outage:
        parts.append(_("Outage effect unknown"))
    elif day_row.has_outage:
        parts.append(_("Outage"))
    if day_row.provisional:
        parts.append(_("Provisional"))
    if day_row.calculated_afterwards:
        parts.append(_("Model forecast"))
    return "; ".join(parts) if parts else None


def _interval_columns(
    units: DisplayUnits, *, show_plan: bool, show_note: bool
) -> tuple[Column, ...]:
    energy_unit = {"unit": units.energy}
    decimals = units.hourly_decimals
    return (
        Column(_("Date"), ColumnKind.DAY),
        Column(_("Start"), ColumnKind.TIME),
        Column(_("End"), ColumnKind.TIME),
        Column(_("Production (%(unit)s)") % energy_unit, ColumnKind.NUMBER, decimals=decimals),
        Column(_("Forecast (%(unit)s)") % energy_unit, ColumnKind.NUMBER, decimals=decimals),
        *(
            (Column(_("Plan (%(unit)s)") % energy_unit, ColumnKind.NUMBER, decimals=decimals),)
            if show_plan
            else ()
        ),
        *((Column(_("Note"), ColumnKind.TEXT),) if show_note else ()),
    )


def _interval_rows(
    intervals: Iterator[ExportInterval],
    units: DisplayUnits,
    zone: ZoneInfo,
    *,
    show_plan: bool,
    show_note: bool,
) -> Iterator[tuple[CellValue, ...]]:
    decimals = units.hourly_decimals
    for item in intervals:
        start = item.start.astimezone(zone)
        end = item.end.astimezone(zone)
        crosses = start.utcoffset() != end.utcoffset()
        yield (
            day(item.day),
            clock_time(start, show_offset=crosses),
            clock_time(end, show_offset=crosses),
            _scaled_decimal(units, item.actual_mwh, decimals=decimals),
            _scaled_decimal(units, item.forecast_mwh, decimals=decimals),
            *((_scaled_decimal(units, item.plan_mwh, decimals=decimals),) if show_plan else ()),
            *((text(_interval_note(item)),) if show_note else ()),
        )


def _daily_columns(units: DisplayUnits, *, show_plan: bool, show_note: bool) -> tuple[Column, ...]:
    energy_unit = {"unit": units.energy}
    decimals = units.summary_decimals
    return (
        Column(_("Date"), ColumnKind.DAY),
        Column(_("Production (%(unit)s)") % energy_unit, ColumnKind.NUMBER, decimals=decimals),
        Column(_("Forecast (%(unit)s)") % energy_unit, ColumnKind.NUMBER, decimals=decimals),
        *(
            (Column(_("Plan (%(unit)s)") % energy_unit, ColumnKind.NUMBER, decimals=decimals),)
            if show_plan
            else ()
        ),
        *((Column(_("Note"), ColumnKind.TEXT),) if show_note else ()),
    )


def _daily_rows(
    data: PlantExportData, *, show_plan: bool, show_note: bool
) -> Iterator[tuple[CellValue, ...]]:
    units = data.display_units
    decimals = units.summary_decimals
    for day_row in data.days:
        yield (
            day(day_row.date),
            _scaled_decimal(units, day_row.production_mwh, decimals=decimals),
            _scaled_decimal(units, day_row.forecast_mwh, decimals=decimals),
            *((_scaled_decimal(units, day_row.plan_mwh, decimals=decimals),) if show_plan else ()),
            *((text(_day_note(day_row)),) if show_note else ()),
        )


def _outage_kind_label(kind: str) -> str:
    return {
        "fault": _("Fault"),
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
        "grid_limit": _("Grid limit"),
        "reduced_capacity": _("Less panel capacity in service"),
        "unknown": _("Effect unknown"),
    }.get(effect, effect)


def _outage_columns(units: DisplayUnits) -> tuple[Column, ...]:
    return (
        Column(_("Title"), ColumnKind.TEXT),
        Column(pgettext("outage", "Reason"), ColumnKind.TEXT),
        Column(_("Status"), ColumnKind.TEXT),
        Column(_("Start"), ColumnKind.MOMENT),
        Column(_("End"), ColumnKind.MOMENT),
        Column(_("Effect"), ColumnKind.TEXT),
        Column(_("Stations out"), ColumnKind.TEXT),
        Column(
            _("Panels in service (%(unit)s)") % {"unit": units.dc_power},
            ColumnKind.NUMBER,
            decimals=units.summary_decimals,
        ),
        Column(
            _("Grid limit (%(unit)s)") % {"unit": units.ac_power},
            ColumnKind.NUMBER,
            decimals=units.summary_decimals,
        ),
        Column(_("Notes"), ColumnKind.TEXT),
    )


def _outage_moment(value: datetime | None, other: datetime | None, zone: ZoneInfo) -> CellValue:
    if value is None:
        return moment(None)
    local = value.astimezone(zone)
    crosses = other is not None and local.utcoffset() != other.astimezone(zone).utcoffset()
    return moment(local, show_offset=crosses)


def _outage_rows(
    outages: tuple[ExportOutage, ...], units: DisplayUnits, zone: ZoneInfo
) -> Iterator[tuple[CellValue, ...]]:
    for outage in outages:
        yield (
            text(outage.title or None),
            text(_outage_kind_label(outage.kind)),
            text(_outage_status_label(outage.status)),
            _outage_moment(outage.starts_at, outage.ends_at, zone),
            _outage_moment(outage.ends_at, outage.starts_at, zone),
            text(_outage_effect_label(outage.effect)),
            text(", ".join(str(station) for station in outage.stations_out) or None),
            _scaled_power(units, outage.available_dc_mw),
            _scaled_power(units, outage.grid_limit_mw),
            text(outage.notes or None),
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
        "tracking": _("Single-axis tracking"),
        "dual_axis": _("Dual-axis tracking"),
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


def _plant_sheet(data: PlantExportData, zone: ZoneInfo) -> FactsSheet:
    units = data.display_units
    identity = _identity(data)
    interval_label = _("15 minutes") if data.forecast_interval_minutes == 15 else _("Hourly")
    period_facts: list[FactRow] = (
        [
            FactRow(_("First day"), day(data.start_date)),
            FactRow(_("Last day"), day(data.end_date)),
        ]
        if data.start_date is not None and data.end_date is not None
        else []
    )
    facts: list[FactRow] = [
        FactRow(_("Workspace"), text(identity.workspace_label)),
        FactRow(_("Plant"), text(identity.plant_label)),
        *period_facts,
        FactRow(_("Prepared on"), day(data.evaluated_at.astimezone(zone).date())),
        FactRow(_("Latitude"), number(data.latitude, decimals=5)),
        FactRow(_("Longitude"), number(data.longitude, decimals=5)),
        FactRow(
            _("Time zone"),
            text(
                time_zone_label(data.timezone, start_date=data.start_date, end_date=data.end_date)
            ),
        ),
        FactRow(_("Meter point"), text(_basis_label(data.measurement_basis))),
        FactRow(_("Forecast interval"), text(interval_label)),
        FactRow(_("Production start"), day(data.production_start)),
    ]
    if data.market_code is not None:
        market_code_text = (
            f"{data.market_code.registered_name} \u00b7 {data.market_code.code}"
            if data.market_code.registered_name
            else data.market_code.code
        )
        facts.append(FactRow("EIC", text(market_code_text)))
    facts.append(
        FactRow(
            _("Forecast"),
            text(
                _(
                    "Past days show the day-ahead forecast. "
                    "Today and later show the current forecast."
                )
            ),
        )
    )
    if any(
        d.calculated_afterwards or any(item.calculated_afterwards for item in d.intervals)
        for d in data.days
    ):
        facts.append(
            FactRow(
                _("Model forecast"),
                text(
                    _(
                        "What would our model have forecast that day? "
                        "Calculated with the previous day's weather forecasts."
                    )
                ),
            )
        )
    if data.quarter_hours_omitted:
        facts.append(
            FactRow(
                _("15 minutes"),
                text(_("Quarter-hour values are included for ranges up to 366 days.")),
            )
        )

    tables: list[TableBlock] = []
    if data.capacity_steps:
        power_decimals = units.summary_decimals
        tables.append(
            TableBlock(
                title=_("Capacity history"),
                columns=(
                    Column(_("Effective from"), ColumnKind.DAY),
                    Column(
                        _("Panel capacity (%(unit)s)") % {"unit": units.dc_power},
                        ColumnKind.NUMBER,
                        decimals=power_decimals,
                    ),
                    Column(
                        _("Inverter capacity (%(unit)s)") % {"unit": units.ac_power},
                        ColumnKind.NUMBER,
                        decimals=power_decimals,
                    ),
                    Column(
                        _("Export limit (%(unit)s)") % {"unit": units.power},
                        ColumnKind.NUMBER,
                        decimals=power_decimals,
                    ),
                    Column(_("Inverter stations"), ColumnKind.NUMBER),
                    Column(_("Mounting"), ColumnKind.TEXT),
                ),
                rows=tuple(
                    (
                        day(step.first_day),
                        _scaled_power(units, step.dc_capacity_mw),
                        _scaled_power(units, step.inverter_capacity_mw),
                        _scaled_power(units, step.export_limit_mw),
                        integer(step.inverter_station_count),
                        text(_mounting_label(step.mounting)),
                    )
                    for step in data.capacity_steps
                ),
            )
        )

    if data.regime_steps:
        tables.append(
            TableBlock(
                title=_("Licence and sales"),
                columns=(
                    Column(_("Effective from"), ColumnKind.DAY),
                    Column(_("Licence"), ColumnKind.TEXT),
                    Column(_("Seller"), ColumnKind.TEXT),
                    Column(_("Support scheme"), ColumnKind.TEXT),
                    Column(_("Scheme ends on"), ColumnKind.DAY),
                ),
                rows=tuple(
                    (
                        day(regime.first_day),
                        text(_licence_label(regime.licence_kind)),
                        text(_seller_label(regime.seller, regime.seller_other)),
                        text(_scheme_label(regime.scheme)),
                        day(regime.scheme_ends_on),
                    )
                    for regime in data.regime_steps
                ),
            )
        )

    return FactsSheet(
        name=_("Plant"),
        header=(_("Detail"), _("Value")),
        facts=tuple(facts),
        tables=tuple(tables),
    )


def _build_workbook(data: PlantExportData) -> Workbook:
    units = data.display_units
    zone = ZoneInfo(data.timezone)
    identity = _identity(data)
    suffix = (
        f" {data.start_date}\u2013{data.end_date}"
        if data.start_date is not None and data.end_date is not None
        else ""
    )

    show_plan = data.has_plan
    show_interval_note = any(
        _interval_note(item) is not None for d in data.days for item in d.intervals
    )
    sheets: list[Sheet] = [
        TableSheet(
            name=_("Hours"),
            columns=_interval_columns(units, show_plan=show_plan, show_note=show_interval_note),
            rows=_interval_rows(
                (item for d in data.days for item in d.intervals),
                units,
                zone,
                show_plan=show_plan,
                show_note=show_interval_note,
            ),
            auto_filter=True,
        )
    ]

    if data.has_quarter_intervals:
        show_quarter_note = any(
            _interval_note(item) is not None for d in data.days for item in d.quarter_intervals
        )
        sheets.append(
            TableSheet(
                name=_("15 minutes"),
                columns=_interval_columns(units, show_plan=False, show_note=show_quarter_note),
                rows=_interval_rows(
                    (item for d in data.days for item in d.quarter_intervals),
                    units,
                    zone,
                    show_plan=False,
                    show_note=show_quarter_note,
                ),
                auto_filter=True,
            )
        )

    show_day_note = any(_day_note(d) is not None for d in data.days)
    sheets.append(
        TableSheet(
            name=_("Daily"),
            columns=_daily_columns(units, show_plan=show_plan, show_note=show_day_note),
            rows=_daily_rows(data, show_plan=show_plan, show_note=show_day_note),
            auto_filter=True,
        )
    )
    sheets.append(
        TableSheet(
            name=_("Outages"),
            columns=_outage_columns(units),
            rows=_outage_rows(data.outages, units, zone),
            auto_filter=True,
        )
    )
    sheets.append(_plant_sheet(data, zone))

    return Workbook(
        sheets=tuple(sheets),
        title=workbook_heading(identity, suffix),
        constant_memory=True,
    )


def write_plant_export_workbook(data: PlantExportData, target: IO[bytes]) -> None:
    render_to(_build_workbook(data), target)


def plant_export_workbook(data: PlantExportData) -> bytes:
    return render(_build_workbook(data))
