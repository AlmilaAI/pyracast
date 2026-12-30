from collections.abc import Iterator
from decimal import Decimal
from zoneinfo import ZoneInfo

from django.utils.formats import number_format
from django.utils.translation import gettext as _
from django.utils.translation import ngettext

from pyracast.plants.day_reason import DayReason
from pyracast.plants.display_units import DisplayUnits
from pyracast.plants.performance import (
    ComparedDay,
    ComparedInterval,
    ComparisonResult,
    LeftOutCause,
    PeriodScore,
    ScoreEvidence,
    score_evidence,
    worst_interval,
)
from pyracast.plants.plan_comparison import SHARE_QUANTUM, ComparisonSide, rounded_decimal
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
    InternalLink,
    TableSheet,
    TimeCell,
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
    return f"{export_stem(_identity(data))}-{data.start_date}-{data.end_date}-{kind}.xlsx"


def _scaled_decimal(units: DisplayUnits, value: Decimal | None, *, decimals: int) -> CellValue:
    return number(units.scale_decimal_mwh(value), decimals=decimals)


def _share_label(name: str) -> str:
    return f"{name} {_('Error / production')} (%)"


def _percentage(value: Decimal | None) -> CellValue:
    return number(
        None if value is None else rounded_decimal(value, quantum=SHARE_QUANTUM) * 100, decimals=1
    )


def _forecast_time(day_row: ComparedDay, zone: ZoneInfo) -> CellValue:
    if day_row.forecast_calculated_afterwards:
        return text(_("Model forecast"))
    slot = day_row.forecast_slot_at
    return moment(slot.astimezone(zone)) if slot is not None else moment(None)


def _reason_label(reason: DayReason | None) -> str | None:
    if reason is None:
        return None
    labels: dict[DayReason, str] = {
        DayReason.FORECAST_NOT_AVAILABLE: _("No forecast"),
        DayReason.NO_FORECAST_AT_TIME: _("No forecast at this time"),
        DayReason.NO_FORECAST_BEFORE_1530: _("No forecast before 15:30"),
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


def _coverage_label(data: ComparisonResult, evidence: ScoreEvidence, *, is_quarter: bool) -> str:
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
    notes = [label]
    if evidence.provisional != "none":
        notes.append(_("Provisional") if evidence.provisional == "all" else _("Partly provisional"))
    if evidence.calculated_afterwards_days:
        notes.append(
            _("Model forecast")
            if evidence.calculated_afterwards_days == data.compared_days
            else ngettext(
                "Model forecast on %(count)d day, live forecast on the rest.",
                "Model forecast on %(count)d days, live forecast on the rest.",
                evidence.calculated_afterwards_days,
            )
            % {"count": evidence.calculated_afterwards_days}
        )
    return " · ".join(notes)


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
        _("Production in compared quarter hours (%(unit)s)")
        if is_quarter
        else _("Production in compared hours (%(unit)s)")
    )
    return template % {"unit": units.energy}


