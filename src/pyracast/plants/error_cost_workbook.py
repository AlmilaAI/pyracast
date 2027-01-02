from collections.abc import Iterator, Sequence
from datetime import date
from decimal import Decimal
from typing import cast
from zoneinfo import ZoneInfo

from django.utils.translation import gettext as _
from django.utils.translation import ngettext

from pyracast.error_cost import Direction
from pyracast.plants.display_units import DisplayUnits
from pyracast.plants.error_cost_month import (
    BillingSegment,
    CostPair,
    DayErrorCost,
    ErrorCostGroup,
    MonthErrorCost,
    MonthRateNote,
    NotCalculatedReason,
    ProductionBasis,
    billed_for,
    cost_basis,
    quantize_kurus,
)
from pyracast.plants.report_identity import (
    ReportIdentity,
    export_stem,
    time_zone_label,
    workbook_heading,
)
from pyracast.plants.support_loss import SupportLoss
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


def _identity(data: MonthErrorCost) -> ReportIdentity:
    return ReportIdentity(data.tenant_id, data.workspace_name, data.region_id, data.plant_name)


def error_cost_filename(data: MonthErrorCost) -> str:
    kind = _("error-cost")
    return f"{export_stem(_identity(data))}-{data.month}-{kind}.xlsx"


def _tl(value: Decimal | None) -> CellValue:
    return number(quantize_kurus(value) if value is not None else None, decimals=2)


def _tl_diff(plan: Decimal | None, forecast: Decimal | None) -> CellValue:
    if plan is None or forecast is None:
        return number(None, decimals=2)
    return number(quantize_kurus(forecast - plan), decimals=2)


def _scaled_energy(units: DisplayUnits, value: Decimal | None) -> CellValue:
    return number(units.scale_decimal_mwh(value), decimals=units.hourly_decimals)


def _group_label(group: ErrorCostGroup) -> str:
    labels: dict[ErrorCostGroup, str] = {
        "compared": _("Compared"),
        "no_forecast": _("No forecast"),
        "not_calculated": _("Not calculated"),
    }
    return labels[group]


def _reason_label(reason: NotCalculatedReason | None) -> str | None:
    if reason is None:
        return None
    labels: dict[NotCalculatedReason, str] = {
        "quarter_hour": _("Quarter-hour period"),
        "rate_missing": _("Rate not announced"),
        "curtailed": _("Curtailed"),
        "grid_outage": _("Instructed energy unknown"),
        "missing_output": _("Production missing"),
        "missing_plan": _("Plan missing"),
        "price_out_of_range": _("Market price outside limits, review required"),
        "missing_price": _("Price pending"),
    }
    return labels[reason]


def _direction_label(direction: Direction | None) -> str | None:
    if direction is None:
        return None
    labels: dict[Direction, str] = {
        Direction.SHORT: _("Short"),
        Direction.SURPLUS: _("Surplus"),
        Direction.BALANCED: _("Balanced"),
    }
    return labels[direction]


def _forecast_time(day_row: DayErrorCost, zone: ZoneInfo) -> CellValue:
    if day_row.forecast_calculated_afterwards:
        return text(_("Model forecast"))
    slot = day_row.forecast_slot_at
    return moment(slot.astimezone(zone)) if slot is not None else moment(None)


def _seller_label(segment: BillingSegment) -> str:
    if segment.seller == "aggregator":
        return _("your aggregator")
    if segment.seller == "self":
        return _("your company")
    return segment.seller_other or _("your counterparty")


def _billing_text(segments: Sequence[BillingSegment]) -> str:
    if len({(s.seller, s.seller_other) for s in segments}) == 1:
        segments = segments[:1]
    parts = []
    for segment in segments:
        label = _seller_label(segment)
        if len(segments) > 1:
            span = segment.from_day.isoformat()
            if segment.from_day != segment.to_day:
                span += f"\u2013{segment.to_day.isoformat()}"
            label = _("%(span)s: %(seller)s") % {"span": span, "seller": label}
        parts.append(label)
    if any(segment.seller == "self" for segment in segments):
        parts.append(
            _(
                "If netted with other plants of your company or a balancing group, "
                "the imbalance amount changes."
            )
        )
    if any(segment.seller != "self" for segment in segments):
        parts.append(_("The share passed on to you depends on your contract."))
    return " · ".join(parts)


def _basis_label(basis: ProductionBasis) -> str:
    if basis == "settled":
        return _("Estimated calculation · Calculated with settlement output.")
    if basis == "provisional":
        return _("Estimated calculation with provisional output.")
    return _("Estimated calculation.")


