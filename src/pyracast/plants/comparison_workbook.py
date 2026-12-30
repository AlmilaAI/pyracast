from collections.abc import Iterator
from datetime import datetime
from decimal import Decimal
from zoneinfo import ZoneInfo

from django.utils.translation import gettext as _
from django.utils.translation import ngettext

from pyracast.plants.day_reason import DayReason
from pyracast.plants.display_units import DisplayUnits
from pyracast.plants.performance import (
    ComparedDay,
    ComparedInterval,
    ComparisonResult,
    LeftOutCause,
)
from pyracast.plants.plan_comparison import SHARE_QUANTUM, ForecastName, rounded_decimal
from pyracast.plants.report_identity import (
    ReportIdentity,
    export_stem,
    time_zone_label,
    workbook_heading,
)
from pyracast.plants.standing_forecast import MarketChoice
from pyracast.xlsx import (
    CellValue,
    Column,
    ColumnKind,
    FactRow,
    FactsSheet,
    TableSheet,
    Workbook,
    clock_time,
    day,
    integer,
    moment,
    number,
    render,
    text,
)


def _identity(data: ComparisonResult) -> ReportIdentity:
    return ReportIdentity(data.tenant_id, data.workspace_name, data.region_id, data.plant_name)


def comparison_filename(data: ComparisonResult) -> str:
    kind = _("comparison")
    choice = {"sale": "-gop", "intraday": "-gip"}.get(data.gate or "", "")
    return f"{export_stem(_identity(data))}-{data.start_date}-{data.end_date}-{kind}{choice}.xlsx"


def _forecast_name(name: ForecastName) -> str:
    names: dict[ForecastName, str] = {
        "sale": _("Day-ahead forecast"),
        "plan": _("KGÜP forecast"),
        "intraday": _("Intraday forecast"),
        "model": _("Model forecast"),
        "forecast": _("Forecast"),
    }
    return names[name]


def _beside_name(data: ComparisonResult) -> str:
    return _forecast_name("plan") if data.beside == "plan_forecast" else "KGÜP"


def _until(choice: MarketChoice) -> str:
    times: dict[MarketChoice, str] = {
        "sale": _("until 12:30 the day before"),
        "plan": _("until 15:30 the day before"),
        "intraday": _("until 1 hour before each hour"),
    }
    return times[choice]


def _which_forecast(data: ComparisonResult) -> Iterator[FactRow]:
    if data.gate is None:
        if data.forecast_name == "model":
            yield FactRow(_("Forecast"), text(_forecast_name("model")))
        return
    yield FactRow(_("Forecast"), text(f"{_forecast_name(data.gate)} ({_until(data.gate)})"))
    if data.beside == "plan_forecast":
        yield FactRow(_beside_name(data), text(_until("plan")))


def _scaled_decimal(units: DisplayUnits, value: Decimal | None, *, decimals: int) -> CellValue:
    return number(units.scale_decimal_mwh(value), decimals=decimals)


def _share_label(name: str) -> str:
    return f"{name} {_('Error / output')} (%)"


def _percentage(value: Decimal | None) -> CellValue:
    return number(
        None if value is None else rounded_decimal(value, quantum=SHARE_QUANTUM) * 100, decimals=1
    )


def _forecast_time(day_row: ComparedDay, slot: datetime | None, zone: ZoneInfo) -> CellValue:
    if day_row.forecast_calculated_afterwards:
        return text(_forecast_name("model"))
    return moment(slot.astimezone(zone)) if slot is not None else moment(None)


def _reason_label(reason: DayReason | None) -> str | None:
    if reason is None:
        return None
    labels: dict[DayReason, str] = {
        DayReason.FORECAST_NOT_AVAILABLE: _("No forecast"),
        DayReason.INCOMPLETE_OR_INVALID_DAY: _("Production missing"),
        DayReason.INVALID_FORECAST_DATA: _("Data unusable"),
        DayReason.PRODUCTION_NOT_IN_YET: _("Production not in yet"),
        DayReason.FORECAST_UPDATE_FAILED: _("Forecast update failed."),
        DayReason.FORECAST_UPDATING: _("Updating"),
        DayReason.CURTAILED: _("Curtailed"),
    }
    return labels[reason]


def _interval_status(interval: ComparedInterval) -> str | None:
    if interval.outage:
        return _("Outage")
    return _("Curtailed") if interval.curtailed else None


