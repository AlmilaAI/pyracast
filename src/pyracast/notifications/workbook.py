from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime, timedelta
from typing import TYPE_CHECKING
from zoneinfo import ZoneInfo

from django.utils.translation import gettext as _
from django.utils.translation import pgettext

from pyracast.local_time import local_day_bounds
from pyracast.notifications.formats import day_text, utc_offset
from pyracast.notifications.presentation import Figure, figure, interval_value, listed_intervals
from pyracast.notifications.report_notes import (
    NBSP,
    assumed_state_line,
    back_in_service_notes,
    other_figure_name,
    stale_notice,
    unchecked_outages_line,
    update_status_line,
)
from pyracast.plants.intervals import require_forecast_interval
from pyracast.plants.plan_source import MARKET_ZONE
from pyracast.plants.report_identity import workbook_heading
from pyracast.xlsx import (
    CellValue,
    DocumentBlock,
    DocumentColumn,
    DocumentSection,
    DocumentSheet,
    Workbook,
    clock_time,
    day,
    number,
    render,
)

if TYPE_CHECKING:
    from pyracast.notifications.presentation import (
        ForecastReport,
        OtherDay,
        ReportDay,
        ReportInterval,
    )


def _notes(
    report: ForecastReport,
    days: Sequence[ReportDay],
    figures: Sequence[Figure],
) -> tuple[str, ...]:
    headline, detail = stale_notice(report)
    notes = [f"{headline} {detail}".strip()] if headline else []
    if report.details_to_check:
        notes.append(str(report.details_to_check.text))
    included = [shown for shown in figures if shown.outage == "included"]
    if any(not shown.outage_planned for shown in included):
        notes.append(_("The Forecast column includes the recorded full outage."))
    if any(shown.outage_planned for shown in included):
        notes.append(_("The Forecast column includes the planned full outage."))
    for item, shown in zip(days, figures, strict=True):
        values = {"date": day_text(item.day)}
        if shown.gap == "missing":
            notes.append(_("%(date)s: no forecast data.") % values)
        elif shown.gap == "incomplete":
            notes.append(
                _("%(date)s: data is missing for part of the day; no daily total.") % values
            )
        elif shown.outage_unknown:
            notes.append(_("%(date)s: an outage of unknown effect is not included.") % values)
        elif shown.outage in ("excluded", "unknown"):
            notes.append(_("%(date)s: the recorded outage is not included.") % values)
    today, tomorrow = report.days[0].day, report.days[-1].day
    if state := report.state_in_service:
        line = assumed_state_line(state, report)
        notes.append(f"{day_text(tomorrow)}: {line.replace(NBSP, ' ')}")
    notes.extend(back_in_service_notes(report))
    if unchecked := unchecked_outages_line(report):
        notes.append(unchecked)
    updates = [update_status_line(item, timezone=report.timezone, today=today) for item in days]
    if any(updates):
        if len(set(updates)) == 1:
            notes.append(updates[0])
        else:
            notes.extend(
                f"{day_text(item.day)}: {line}"
                for item, line in zip(days, updates, strict=True)
                if line
            )
    return tuple(notes)


def _zone_text(report: ForecastReport) -> str:
    if report.timezone == MARKET_ZONE.key:
        return _("Türkiye time")
    zone = ZoneInfo(report.timezone)
    reference = datetime.combine(report.days[-1].day, datetime.min.time(), zone)
    return _("Times in %(offset)s") % {"offset": utc_offset(reference)}


def _value_columns(
    report: ForecastReport, other: OtherDay | None, *, span: int
) -> tuple[DocumentColumn, ...]:
    unit = report.display_units.energy
    forecast = _("Forecast (%(unit)s)") % {"unit": unit}
    if other is None:
        return (DocumentColumn(forecast, span=span),)
    name = other_figure_name(other.assumption)
    return DocumentColumn(forecast), DocumentColumn(f"{name} ({unit})")