def _format_rate_value(note: MonthRateNote) -> str:
    if note.unit == "choice":
        return _("Stepped") if note.value == "stepped" else _("Plain")
    if note.unit == "ratio" and isinstance(note.value, Decimal):
        pct = (note.value * Decimal(100)).normalize()
        return f"{pct:f}%"
    if note.unit == "TL/MWh" and isinstance(note.value, Decimal):
        return f"{note.value.normalize():f} TL/MWh"
    return f"{note.value} {note.unit}".strip()


def _rate_detail(note: MonthRateNote, month_start: date, month_end: date) -> str:
    value = _format_rate_value(note)
    span = (
        f" ({note.from_day.isoformat()}–{note.to_day.isoformat()})"  # noqa: RUF001
        if note.from_day != month_start or note.to_day != month_end
        else ""
    )
    # The formula's standing shows beside the amounts it leaves open.
    provisional = (
        f" · {_('Not final')}" if not note.is_final and note.code != "imbalance.formula" else ""
    )
    return f"{value}{span} — {note.decision_title}, {note.article}{provisional}"


def _open_column() -> Column:
    return Column(_("Imbalance"), ColumnKind.TEXT)


def _open_cell(is_open: bool) -> CellValue:
    return text(_("Not final") if is_open else None)


def _has_open(data: MonthErrorCost) -> bool:
    return (
        data.compared_plan_imbalance_open
        or data.compared_forecast_imbalance_open
        or data.no_forecast_imbalance_open
    )


def _support_columns() -> tuple[Column, ...]:
    return (
        Column(_("Lost support · total (TL)"), ColumnKind.NUMBER, decimals=2),
        Column(_("Lost support · priced hours"), ColumnKind.NUMBER),
        Column(_("Lost support · last KGÜP (TL)"), ColumnKind.NUMBER, decimals=2),
        Column(_("Lost support · forecast (TL)"), ColumnKind.NUMBER, decimals=2),
        Column(_("Lost support · difference (TL)"), ColumnKind.NUMBER, decimals=2),
        Column(_("Lost support · hours"), ColumnKind.NUMBER),
        Column(_("Lost support · plan only (TL)"), ColumnKind.NUMBER, decimals=2),
        Column(_("Lost support · plan-only hours"), ColumnKind.NUMBER),
        Column(_("Above last KGÜP · priced (MWh)"), ColumnKind.NUMBER, decimals=4),
        Column(_("Above last KGÜP · price unknown (MWh)"), ColumnKind.NUMBER, decimals=4),
        Column(_("Lost support · basis"), ColumnKind.TEXT),
        Column(_("Lost support · hours not calculated"), ColumnKind.TEXT),
    )


def _support_cells(loss: SupportLoss | None, pending: bool = False) -> tuple[CellValue, ...]:
    if loss is None:
        return (text(None),) * (len(_support_columns()) - 1) + (
            text(_("Not calculated") if pending else None),
        )
    labels = {
        "missing_final": _("Last KGÜP missing"),
        "missing_support_price": _("Support price missing"),
        "missing_exchange_rate": _("Exchange rate pending"),
        "missing_direction": _("System direction missing"),
    }
    reasons = [
        f"{labels.get(reason) or _reason_label(cast(NotCalculatedReason, reason))} ({count})"
        for reason, count in loss.not_calculated_by_reason.items()
    ]
    basis = _basis_label(
        "provisional" if loss.provisional else "settled" if loss.plan_mwh is not None else "none"
    )
    if loss.lower_bound:
        basis += " " + _("Multiple units, plan charge shown as at least this amount.")
    return (
        _tl(loss.total_tl),
        integer(loss.priced_hours),
        _tl(loss.plan_tl),
        _tl(loss.forecast_tl),
        _tl(loss.difference_tl),
        integer(loss.hours),
        _tl(loss.plan_only_tl),
        integer(loss.plan_only_hours),
        number(loss.plan_mwh, decimals=4),
        number(loss.candidate_mwh, decimals=4),
        text(basis),
        text(" · ".join(reasons)),
    )