def _intervals_text(count: int, *, is_quarter: bool) -> str:
    template = (
        ngettext("%(count)d quarter hour", "%(count)d quarter hours", count)
        if is_quarter
        else ngettext("%(count)d hour", "%(count)d hours", count)
    )
    return template % {"count": count}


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
    model_days = sum(day_row.forecast_name == "model" for day_row in data.counted_days)
    if model_days and data.forecast_name != "model":
        model_text = ngettext(
            "%(count)d day model forecast", "%(count)d days model forecast", model_days
        )
        label = f"{label} \u00b7 {model_text % {'count': model_days}}"
    if data.all_provisional:
        return f"{label} \u00b7 {_('Provisional')}"
    return label


def _error_total_label(name: str, units: DisplayUnits, *, is_quarter: bool) -> str:
    template = (
        _("%(name)s 15-minute error, total (%(unit)s)")
        if is_quarter
        else _("%(name)s hourly error, total (%(unit)s)")
    )
    return template % {"name": name, "unit": units.energy}


def _error_average_label(name: str, units: DisplayUnits, *, is_quarter: bool) -> str:
    template = (
        _("%(name)s 15-minute error, average (%(unit)s)")
        if is_quarter
        else _("%(name)s hourly error, average (%(unit)s)")
    )
    return template % {"name": name, "unit": units.energy}


def _compared_production_label(units: DisplayUnits, *, is_quarter: bool) -> str:
    template = (
        _("Output in compared quarter hours (%(unit)s)")
        if is_quarter
        else _("Output in compared hours (%(unit)s)")
    )
    return template % {"unit": units.energy}


def _about_facts(
    data: ComparisonResult, zone: ZoneInfo, units: DisplayUnits, *, is_quarter: bool
) -> tuple[FactRow, ...]:
    identity = _identity(data)
    decimals = units.summary_decimals
    forecast = _forecast_name(data.forecast_name)
    rows: list[FactRow] = [
        FactRow(_("Workspace"), text(identity.workspace_label)),
        FactRow(_("Plant"), text(identity.plant_label)),
        FactRow(_("First day"), day(data.start_date)),
        FactRow(_("Last day"), day(data.end_date)),
        FactRow(
            _("Time zone"),
            text(
                time_zone_label(data.timezone, start_date=data.start_date, end_date=data.end_date)
            ),
        ),
        *_which_forecast(data),
        FactRow(_("Coverage"), text(_coverage_label(data, is_quarter=is_quarter))),
        FactRow(
            _error_total_label(forecast, units, is_quarter=is_quarter),
            _scaled_decimal(units, data.forecast_error_total_mwh, decimals=decimals),
        ),
        FactRow(
            _error_average_label(forecast, units, is_quarter=is_quarter),
            _scaled_decimal(units, data.forecast_error_average_mwh, decimals=decimals),
        ),
        FactRow(_share_label(forecast), _percentage(data.forecast_error_share)),
    ]
    if data.beside is not None:
        beside = _beside_name(data)
        rows.extend(
            (
                FactRow(
                    _error_total_label(beside, units, is_quarter=is_quarter),
                    _scaled_decimal(units, data.plan_error_total_mwh, decimals=decimals),
                ),
                FactRow(
                    _error_average_label(beside, units, is_quarter=is_quarter),
                    _scaled_decimal(units, data.plan_error_average_mwh, decimals=decimals),
                ),
                FactRow(_share_label(beside), _percentage(data.plan_error_share)),
            )
        )
    rows.append(
        FactRow(
            _compared_production_label(units, is_quarter=is_quarter),
            _scaled_decimal(units, data.compared_production_mwh, decimals=decimals),
        )
    )
    rows.extend(_what_is_counted(data, zone, is_quarter=is_quarter))
    return tuple(rows)


