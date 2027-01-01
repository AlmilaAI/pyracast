from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime
from math import fsum
from typing import IO
from zoneinfo import ZoneInfo

from django.utils.translation import gettext as _
from django.utils.translation import ngettext, pgettext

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
        PortfolioForecastStatus.UPDATE_FAILED: _("Previous forecast · Update not completed"),
    }
    label = labels[plant.status]
    record_days = plant.provisional_record_days
    if record_days is None or plant.status is PortfolioForecastStatus.MISSING:
        return label
    basis = ngettext("%(days)s day of production", "%(days)s days of production", record_days) % {
        "days": record_days
    }
    return f"{label} · {basis}"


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
        "reduced_capacity": _("Less panel capacity in service"),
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


def _complete_and_known_impact(
    plants: Sequence[PortfolioPlantForecast],
) -> tuple[float | None, float | None, int, int]:
    if not plants:
        return None, None, 0, 0
    affected = [plant for plant in plants if plant.outage_status is not PortfolioOutageStatus.NONE]
    if not affected:
        return 0.0, 0.0, 0, 0
    complete_values = [
        plant.daily_outage_impact_mwh
        for plant in affected
        if plant.daily_outage_impact_mwh is not None
    ]
    partial_values = [
        value
        for plant in affected
        if (
            value := (
                plant.daily_outage_impact_mwh
                if plant.daily_outage_impact_mwh is not None
                else plant.known_outage_impact_mwh
            )
        )
        is not None
    ]
    complete_sum = fsum(complete_values) if len(complete_values) == len(affected) else None
    known_sum = fsum(partial_values) if partial_values else None
    return complete_sum, known_sum, len(complete_values), len(affected)


def _hourly_complete_impact(
    subset: Sequence[PortfolioPlantForecast], start_utc: datetime
) -> float | None:
    if not subset:
        return None
    affected = False
    impacts: list[float] = []
    for plant in subset:
        hour = plant.hours.get(start_utc)
        if hour is None:
            if plant.outage_status is not PortfolioOutageStatus.NONE:
                return None
            continue
        if hour.outage_status is PortfolioOutageStatus.NONE:
            continue
        affected = True
        if hour.outage_impact_mwh is None:
            return None
        impacts.append(hour.outage_impact_mwh)
    return fsum(impacts) if affected else 0.0


def _hour_coverage(
    start_utc: datetime, plants: Sequence[PortfolioPlantForecast], zone: ZoneInfo
) -> tuple[list[PortfolioPlantForecast], list[PortfolioPlantForecast], CellValue, CellValue]:
    expected = [plant for plant in plants if start_utc in plant.daylight_hours]
    complete = [
        plant
        for plant in expected
        if (hour := plant.hours.get(start_utc)) is not None and hour.forecast_mwh is not None
    ]
    return (
        expected,
        complete,
        clock_time(start_utc.astimezone(zone).time()),
        text(f"{len(complete)} / {len(expected)}"),
    )


def _single_basis_hourly_row(
    start_utc: datetime, plants: Sequence[PortfolioPlantForecast], zone: ZoneInfo
) -> tuple[CellValue, CellValue, CellValue, CellValue]:
    expected, complete, time_cell, coverage_cell = _hour_coverage(start_utc, plants, zone)
    total = (
        fsum(plant.hours[start_utc].forecast_mwh or 0.0 for plant in complete)
        if expected and len(complete) == len(expected)
        else None
    )
    impact = _hourly_complete_impact(expected, start_utc)
    return (
        time_cell,
        number(total, decimals=_MWH_DECIMALS),
        number(impact, decimals=_MWH_DECIMALS),
        coverage_cell,
    )


def _mixed_basis_hourly_row(
    start_utc: datetime, plants: Sequence[PortfolioPlantForecast], zone: ZoneInfo
) -> tuple[CellValue, CellValue, CellValue, CellValue, CellValue, CellValue]:
    expected, _, time_cell, coverage_cell = _hour_coverage(start_utc, plants, zone)

    def basis_subset(basis: MeasurementBasis) -> list[PortfolioPlantForecast]:
        return [plant for plant in expected if plant.measurement_basis is basis]

    def basis_sum(subset: Sequence[PortfolioPlantForecast]) -> float | None:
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

    net_subset = basis_subset(MeasurementBasis.NET_EXPORT)
    ac_subset = basis_subset(MeasurementBasis.AC_GENERATION)
    return (
        time_cell,
        number(basis_sum(net_subset), decimals=_MWH_DECIMALS),
        number(basis_sum(ac_subset), decimals=_MWH_DECIMALS),
        number(_hourly_complete_impact(net_subset, start_utc), decimals=_MWH_DECIMALS),
        number(_hourly_complete_impact(ac_subset, start_utc), decimals=_MWH_DECIMALS),
        coverage_cell,
    )