def _day_columns(*, show_plan: bool, show_open: bool) -> tuple[Column, ...]:
    plan_cmp = (
        (Column(_("KGÜP imbalance (TL)"), ColumnKind.NUMBER, decimals=2),) if show_plan else ()
    )
    diff_imb = (
        (Column(_("Imbalance difference (TL)"), ColumnKind.NUMBER, decimals=2),)
        if show_plan
        else ()
    )
    plan_kupst = (Column(_("KGÜP KÜPST (TL)"), ColumnKind.NUMBER, decimals=2),) if show_plan else ()
    diff_kupst = (
        (Column(_("KÜPST difference (TL)"), ColumnKind.NUMBER, decimals=2),) if show_plan else ()
    )
    nofc_plan = (
        (
            Column(_("No-forecast imbalance hours"), ColumnKind.NUMBER),
            Column(_("No-forecast KÜPST hours"), ColumnKind.NUMBER),
            Column(_("No-forecast plan imbalance (TL)"), ColumnKind.NUMBER, decimals=2),
            Column(_("No-forecast plan KÜPST (TL)"), ColumnKind.NUMBER, decimals=2),
        )
        if show_plan
        else ()
    )
    return (
        Column(_("Date"), ColumnKind.DAY),
        Column(_("Compared hours"), ColumnKind.NUMBER),
        *(
            (
                Column(_("Imbalance hours"), ColumnKind.NUMBER),
                Column(_("KÜPST hours"), ColumnKind.NUMBER),
            )
            if show_plan
            else ()
        ),
        *plan_cmp,
        Column(_("Forecast imbalance (TL)"), ColumnKind.NUMBER, decimals=2),
        *diff_imb,
        *plan_kupst,
        Column(_("Forecast KÜPST (TL)"), ColumnKind.NUMBER, decimals=2),
        *diff_kupst,
        Column(_("Outage hours"), ColumnKind.NUMBER),
        Column(_("No-forecast hours"), ColumnKind.NUMBER),
        *nofc_plan,
        Column(_("Not calculated hours"), ColumnKind.NUMBER),
        Column(_("Forecast time"), ColumnKind.MOMENT),
        Column(_("Provisional"), ColumnKind.TEXT),
        *((_open_column(),) if show_open else ()),
    )


def _day_rows(
    data: MonthErrorCost, zone: ZoneInfo, *, show_plan: bool
) -> Iterator[tuple[CellValue, ...]]:
    for row in data.days:
        cmp_p = row.compared_plan
        cmp_f = row.compared_forecast
        nofc_p = row.no_forecast_plan
        plan_cmp = (_tl(cmp_p.imbalance_tl if cmp_p else None),) if show_plan else ()
        diff_imb = (
            (
                _tl_diff(
                    cmp_p.imbalance_tl if cmp_p else None, cmp_f.imbalance_tl if cmp_f else None
                ),
            )
            if show_plan
            else ()
        )
        plan_kupst = (_tl(cmp_p.kupst_tl if cmp_p else None),) if show_plan else ()
        diff_kupst = (
            (
                _tl_diff(
                    cmp_p.kupst_tl if cmp_p and not cmp_p.kupst_lower_bound else None,
                    cmp_f.kupst_tl if cmp_f else None,
                ),
            )
            if show_plan
            else ()
        )
        nofc_cells = (
            (
                integer(nofc_p.imbalance_hours if nofc_p else 0),
                integer(nofc_p.kupst_hours if nofc_p else 0),
                _tl(nofc_p.imbalance_tl if nofc_p else None),
                _tl(nofc_p.kupst_tl if nofc_p else None),
            )
            if show_plan
            else ()
        )
        yield (
            day(row.date),
            integer(row.compared_hours),
            *(
                (
                    integer(cmp_p.imbalance_hours if cmp_p else 0),
                    integer(cmp_p.kupst_hours if cmp_p else 0),
                )
                if show_plan
                else ()
            ),
            *plan_cmp,
            _tl(cmp_f.imbalance_tl if cmp_f else None),
            *diff_imb,
            *plan_kupst,
            _tl(cmp_f.kupst_tl if cmp_f else None),
            *diff_kupst,
            integer(row.outage_hours),
            integer(row.no_forecast_hours),
            *nofc_cells,
            integer(row.not_calculated_hours),
            _forecast_time(row, zone),
            text(_("Yes") if row.provisional_production else None),
            *(
                (
                    _open_cell(
                        row.compared_plan_imbalance_open
                        or row.compared_forecast_imbalance_open
                        or row.no_forecast_imbalance_open
                    ),
                )
                if _has_open(data)
                else ()
            ),
            *(_support_cells(row.support_loss, row.support_pending) if data.support_loss else ()),
        )