def _what_is_counted(
    data: ComparisonResult, zone: ZoneInfo, *, is_quarter: bool
) -> Iterator[FactRow]:
    # The file is forwarded without the screen that explains it.
    yield FactRow(
        _("Error"),
        text(
            _("Absolute difference from production in every 15 minutes")
            if is_quarter
            else _("Absolute difference from production in every hour")
        ),
    )
    sources = {source for day_row in data.days for source in day_row.production_sources}
    if sources:
        labels = {
            "settlement_injection": _("Settlement (UEVM)"),
            "realtime_generation": _("Provisional meter values"),
            "manual": _("Uploaded or typed in"),
        }
        named = (label for source, label in labels.items() if source in sources)
        yield FactRow(_("Production"), text("; ".join(named)))
    if data.beside == "plan":
        yield FactRow("KGÜP", text(_plan_text(data)))
    if any(day_row.forecast_calculated_afterwards for day_row in data.days):
        yield FactRow(
            _("Model forecast"),
            text(
                _(
                    "What would our model have forecast that day? "
                    "Calculated with the previous day's weather forecasts."
                )
            ),
        )
    if data.compared_intervals < data.daylight_intervals:
        yield FactRow(_("Not counted"), text(_left_out_text(data, is_quarter=is_quarter)))
    yield FactRow(_("Prepared on"), day(data.evaluated_at.astimezone(zone).date()))


def _plan_text(data: ComparisonResult) -> str:
    first_version = _("The first version filed for the day")
    if not data.copied_plan_days:
        return first_version
    if data.compared_days == 1:
        copied = _("KGÜP matches the rounded Pyracast forecast on the only day compared.")
    else:
        copied = _("KGÜP matches the rounded Pyracast forecast on %(copied)d of %(days)d days.") % {
            "copied": data.copied_plan_days,
            "days": data.compared_days,
        }
    return f"{first_version}. {copied}"


def _left_out_text(data: ComparisonResult, *, is_quarter: bool) -> str:
    left_out = data.left_out_intervals()
    labels: dict[LeftOutCause, str] = {
        "curtailed": _("curtailment %(count)d"),
        "missing": _("missing data %(count)d"),
    }
    causes = ", ".join(
        label % {"count": left_out[cause]} for cause, label in labels.items() if left_out[cause]
    )
    return f"{_intervals_text(left_out.total(), is_quarter=is_quarter)} ({causes})"


def _shows_updates(data: ComparisonResult) -> bool:
    return any(day_row.forecast_updated_at is not None for day_row in data.days)


def _day_columns(
    units: DisplayUnits,
    *,
    forecast: str,
    beside: str | None,
    show_updates: bool,
    is_quarter: bool,
) -> tuple[Column, ...]:
    decimals = units.summary_decimals
    count_title = _("Compared quarter hours") if is_quarter else _("Compared hours")
    names = (forecast,) if beside is None else (forecast, beside)
    return (
        Column(_("Date"), ColumnKind.DAY),
        Column(_("Forecast time"), ColumnKind.MOMENT),
        *((Column(_("Updated"), ColumnKind.MOMENT),) if show_updates else ()),
        Column(count_title, ColumnKind.NUMBER),
        Column(
            _compared_production_label(units, is_quarter=is_quarter),
            ColumnKind.NUMBER,
            decimals=decimals,
        ),
        *(
            Column(
                _error_total_label(name, units, is_quarter=is_quarter),
                ColumnKind.NUMBER,
                decimals=decimals,
            )
            for name in names
        ),
        *(Column(_share_label(name), ColumnKind.NUMBER, decimals=1) for name in names),
        Column(_("Provisional"), ColumnKind.TEXT),
        Column(_("Status"), ColumnKind.TEXT),
    )


def _day_rows(
    data: ComparisonResult, zone: ZoneInfo, units: DisplayUnits, *, show_plan_columns: bool
) -> Iterator[tuple[CellValue, ...]]:
    show_updates = _shows_updates(data)
    decimals = units.summary_decimals
    for day_row in data.days:
        updated = day_row.forecast_updated_at
        update_cell: tuple[CellValue, ...] = (
            (moment(None if updated is None else updated.astimezone(zone)),) if show_updates else ()
        )
        plan_cell: tuple[CellValue, ...] = (
            (_scaled_decimal(units, day_row.plan_error_total_mwh, decimals=decimals),)
            if show_plan_columns
            else ()
        )
        yield (
            day(day_row.date),
            _forecast_time(day_row, day_row.forecast_slot_at, zone),
            *update_cell,
            integer(day_row.score_intervals),
            _scaled_decimal(units, day_row.compared_production_mwh, decimals=decimals),
            _scaled_decimal(units, day_row.forecast_error_total_mwh, decimals=decimals),
            *plan_cell,
            _percentage(day_row.forecast_error_share),
            *((_percentage(day_row.plan_error_share),) if show_plan_columns else ()),
            text(_("Yes") if day_row.provisional_production != "none" else None),
            text(
                " · ".join(
                    filter(
                        None,
                        (
                            (
                                _("Forecast update failed.")
                                if day_row.forecast_update_state == "failed"
                                else _("Updating")
                            )
                            if day_row.forecast_update_state and day_row.compared_intervals
                            else None,
                            _("Outage") if any(h.outage for h in day_row.hours) else None,
                            _("Same when rounded")
                            if day_row.plan_is_compared_forecast
                            else _reason_label(day_row.reason),
                        ),
                    )
                )
                or None
            ),
        )