def _about_facts(
    data: ComparisonResult, zone: ZoneInfo, units: DisplayUnits, *, is_quarter: bool
) -> tuple[FactRow, ...]:
    identity = _identity(data)
    decimals = units.summary_decimals
    evidence = score_evidence(data, units.summary_quantum_mwh)
    verdict = _verdict(data, evidence, units)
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
        *([FactRow(_("Forecast time"), text(data.forecast_time))] if data.forecast_time else []),
        FactRow(_("Coverage"), text(_coverage_label(data, evidence, is_quarter=is_quarter))),
        *([FactRow(_("Result"), text(verdict))] if verdict else []),
        FactRow(
            _error_total_label(_("Forecast"), units, is_quarter=is_quarter),
            _scaled_decimal(units, data.forecast_error_total_mwh, decimals=decimals),
        ),
        FactRow(
            _error_average_label(_("Forecast"), units, is_quarter=is_quarter),
            _scaled_decimal(units, data.forecast_error_average_mwh, decimals=decimals),
        ),
        FactRow(_share_label(_("Forecast")), _percentage(data.forecast_error_share)),
    ]
    if data.plan_state != "none":
        if data.plan_state == "late":
            plan_total: CellValue = text(_("After 15:30"))
            plan_average: CellValue = text(_("After 15:30"))
        else:
            plan_total = _scaled_decimal(units, data.plan_error_total_mwh, decimals=decimals)
            plan_average = _scaled_decimal(units, data.plan_error_average_mwh, decimals=decimals)
        rows.extend(
            (
                FactRow(
                    _error_total_label(_("KGÜP (production plan)"), units, is_quarter=is_quarter),
                    plan_total,
                ),
                FactRow(
                    _error_average_label(_("KGÜP (production plan)"), units, is_quarter=is_quarter),
                    plan_average,
                ),
                FactRow(
                    _share_label(_("KGÜP (production plan)")), _percentage(data.plan_error_share)
                ),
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
    sources = {source for day_row in data.counted_days for source in day_row.production_sources}
    if sources:
        labels = {
            "settlement_injection": _("Settlement (UEVM)"),
            "realtime_generation": _("Provisional meter values"),
            "manual": _("Uploaded or typed in"),
        }
        named = (label for source, label in labels.items() if source in sources)
        yield FactRow(_("Production"), text("; ".join(named)))
    if data.plan_state != "none":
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
        copied = _("KGÜP matches the rounded forecast on the only day compared.")
    else:
        copied = _("KGÜP matches the rounded forecast on %(copied)d of %(days)d days.") % {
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


def _verdict(
    score: ComparedDay | PeriodScore, evidence: ScoreEvidence, units: DisplayUnits
) -> str | None:
    gap = evidence.gap_mwh
    if gap is None:
        return None
    if not gap:
        return _("Equal errors")
    template = (
        _("%(side)s is closer by %(gap)s MWh per hour.")
        if evidence.per_interval
        else _("%(side)s is closer by %(gap)s MWh.")
    )
    return template % {
        "side": _("Forecast") if score.lower_error == "forecast" else "KGÜP",
        "gap": number_format(
            gap,
            force_grouping=True,
            decimal_pos=units.summary_decimals + (3 if units.scale == 1000 else 0),
        ),
    }


def _jump(
    day_row: ComparedDay,
    side: ComparisonSide,
    zone: ZoneInfo,
    units: DisplayUnits,
    sheet: str,
    first_row: int,
) -> CellValue:
    target = worst_interval(day_row, side)
    if target is None:
        return text(None)
    hour = day_row.hours[target.index]
    start = target.start.astimezone(zone)
    clock = clock_time(
        start, show_offset=start.utcoffset() != hour.end.astimezone(zone).utcoffset()
    )
    label = start.strftime("%H:%M")
    if isinstance(clock, TimeCell) and clock.utc_offset:
        label += f" ({clock.utc_offset})"
    sign = "+" if target.difference > 0 else "\u2212"
    value = number_format(
        abs(target.difference) * units.scale, decimal_pos=units.hourly_decimals, force_grouping=True
    )
    label += f" · {sign}{value} {units.energy}"
    if target.ties:
        label += " " + _("(+%(count)d tied)") % {"count": target.ties}
    return InternalLink(label, sheet, first_row + target.index, 5 if side == "forecast" else 7)


def _day_columns(
    units: DisplayUnits, *, show_plan_columns: bool, show_updates: bool, is_quarter: bool
) -> tuple[Column, ...]:
    decimals = units.summary_decimals
    count_title = _("Compared quarter hours") if is_quarter else _("Compared hours")
    plan_column: tuple[Column, ...] = (
        (
            Column(
                _error_total_label("KGÜP", units, is_quarter=is_quarter),
                ColumnKind.NUMBER,
                decimals=decimals,
            ),
        )
        if show_plan_columns
        else ()
    )
    return (
        Column(_("Date"), ColumnKind.DAY),
        Column(_("Forecast time"), ColumnKind.MOMENT),
        *((Column(_("Updated"), ColumnKind.MOMENT),) if show_updates else ()),
        Column(count_title, ColumnKind.NUMBER),
        *((Column(_("Result"), ColumnKind.TEXT),) if show_plan_columns else ()),
        Column(
            _compared_production_label(units, is_quarter=is_quarter),
            ColumnKind.NUMBER,
            decimals=decimals,
        ),
        Column(
            _error_total_label(_("Forecast"), units, is_quarter=is_quarter),
            ColumnKind.NUMBER,
            decimals=decimals,
        ),
        *plan_column,
        Column(_share_label(_("Forecast")), ColumnKind.NUMBER, decimals=1),
        *(
            (Column(_share_label("KGÜP"), ColumnKind.NUMBER, decimals=1),)
            if show_plan_columns
            else ()
        ),
        Column(_("Largest forecast difference"), ColumnKind.TEXT),
        *((Column(_("Largest KGÜP difference"), ColumnKind.TEXT),) if show_plan_columns else ()),
        Column(_("Provisional"), ColumnKind.TEXT),
        Column(_("Status"), ColumnKind.TEXT),
    )


def _day_rows(
    data: ComparisonResult, zone: ZoneInfo, units: DisplayUnits, *, show_plan_columns: bool
) -> Iterator[tuple[CellValue, ...]]:
    show_updates = _shows_updates(data)
    decimals = units.summary_decimals
    sheet = _("15 minutes") if data.comparison_interval_minutes == 15 else _("Hours")
    first_row = 1
    for day_row in data.days:
        evidence = score_evidence(day_row, units.summary_quantum_mwh)
        provisional = (
            evidence.provisional if day_row.score_intervals else day_row.provisional_production
        )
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
            _forecast_time(day_row, zone),
            *update_cell,
            integer(day_row.score_intervals),
            *((text(_verdict(day_row, evidence, units)),) if show_plan_columns else ()),
            _scaled_decimal(units, day_row.compared_production_mwh, decimals=decimals),
            _scaled_decimal(units, day_row.forecast_error_total_mwh, decimals=decimals),
            *plan_cell,
            _percentage(day_row.forecast_error_share),
            *((_percentage(day_row.plan_error_share),) if show_plan_columns else ()),
            _jump(day_row, "forecast", zone, units, sheet, first_row),
            *(
                (_jump(day_row, "plan", zone, units, sheet, first_row),)
                if show_plan_columns
                else ()
            ),
            text(
                _("Partly provisional")
                if provisional == "some"
                else _("Yes")
                if provisional == "all"
                else None
            ),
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
        first_row += len(day_row.hours)


def _interval_columns(units: DisplayUnits, *, show_plan_columns: bool) -> tuple[Column, ...]:
    energy_unit = {"unit": units.energy}
    decimals = units.hourly_decimals
    plan_columns: tuple[Column, ...] = (
        (
            Column(_("KGÜP (%(unit)s)") % energy_unit, ColumnKind.NUMBER, decimals=decimals),
            Column(
                _("Output \u2212 KGÜP (%(unit)s)") % energy_unit,
                ColumnKind.NUMBER,
                decimals=decimals,
            ),
        )
        if show_plan_columns
        else ()
    )
    return (
        Column(_("Date"), ColumnKind.DAY),
        Column(_("Start"), ColumnKind.TIME),
        Column(_("End"), ColumnKind.TIME),
        Column(_("Output (%(unit)s)") % energy_unit, ColumnKind.NUMBER, decimals=decimals),
        Column(_("Forecast (%(unit)s)") % energy_unit, ColumnKind.NUMBER, decimals=decimals),
        Column(
            _("Output \u2212 forecast (%(unit)s)") % energy_unit,
            ColumnKind.NUMBER,
            decimals=decimals,
        ),
        *plan_columns,
        Column(_("Status"), ColumnKind.TEXT),
        Column(_("Provisional"), ColumnKind.TEXT),
        Column(_("Forecast time"), ColumnKind.MOMENT),
    )


def _interval_rows(
    data: ComparisonResult, zone: ZoneInfo, units: DisplayUnits, *, show_plan_columns: bool
) -> Iterator[tuple[CellValue, ...]]:
    decimals = units.hourly_decimals
    for day_row in data.days:
        slot = _forecast_time(day_row, zone)
        for hour in day_row.hours:
            start = hour.start.astimezone(zone)
            end = hour.end.astimezone(zone)
            crosses_transition = start.utcoffset() != end.utcoffset()
            plan_cells: tuple[CellValue, ...] = (
                (
                    _scaled_decimal(units, hour.planned_energy_mwh, decimals=decimals),
                    number(
                        units.scale_decimal_mwh(hour.plan_error_mwh), decimals=decimals, signed=True
                    ),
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
                number(
                    units.scale_decimal_mwh(hour.forecast_error_mwh), decimals=decimals, signed=True
                )
                if hour.scored
                else number(None),
                *plan_cells,
                text(_interval_status(hour)),
                text(_("Yes") if hour.provisional_production else None),
                slot,
            )


def comparison_workbook(data: ComparisonResult) -> bytes:
    units = data.display_units
    is_quarter = data.comparison_interval_minutes == 15
    show_plan_columns = data.plan_state in {"paired", "missing"}
    zone = ZoneInfo(data.timezone)
    identity = _identity(data)
    period = f"{data.start_date}\u2013{data.end_date}"

    days_sheet = TableSheet(
        name=_("Days"),
        columns=_day_columns(
            units,
            show_plan_columns=show_plan_columns,
            show_updates=_shows_updates(data),
            is_quarter=is_quarter,
        ),
        rows=_day_rows(data, zone, units, show_plan_columns=show_plan_columns),
        auto_filter=True,
    )
    intervals_sheet = TableSheet(
        name=_("15 minutes") if is_quarter else _("Hours"),
        columns=_interval_columns(units, show_plan_columns=show_plan_columns),
        rows=_interval_rows(data, zone, units, show_plan_columns=show_plan_columns),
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