def _hourly_summary_table(
    portfolio: PortfolioDay,
    plants: Sequence[PortfolioPlantForecast],
    zone: ZoneInfo,
    *,
    mixed_basis: bool,
) -> TableBlock:
    if mixed_basis:
        return TableBlock(
            title=_("Hourly portfolio forecast"),
            columns=(
                Column(_("Start"), ColumnKind.TIME),
                Column(_("Grid export (MWh)"), ColumnKind.NUMBER, decimals=_MWH_DECIMALS),
                Column(_("Inverter output (MWh)"), ColumnKind.NUMBER, decimals=_MWH_DECIMALS),
                Column(
                    _("Grid export outage loss (MWh)"), ColumnKind.NUMBER, decimals=_MWH_DECIMALS
                ),
                Column(
                    _("Inverter output outage loss (MWh)"),
                    ColumnKind.NUMBER,
                    decimals=_MWH_DECIMALS,
                ),
                Column(_("Plants included"), ColumnKind.TEXT),
            ),
            rows=tuple(
                _mixed_basis_hourly_row(start_utc, plants, zone)
                for start_utc in portfolio.daylight_hours
            ),
        )
    return TableBlock(
        title=_("Hourly portfolio forecast"),
        columns=(
            Column(_("Start"), ColumnKind.TIME),
            Column(_("Forecast (MWh)"), ColumnKind.NUMBER, decimals=_MWH_DECIMALS),
            Column(_("Outage loss (MWh)"), ColumnKind.NUMBER, decimals=_MWH_DECIMALS),
            Column(_("Plants included"), ColumnKind.TEXT),
        ),
        rows=tuple(
            _single_basis_hourly_row(start_utc, plants, zone)
            for start_utc in portfolio.daylight_hours
        ),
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
        *(
            FactRow(label, integer(count))
            for label, count in (
                (_("Plants without a forecast"), missing_count),
                (_("Plants with previous forecast"), stale_count),
                (_("Plants updating"), updating_count),
            )
            if count
        ),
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
        complete_impact, known_impact, impact_known_count, impact_affected_count = (
            _complete_and_known_impact(plants)
        )
        facts.append(
            FactRow(_("Outage loss (MWh)"), number(complete_impact, decimals=_MWH_DECIMALS))
        )
        if complete_impact is None and known_impact is not None:
            facts.append(
                FactRow(
                    _("Known outage loss subtotal (MWh)"),
                    number(known_impact, decimals=_MWH_DECIMALS),
                )
            )
        if impact_affected_count > 0 and impact_known_count < impact_affected_count:
            facts.append(
                FactRow(
                    _("Outage loss coverage"),
                    text(f"{impact_known_count} / {impact_affected_count}"),
                )
            )
    else:
        for basis, forecast_label, loss_label, known_loss_label, coverage_label in (
            (
                MeasurementBasis.NET_EXPORT,
                _("Grid export (MWh)"),
                _("Grid export outage loss (MWh)"),
                _("Known grid export outage loss (MWh)"),
                _("Grid export outage loss coverage"),
            ),
            (
                MeasurementBasis.AC_GENERATION,
                _("Inverter output (MWh)"),
                _("Inverter output outage loss (MWh)"),
                _("Known inverter output outage loss (MWh)"),
                _("Inverter output outage loss coverage"),
            ),
        ):
            subset = [plant for plant in plants if plant.measurement_basis is basis]
            complete_total, _known = _complete_and_known_total(subset)
            facts.append(FactRow(forecast_label, number(complete_total, decimals=_MWH_DECIMALS)))
            complete_impact, known_impact, impact_known_count, impact_affected_count = (
                _complete_and_known_impact(subset)
            )
            facts.append(FactRow(loss_label, number(complete_impact, decimals=_MWH_DECIMALS)))
            if complete_impact is None and known_impact is not None:
                facts.append(
                    FactRow(
                        known_loss_label,
                        number(known_impact, decimals=_MWH_DECIMALS),
                    )
                )
            if impact_affected_count > 0 and impact_known_count < impact_affected_count:
                facts.append(
                    FactRow(
                        coverage_label,
                        text(f"{impact_known_count} / {impact_affected_count}"),
                    )
                )

    tables: list[TableBlock] = [
        _hourly_summary_table(portfolio, plants, zone, mixed_basis=mixed_basis)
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
        Column(_("Days of production (if under 14)"), ColumnKind.NUMBER, decimals=0),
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
            integer(row.provisional_record_days),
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