def _daily_block(
    report: ForecastReport, days: Sequence[tuple[ReportDay, Figure]], *, span: int
) -> DocumentBlock:
    units = report.display_units

    def total(value: float | None) -> CellValue:
        return number(units.round_summary(value), decimals=units.summary_decimals)

    other = next((item.other for item, _shown in days if item.other), None)
    rows: list[tuple[CellValue, ...]] = [
        (
            day(item.day),
            total(shown.value),
            *([total(item.other.day.total if item.other else None)] if other else []),
        )
        for item, shown in days
    ]
    columns = (DocumentColumn(_("Date"), span=2), *_value_columns(report, other, span=span))
    return DocumentBlock(columns=columns, rows=tuple(rows))


def _daily_section(
    report: ForecastReport,
    days: Sequence[ReportDay],
    figures: Sequence[Figure],
    *,
    span: int,
) -> DocumentSection:
    shown = tuple(zip(days, figures, strict=True))
    # One table, unless the two days ask different things of their outage.
    names = {item.other.assumption for item in days if item.other}
    tables = [shown] if len(names) < 2 else [(entry,) for entry in shown]
    return DocumentSection(
        heading=_("Daily totals"),
        blocks=tuple(_daily_block(report, table, span=span) for table in tables),
        notes=_notes(report, days, figures),
    )


def _interval_section(
    report: ForecastReport,
    entries: Sequence[tuple[ReportDay, Figure, tuple[ReportInterval, ...]]],
    *,
    heading: str,
    span: int,
) -> DocumentSection:
    units = report.display_units
    zone = ZoneInfo(report.timezone)
    blocks: list[DocumentBlock] = []
    for item, shown, intervals in entries:
        start, end = local_day_bounds(item.day, report.timezone)
        offset = end - start != timedelta(days=1)
        rows: list[tuple[CellValue, ...]] = []
        for slot in listed_intervals(intervals, units):
            cells: list[CellValue] = [
                clock_time(slot.start.astimezone(zone), show_offset=offset),
                clock_time(slot.end.astimezone(zone), show_offset=offset),
                number(
                    units.round_hourly(interval_value(slot, shown)),
                    decimals=units.hourly_decimals,
                ),
            ]
            if item.other:
                energy = units.round_hourly(item.other.energy(slot))
                cells.append(number(energy, decimals=units.hourly_decimals))
            rows.append(tuple(cells))
        columns = (
            DocumentColumn(_("From")),
            DocumentColumn(_("To")),
            *_value_columns(report, item.other, span=span),
        )
        blocks.append(DocumentBlock(banner=day(item.day), columns=columns, rows=tuple(rows)))
    return DocumentSection(heading=heading, blocks=tuple(blocks))


def build_workbook(report: ForecastReport) -> bytes:
    require_forecast_interval(report.resolution_minutes)
    ordered_days = tuple(reversed(report.mailed_days))
    figures = [figure(item) for item in ordered_days]
    span = 2 if any(item.other for item in ordered_days) else 1
    hourly_entries = [
        (item, shown, item.intervals) for item, shown in zip(ordered_days, figures, strict=True)
    ]
    sections = [
        _daily_section(report, ordered_days, figures, span=span),
        _interval_section(report, hourly_entries, heading=_("Hourly values"), span=span),
    ]
    quarter_entries = [
        (item, shown, item.listed_quarters)
        for item, shown in zip(ordered_days, figures, strict=True)
        if item.quarter_intervals
    ]
    if quarter_entries:
        sections.append(
            _interval_section(
                report,
                quarter_entries,
                heading=_("15-minute values"),
                span=span,
            )
        )
    sheet = DocumentSheet(
        name=pgettext("workbook sheet", "Forecast"),
        title=workbook_heading(report),
        subtitles=(_("Generation forecast"), _zone_text(report)),
        sections=tuple(sections),
    )
    return render(
        Workbook(
            sheets=(sheet,),
            title=workbook_heading(report, " " + day_text(report.days[-1].day)),
            constant_memory=False,
            created=report.prepared_at,
        )
    )