def _hour_columns(
    units: DisplayUnits, *, show_plan: bool, show_last: bool, show_open: bool
) -> tuple[Column, ...]:
    energy_unit = {"unit": units.energy}
    decimals = units.hourly_decimals
    plan_energy = tuple(
        Column(label % energy_unit, ColumnKind.NUMBER, decimals=decimals)
        for label, visible in (
            (_("First KGÜP (%(unit)s)"), show_plan),
            (_("Last KGÜP (%(unit)s)"), show_last),
        )
        if visible
    )
    plan_costs = (
        (
            Column(_("KGÜP imbalance (TL)"), ColumnKind.NUMBER, decimals=2),
            Column(_("KGÜP KÜPST (TL)"), ColumnKind.NUMBER, decimals=2),
        )
        if show_plan
        else ()
    )
    return (
        Column(_("Date"), ColumnKind.DAY),
        Column(_("Start"), ColumnKind.TIME),
        Column(_("End"), ColumnKind.TIME),
        Column(_("Group"), ColumnKind.TEXT),
        Column(_("Reason"), ColumnKind.TEXT),
        Column(_("Outage"), ColumnKind.TEXT),
        Column(_("Output (%(unit)s)") % energy_unit, ColumnKind.NUMBER, decimals=decimals),
        *plan_energy,
        Column(_("Forecast (%(unit)s)") % energy_unit, ColumnKind.NUMBER, decimals=decimals),
        Column(_("PTF (TL/MWh)"), ColumnKind.NUMBER, decimals=2),
        Column(_("SMF (TL/MWh)"), ColumnKind.NUMBER, decimals=2),
        Column(_("System direction"), ColumnKind.TEXT),
        *plan_costs,
        Column(_("Forecast imbalance (TL)"), ColumnKind.NUMBER, decimals=2),
        Column(_("Forecast KÜPST (TL)"), ColumnKind.NUMBER, decimals=2),
        Column(_("Provisional"), ColumnKind.TEXT),
        *((_open_column(),) if show_open else ()),
    )


def _hour_rows(
    data: MonthErrorCost, zone: ZoneInfo, units: DisplayUnits, *, show_plan: bool
) -> Iterator[tuple[CellValue, ...]]:
    for day_row in data.days:
        for hour in day_row.hours:
            start = hour.start.astimezone(zone)
            end = hour.end.astimezone(zone)
            crosses_transition = start.utcoffset() != end.utcoffset()
            plan_energy = (
                *((_scaled_energy(units, hour.plan_mwh),) if show_plan else ()),
                *(
                    (_scaled_energy(units, hour.final_plan_mwh),)
                    if show_plan or data.support_loss
                    else ()
                ),
            )
            plan_costs = (_tl(hour.plan_imbalance_tl), _tl(hour.plan_kupst_tl)) if show_plan else ()
            yield (
                day(day_row.date),
                clock_time(start, show_offset=crosses_transition),
                clock_time(end, show_offset=crosses_transition),
                text(_group_label(hour.group)),
                text(_reason_label(hour.reason)),
                text(_("Yes") if hour.outage else None),
                _scaled_energy(units, hour.actual_mwh),
                *plan_energy,
                _scaled_energy(units, hour.forecast_mwh),
                _tl(hour.ptf),
                _tl(hour.smf),
                text(_direction_label(hour.direction)),
                *plan_costs,
                _tl(hour.forecast_imbalance_tl),
                _tl(hour.forecast_kupst_tl),
                text(_("Yes") if hour.provisional_production else None),
                *((_open_cell(hour.imbalance_open),) if _has_open(data) else ()),
                *(
                    _support_cells(hour.support_loss, day_row.support_pending)
                    if data.support_loss
                    else ()
                ),
            )


