from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime
from math import fsum
from typing import IO
from zoneinfo import ZoneInfo

from django.utils.translation import gettext as _
from django.utils.translation import pgettext

from pyracast.plants.models import MeasurementBasis
from pyracast.plants.portfolio_csv import portfolio_flat_rows
from pyracast.plants.portfolio_types import (
    PortfolioDay,
    PortfolioForecastStatus,
    PortfolioOutageDetail,
    PortfolioOutageStatus,
    PortfolioPlantForecast,
)
from pyracast.plants.report_identity import clean_label, slug_part, time_zone_label
from pyracast.xlsx import (
    CellValue,
    Column,
    ColumnKind,
    FactRow,
    FactsSheet,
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

_MWH_DECIMALS = 3
_MW_DECIMALS = 3


def portfolio_workbook_filename(portfolio: PortfolioDay) -> str:
    workspace = slug_part(portfolio.workspace_name, fallback="workspace")
    kind = pgettext("workbook filename", "portfolio-forecast")
    return f"pyracast-w{portfolio.tenant_id}-{workspace}-{portfolio.delivery_date}-{kind}.xlsx"


def _basis_label(basis: MeasurementBasis) -> str:
    if basis is MeasurementBasis.NET_EXPORT:
        return pgettext("portfolio basis", "Net export")
    return pgettext("portfolio basis", "AC generation")


def _status_label(plant: PortfolioPlantForecast) -> str:
    labels: dict[PortfolioForecastStatus, str] = {
        PortfolioForecastStatus.READY: _("Ready"),
        PortfolioForecastStatus.MISSING: _("No forecast"),
        PortfolioForecastStatus.INCOMPLETE: _("Incomplete forecast"),
        PortfolioForecastStatus.STALE: _("Previous forecast"),
        PortfolioForecastStatus.UPDATING: _("Updating"),
        PortfolioForecastStatus.UPDATE_FAILED: _("Forecast update failed."),
    }
    label = labels[plant.status]
    if plant.provisional and plant.status is not PortfolioForecastStatus.MISSING:
        return f"{label} · {_('Provisional')}"
    return label


def _outage_label(status: PortfolioOutageStatus) -> str:
    labels: dict[PortfolioOutageStatus, str] = {
        PortfolioOutageStatus.NONE: _("No outage"),
        PortfolioOutageStatus.STOPPED: _("Full outage"),
        PortfolioOutageStatus.LIMITED: _("Partial outage"),
        PortfolioOutageStatus.UNKNOWN_IMPACT: _("Outage effect unknown"),
    }
    return labels[status]


def _effect_label(effect: str) -> str:
    labels: dict[str, str] = {
        "plant_stopped": _("Full outage"),
        "stations_out": _("Inverter stations out"),
        "less_dc": _("Less panel capacity in service"),
        "grid_limit": _("Grid limit"),
        "unknown": _("Effect unknown"),
    }
    return labels.get(effect, effect)


def _complete_and_known_total(
    plants: Sequence[PortfolioPlantForecast],
) -> tuple[float | None, float | None]:
    if not plants:
        return None, None
    values = [plant.daily_forecast_mwh for plant in plants]
    known = [value for value in values if value is not None]
    if not known:
        return None, None
    known_sum = fsum(known)
    complete_sum = known_sum if len(known) == len(plants) else None
    return complete_sum, known_sum


def _known_impact_total(plants: Sequence[PortfolioPlantForecast]) -> float | None:
    impacts = [
        plant.daily_outage_impact_mwh
        for plant in plants
        if plant.daily_outage_impact_mwh is not None
    ]
    return fsum(impacts) if impacts else None


def _hourly_summary_row(
    start_utc: datetime,
    plants: Sequence[PortfolioPlantForecast],
    zone: ZoneInfo,
    *,
    mixed_basis: bool,
) -> tuple[CellValue, ...]:
    expected = [plant for plant in plants if start_utc in plant.daylight_hours]
    complete = [
        plant
        for plant in expected
        if (hour := plant.hours.get(start_utc)) is not None and hour.forecast_mwh is not None
    ]
    impacts = [
        hour.outage_impact_mwh
        for plant in expected
        if (hour := plant.hours.get(start_utc)) is not None and hour.outage_impact_mwh is not None
    ]
    impact_cell = number(fsum(impacts), decimals=_MWH_DECIMALS) if impacts else number(None)
    coverage_cell = text(f"{len(complete)} / {len(expected)}")
    local_start = start_utc.astimezone(zone)
    if not mixed_basis:
        total = (
            fsum(plant.hours[start_utc].forecast_mwh or 0.0 for plant in complete)
            if expected and len(complete) == len(expected)
            else None
        )
        return (
            clock_time(local_start.time()),
            number(total, decimals=_MWH_DECIMALS),
            impact_cell,
            coverage_cell,
        )

    def basis_sum(basis: MeasurementBasis) -> float | None:
        subset = [plant for plant in expected if plant.measurement_basis is basis]
        if not subset:
            return None
        present = [
            plant.hours[start_utc].forecast_mwh
            for plant in subset
            if start_utc in plant.hours and plant.hours[start_utc].forecast_mwh is not None
        ]
        if len(present) != len(subset):
            return None
        return fsum(value for value in present if value is not None)

    return (
        clock_time(local_start.time()),
        number(basis_sum(MeasurementBasis.NET_EXPORT), decimals=_MWH_DECIMALS),
        number(basis_sum(MeasurementBasis.AC_GENERATION), decimals=_MWH_DECIMALS),
        impact_cell,
        coverage_cell,
    )


def _outage_rows(
    outages: Sequence[PortfolioOutageDetail], zone: ZoneInfo
) -> tuple[tuple[CellValue, ...], ...]:
    return tuple(
        (
            text(outage.plant_label),
            moment(outage.starts_at.astimezone(zone)),
            moment(outage.ends_at.astimezone(zone)) if outage.ends_at is not None else moment(None),
            text(_effect_label(outage.effect)),
            number(outage.grid_limit_mw, decimals=_MW_DECIMALS),
            number(outage.available_dc_mw, decimals=_MW_DECIMALS),
        )
        for outage in outages
    )


def _summary_sheet(portfolio: PortfolioDay, zone: ZoneInfo) -> FactsSheet:
    plants = portfolio.plants
    mixed_basis = portfolio.has_mixed_measurement_bases()
    complete_count = sum(1 for plant in plants if plant.daily_forecast_mwh is not None)
    missing_count = sum(1 for plant in plants if plant.status is PortfolioForecastStatus.MISSING)
    stale_count = sum(1 for plant in plants if plant.status is PortfolioForecastStatus.STALE)
    updating_count = sum(1 for plant in plants if plant.status is PortfolioForecastStatus.UPDATING)
    outage_plant_count = sum(
        1 for plant in plants if plant.outage_status is not PortfolioOutageStatus.NONE
    )
    facts: list[FactRow] = [
        FactRow(
            _("Workspace"), text(clean_label(portfolio.workspace_name, fallback=_("Workspace")))
        ),
        FactRow(_("Delivery day"), day(portfolio.delivery_date)),
        FactRow(
            _("Time zone"),
            text(
                time_zone_label(
                    portfolio.timezone,
                    start_date=portfolio.delivery_date,
                    end_date=portfolio.delivery_date,
                )
            ),
        ),
        FactRow(_("Plant count"), integer(len(plants))),
        FactRow(_("Plants with a forecast"), integer(complete_count)),
        FactRow(_("Plants without a forecast"), integer(missing_count)),
        FactRow(_("Plants with previous forecast"), integer(stale_count)),
        FactRow(_("Plants updating"), integer(updating_count)),
        FactRow(_("Plants with outages"), integer(outage_plant_count)),
        FactRow(
            _("Latest forecast issued"),
            moment(portfolio.latest_issued_at.astimezone(zone))
            if portfolio.latest_issued_at is not None
            else moment(None),
        ),
    ]
    if not mixed_basis:
        complete_total, known_total = _complete_and_known_total(plants)
        facts.append(
            FactRow(_("Daily forecast (MWh)"), number(complete_total, decimals=_MWH_DECIMALS))
        )
        if complete_total is None and known_total is not None:
            facts.append(
                FactRow(
                    _("Known forecast subtotal (MWh)"),
                    number(known_total, decimals=_MWH_DECIMALS),
                )
            )
    else:
        for basis, label in (
            (MeasurementBasis.NET_EXPORT, _("Grid export (MWh)")),
            (MeasurementBasis.AC_GENERATION, _("Inverter output (MWh)")),
        ):
            subset = [plant for plant in plants if plant.measurement_basis is basis]
            complete_total, _known = _complete_and_known_total(subset)
            facts.append(FactRow(label, number(complete_total, decimals=_MWH_DECIMALS)))
    facts.append(
        FactRow(
            _("Outage loss (MWh)"),
            number(_known_impact_total(plants), decimals=_MWH_DECIMALS),
        )
    )

    hourly_columns = (
        (
            Column(_("Start"), ColumnKind.TIME),
            Column(_("Grid export (MWh)"), ColumnKind.NUMBER, decimals=_MWH_DECIMALS),
            Column(_("Inverter output (MWh)"), ColumnKind.NUMBER, decimals=_MWH_DECIMALS),
            Column(_("Outage loss (MWh)"), ColumnKind.NUMBER, decimals=_MWH_DECIMALS),
            Column(_("Plants included"), ColumnKind.TEXT),
        )
        if mixed_basis
        else (
            Column(_("Start"), ColumnKind.TIME),
            Column(_("Forecast (MWh)"), ColumnKind.NUMBER, decimals=_MWH_DECIMALS),
            Column(_("Outage loss (MWh)"), ColumnKind.NUMBER, decimals=_MWH_DECIMALS),
            Column(_("Plants included"), ColumnKind.TEXT),
        )
    )
    tables: list[TableBlock] = [
        TableBlock(
            title=_("Hourly portfolio forecast"),
            columns=hourly_columns,
            rows=tuple(
                _hourly_summary_row(start_utc, plants, zone, mixed_basis=mixed_basis)
                for start_utc in portfolio.daylight_hours
            ),
        )
    ]
    all_outages = tuple(outage for plant in plants for outage in plant.active_outages)
    if all_outages:
        tables.append(
            TableBlock(
                title=_("Plant outages"),
                columns=(
                    Column(_("Plant"), ColumnKind.TEXT),
                    Column(_("Outage start"), ColumnKind.MOMENT),
                    Column(_("Outage end"), ColumnKind.MOMENT),
                    Column(_("Effect"), ColumnKind.TEXT),
                    Column(_("Temporary AC limit (MW)"), ColumnKind.NUMBER, decimals=_MW_DECIMALS),
                    Column(_("Panels in service (MWp)"), ColumnKind.NUMBER, decimals=_MW_DECIMALS),
                ),
                rows=_outage_rows(all_outages, zone),
            )
        )
    return FactsSheet(
        name=pgettext("workbook sheet", "Portfolio summary"),
        header=(_("Summary"), _("Value")),
        facts=tuple(facts),
        tables=tuple(tables),
    )


def _matrix_sheet(portfolio: PortfolioDay, zone: ZoneInfo) -> TableSheet:
    hour_columns = tuple(
        Column(f"{start_utc.astimezone(zone):%H:%M}", ColumnKind.NUMBER, decimals=_MWH_DECIMALS)
        for start_utc in portfolio.daylight_hours
    )
    columns = (
        Column(_("Plant"), ColumnKind.TEXT),
        Column(_("EIC code"), ColumnKind.TEXT),
        Column(_("Measurement basis"), ColumnKind.TEXT),
        Column(_("Forecast status"), ColumnKind.TEXT),
        Column(_("Outage status"), ColumnKind.TEXT),
        Column(_("Forecast time"), ColumnKind.MOMENT),
        *hour_columns,
        Column(_("Daily total (MWh)"), ColumnKind.NUMBER, decimals=_MWH_DECIMALS),
    )
    rows: list[tuple[CellValue, ...]] = []
    for plant in portfolio.plants:
        hour_cells = tuple(
            number(
                plant.hours[start_utc].forecast_mwh if start_utc in plant.hours else None,
                decimals=_MWH_DECIMALS,
            )
            for start_utc in portfolio.daylight_hours
        )
        rows.append(
            (
                text(plant.display_name),
                text(plant.eic or None),
                text(_basis_label(plant.measurement_basis)),
                text(_status_label(plant)),
                text(_outage_label(plant.outage_status)),
                moment(plant.issued_at.astimezone(zone))
                if plant.issued_at is not None
                else moment(None),
                *hour_cells,
                number(plant.daily_forecast_mwh, decimals=_MWH_DECIMALS),
            )
        )
    return TableSheet(
        name=pgettext("workbook sheet", "Plant matrix"),
        columns=columns,
        rows=tuple(rows),
        freeze_columns=2,
    )


def _import_sheet(portfolio: PortfolioDay, zone: ZoneInfo) -> TableSheet:
    # Machine-stable snake_case codes in categorical columns so ETRM/Power Query imports
    # stay identical across Turkish and English locales.
    columns = (
        Column(_("Delivery day"), ColumnKind.DAY),
        Column(_("Start"), ColumnKind.TIME),
        Column(_("Plant ID"), ColumnKind.TEXT),
        Column(_("Plant name"), ColumnKind.TEXT),
        Column(_("EIC code"), ColumnKind.TEXT),
        Column(_("Measurement basis"), ColumnKind.TEXT),
        Column(_("Forecast (MWh)"), ColumnKind.NUMBER, decimals=_MWH_DECIMALS),
        Column(_("Forecast status"), ColumnKind.TEXT),
        Column(_("Outage status"), ColumnKind.TEXT),
        Column(_("Outage loss (MWh)"), ColumnKind.NUMBER, decimals=_MWH_DECIMALS),
    )
    rows = tuple(
        (
            day(row.delivery_date),
            clock_time(row.start_utc.astimezone(zone).time()),
            text(str(row.plant_id)),
            text(row.plant_name),
            text(row.eic or None),
            text(row.measurement_basis.value),
            number(row.forecast_mwh, decimals=_MWH_DECIMALS),
            text(row.status.value),
            text(row.outage_status.value),
            number(row.outage_impact_mwh, decimals=_MWH_DECIMALS),
        )
        for row in portfolio_flat_rows(portfolio)
    )
    return TableSheet(
        name=pgettext("workbook sheet", "Import table"),
        columns=columns,
        rows=rows,
    )


def _build_workbook(portfolio: PortfolioDay) -> Workbook:
    zone = ZoneInfo(portfolio.timezone)
    title = (
        f"{clean_label(portfolio.workspace_name, fallback=_('Workspace'))}"
        f" · {portfolio.delivery_date.isoformat()}"
    )
    return Workbook(
        sheets=(
            _summary_sheet(portfolio, zone),
            _matrix_sheet(portfolio, zone),
            _import_sheet(portfolio, zone),
        ),
        title=title,
        constant_memory=True,
        created=portfolio.prepared_at,
    )


def portfolio_workbook(portfolio: PortfolioDay) -> bytes:
    return render(_build_workbook(portfolio))


def write_portfolio_workbook(portfolio: PortfolioDay, target: IO[bytes]) -> None:
    render_to(_build_workbook(portfolio), target)