def _interval_columns(
    units: DisplayUnits, *, forecast: str, beside: str | None
) -> tuple[Column, ...]:
    def column(title: str) -> Column:
        return Column(title, ColumnKind.NUMBER, decimals=units.hourly_decimals)

    difference = _("%(name)s \u2212 output (%(unit)s)")
    return (
        Column(_("Date"), ColumnKind.DAY),
        Column(_("Start"), ColumnKind.TIME),
        Column(_("End"), ColumnKind.TIME),
        column(_("Output (%(unit)s)") % {"unit": units.energy}),
        *(
            column(title)
            for name in ((forecast,) if beside is None else (forecast, beside))
            for title in (
                f"{name} ({units.energy})",
                difference % {"name": name, "unit": units.energy},
            )
        ),
        Column(_("Status"), ColumnKind.TEXT),
        Column(_("Provisional"), ColumnKind.TEXT),
        Column(_("Forecast time"), ColumnKind.MOMENT),
    )


def _interval_rows(
    data: ComparisonResult, zone: ZoneInfo, units: DisplayUnits, *, show_plan_columns: bool
) -> Iterator[tuple[CellValue, ...]]:
    decimals = units.hourly_decimals
    for day_row in data.days:
        for hour in day_row.hours:
            start = hour.start.astimezone(zone)
            end = hour.end.astimezone(zone)
            crosses_transition = start.utcoffset() != end.utcoffset()
            plan_cells: tuple[CellValue, ...] = (
                (
                    _scaled_decimal(units, hour.planned_energy_mwh, decimals=decimals),
                    _scaled_decimal(units, hour.plan_error_mwh, decimals=decimals),
                )
                if show_plan_columns
                else ()
            )
            yield (
                day(day_row.date),
                clock_time(start, show_offset=crosses_transition),
                clock_time(end, show_offset=crosses_transition),
                _scaled_decimal(units, hour.actual_energy_mwh, decimals=decimals),
                _scaled_decimal(units, hour.forecast_energy_mwh, decimals=decimals),
                _scaled_decimal(units, hour.forecast_error_mwh, decimals=decimals)
                if hour.scored
                else number(None),
                *plan_cells,
                text(_interval_status(hour)),
                text(_("Yes") if hour.provisional_production else None),
                _forecast_time(day_row, hour.forecast_slot_at, zone),
            )


def comparison_workbook(data: ComparisonResult) -> bytes:
    units = data.display_units
    is_quarter = data.comparison_interval_minutes == 15
    forecast = _forecast_name(data.forecast_name)
    beside = _beside_name(data) if data.beside is not None else None
    zone = ZoneInfo(data.timezone)
    identity = _identity(data)
    period = f"{data.start_date}\u2013{data.end_date}"

    days_sheet = TableSheet(
        name=_("Days"),
        columns=_day_columns(
            units,
            forecast=forecast,
            beside=beside,
            show_updates=_shows_updates(data),
            is_quarter=is_quarter,
        ),
        rows=_day_rows(data, zone, units, show_plan_columns=beside is not None),
        auto_filter=True,
    )
    intervals_sheet = TableSheet(
        name=_("15 minutes") if is_quarter else _("Hours"),
        columns=_interval_columns(units, forecast=forecast, beside=beside),
        rows=_interval_rows(data, zone, units, show_plan_columns=beside is not None),
        auto_filter=True,
    )
    about_sheet = FactsSheet(
        name=_("About"),
        header=(_("Detail"), _("Value")),
        facts=_about_facts(data, zone, units, is_quarter=is_quarter),
    )
    return render(
        Workbook(
            sheets=(days_sheet, intervals_sheet, about_sheet),
            title=workbook_heading(identity, " " + period),
            constant_memory=True,
        )
    )