def _compared_about_facts(data: MonthErrorCost, *, show_plan: bool) -> list[FactRow]:
    rows: list[FactRow] = [
        FactRow(
            _("Compared"),
            text(
                _("%(hours)d hours, %(days)d days")
                % {"hours": data.compared_hours, "days": data.compared_days}
            ),
        )
    ]
    if data.calculated_afterwards_days > 0:
        summary = (
            _("Model forecast.")
            if data.calculated_afterwards_days == data.compared_days
            else ngettext(
                "Model forecast on %(count)d day, KGÜP forecast on the rest.",
                "Model forecast on %(count)d days, KGÜP forecast on the rest.",
                data.calculated_afterwards_days,
            )
            % {"count": data.calculated_afterwards_days}
        )
        explanation = _(
            "What would our model have forecast that day? "
            "Calculated with the previous day's weather forecasts."
        )
        rows.append(FactRow(_("Forecast note"), text(f"{summary} {explanation}")))
    rows.append(FactRow(_("Who is billed"), text(_billing_text(billed_for(data, "compared")))))
    forecast = cast(CostPair, data.compared_forecast)
    plan = data.compared_plan if show_plan else None
    if data.compared_plan_imbalance_open or data.compared_forecast_imbalance_open:
        rows.append(FactRow(_("Imbalance"), _open_cell(True)))
    if plan is not None:
        rows.append(FactRow(_("Imbalance hours"), integer(plan.imbalance_hours)))
        rows.append(FactRow(_("KÜPST hours"), integer(plan.kupst_hours)))
        rows.append(FactRow(_("KGÜP imbalance (TL)"), _tl(plan.imbalance_tl)))
    rows.append(FactRow(_("Forecast imbalance (TL)"), _tl(forecast.imbalance_tl)))
    if plan is not None:
        rows.append(
            FactRow(
                _("Imbalance difference (TL)"),
                _tl_diff(plan.imbalance_tl, forecast.imbalance_tl),
            )
        )
        rows.append(FactRow(_("KGÜP KÜPST (TL)"), _tl(plan.kupst_tl)))
    rows.append(FactRow(_("Forecast KÜPST (TL)"), _tl(forecast.kupst_tl)))
    if plan is not None and not plan.kupst_lower_bound:
        rows.append(
            FactRow(
                _("KÜPST difference (TL)"),
                _tl_diff(plan.kupst_tl, forecast.kupst_tl),
            )
        )
    return rows


def _excluded_about_facts(data: MonthErrorCost) -> list[FactRow]:
    rows: list[FactRow] = []
    if data.outage_hours > 0:
        label = ngettext("%(count)d hour", "%(count)d hours", data.outage_hours) % {
            "count": data.outage_hours
        }
        rows.append(FactRow(_("Outage hours"), text(label)))
    if data.no_forecast_hours > 0:
        label = ngettext("%(count)d hour", "%(count)d hours", data.no_forecast_hours) % {
            "count": data.no_forecast_hours
        }
        plan = data.no_forecast_plan
        title = _("Plan only without a forecast") if plan is not None else _("No-forecast hours")
        rows.append(FactRow(title, text(label)))
        if plan is not None:
            rows.append(
                FactRow(
                    _("Plan-only basis"), text(_basis_label(cost_basis(data.days, "no_forecast")))
                )
            )
            rows.append(
                FactRow(
                    _("Billed for plan-only hours"),
                    text(_billing_text(billed_for(data, "no_forecast"))),
                )
            )
            if data.no_forecast_imbalance_open:
                rows.append(FactRow(_("No-forecast imbalance"), _open_cell(True)))
            rows.append(FactRow(_("No-forecast imbalance hours"), integer(plan.imbalance_hours)))
            rows.append(FactRow(_("No-forecast KÜPST hours"), integer(plan.kupst_hours)))
            rows.append(FactRow(_("No-forecast plan imbalance (TL)"), _tl(plan.imbalance_tl)))
            rows.append(FactRow(_("No-forecast plan KÜPST (TL)"), _tl(plan.kupst_tl)))
    if data.not_calculated_hours > 0:
        parts = [
            f"{_reason_label(reason)}: {count}"
            for reason, count in data.not_calculated_by_reason.items()
        ]
        rows.append(
            FactRow(
                _("Not calculated"),
                text(f"{data.not_calculated_hours} ({', '.join(parts)})"),
            )
        )
    return rows


def _about_facts(data: MonthErrorCost, zone: ZoneInfo) -> tuple[FactRow, ...]:
    identity = _identity(data)
    show_plan = data.plan_mode != "unpublished_2027"
    rows: list[FactRow] = [
        FactRow(_("Workspace"), text(identity.workspace_label)),
        FactRow(_("Plant"), text(identity.plant_label)),
        FactRow(_("Month"), text(data.month)),
        FactRow(_("First day"), day(data.start_date)),
        FactRow(_("Last day"), day(data.end_date)),
        FactRow(
            _("Time zone"),
            text(
                time_zone_label(data.timezone, start_date=data.start_date, end_date=data.end_date)
            ),
        ),
        FactRow(_("Calculated at"), moment(data.evaluated_at.astimezone(zone))),
    ]

    if data.quarter_hour_unsupported:
        rows.append(
            FactRow(_("Status"), text(_("Calculations for this period are not available yet.")))
        )
    elif data.rates_missing_all:
        rows.append(
            FactRow(_("Status"), text(_("Market rates for this period have not been announced.")))
        )
    else:
        basis_text = _basis_label(cost_basis(data.days, "compared"))
        plan_note = (
            _("First plans are not published for this period.")
            if data.plan_mode == "unpublished_2027"
            else _("First KGÜP was used in place of actual sales.")
        )
        rows.append(
            FactRow(
                _("Basis"),
                text(f"{basis_text} {plan_note} " + _("Past forecasts include recorded outages.")),
            )
        )
        if data.plan_mode == "paired":
            reference = _("Last KGÜP") if data.kupst_plan == "last" else _("First KGÜP")
            if any(
                pair and pair.kupst_lower_bound
                for pair in (data.compared_plan, data.no_forecast_plan)
            ):
                reference += " · " + _("Multiple units, plan charge shown as at least this amount.")
            rows.append(FactRow(_("KÜPST plan"), text(reference)))
        if data.compared_hours > 0:
            rows.extend(_compared_about_facts(data, show_plan=show_plan))
        rows.extend(_excluded_about_facts(data))

    if not (data.compared_hours > 0 and data.calculated_afterwards_days > 0) and any(
        d.forecast_calculated_afterwards for d in data.days
    ):
        rows.append(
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

    if not data.compared_hours and not data.no_forecast_plan:
        rows.append(FactRow(_("Who is billed"), text(_billing_text(data.billing_segments))))

    rows.append(
        FactRow(
            _("Not included"),
            text(_("Intraday trades, own consumption and instructions are not included.")),
        )
    )
    if data.fault_surcharge_segments:
        if len(data.fault_surcharge_segments) == 1:
            seg = data.fault_surcharge_segments[0]
            fault_text = _(
                "With %(count)d or more fault entries in a month, "
                "the deviation charge rises by %(percent)d%%."
            ) % {"count": seg.threshold, "percent": seg.increase_percent}
        else:
            fault_text = "; ".join(
                _(
                    "%(from_day)s–%(to_day)s: with %(count)d or more fault entries, "  # noqa: RUF001
                    "deviation charge rises by %(percent)d%%"
                )
                % {
                    "from_day": seg.from_day.isoformat(),
                    "to_day": seg.to_day.isoformat(),
                    "count": seg.threshold,
                    "percent": seg.increase_percent,
                }
                for seg in data.fault_surcharge_segments
            )
        rows.append(FactRow(_("Fault entries"), text(fault_text)))
    if data.support_loss:
        rows.extend(
            FactRow(column.title, value)
            for column, value in zip(
                _support_columns(), _support_cells(data.support_loss), strict=True
            )
        )
        if billed := billed_for(data, "support"):
            rows.append(FactRow(_("Lost support · billed to"), text(_billing_text(billed))))
    elif data.support_pending:
        rows.append(FactRow(_("Support"), text(_("Lost support is not calculated."))))

    for note in data.rates_used:
        rows.append(
            FactRow(
                note.title,
                text(_rate_detail(note, data.start_date, data.end_date)),
            )
        )

    return tuple(rows)


def error_cost_workbook(data: MonthErrorCost) -> bytes:
    units = data.display_units
    show_plan = data.plan_mode != "unpublished_2027"
    zone = ZoneInfo(data.timezone)
    identity = _identity(data)

    support = _support_columns() if data.support_loss else ()
    days_sheet = TableSheet(
        name=_("Days"),
        columns=_day_columns(show_plan=show_plan, show_open=_has_open(data)) + support,
        rows=_day_rows(data, zone, show_plan=show_plan),
        auto_filter=True,
    )
    hours_sheet = TableSheet(
        name=_("Hours"),
        columns=_hour_columns(
            units,
            show_plan=show_plan,
            show_last=show_plan or bool(support),
            show_open=_has_open(data),
        )
        + support,
        rows=_hour_rows(data, zone, units, show_plan=show_plan),
        auto_filter=True,
    )
    about_sheet = FactsSheet(
        name=_("About"),
        header=(_("Detail"), _("Value")),
        facts=_about_facts(data, zone),
    )
    return render(
        Workbook(
            sheets=(days_sheet, hours_sheet, about_sheet),
            title=workbook_heading(identity, " " + data.month),
            constant_memory=True,
        )
    )
