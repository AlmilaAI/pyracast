from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from math import fsum
from typing import TYPE_CHECKING, cast
from zoneinfo import ZoneInfo

from django.utils.translation import gettext as _
from django.utils.translation import ngettext, pgettext

from pyracast.incidents.models import OutageEffect
from pyracast.local_time import local_day_bounds
from pyracast.method_forecasts.other_figure import Assumption, OpenOutageItem
from pyracast.notifications.formats import day_text, utc_offset
from pyracast.notifications.presentation import Figure, figure, interval_value, listed_intervals
from pyracast.notifications.report_notes import (
    NBSP,
    assumed_state_line,
    back_in_service_notes,
    figure_columns,
    grid_text,
    panels_text,
    stale_notice,
    trading_lines,
    unchecked_outages_line,
    update_status_line,
)
from pyracast.plants.display_units import DisplayUnits
from pyracast.plants.intervals import require_forecast_interval
from pyracast.plants.plan_source import MARKET_ZONE
from pyracast.plants.report_identity import workbook_heading
from pyracast.xlsx import (
    CellValue,
    ChoiceControl,
    DocumentBlock,
    DocumentColumn,
    DocumentControls,
    DocumentSection,
    DocumentSheet,
    LookupCell,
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
    notes: list[str] = []
    if report.details_to_check:
        notes.append(str(report.details_to_check.text))
    if (record_days := report.provisional_record_days) is not None:
        notes.append(
            ngettext(
                "Calculated with %(days)s day of the plant's production.",
                "Calculated with %(days)s days of the plant's production.",
                record_days,
            )
            % {"days": record_days}
        )
    included = [shown for shown in figures if shown.outage == "included"]
    named = [shown for shown in included if not shown.price_stop]
    if any(not shown.outage_planned for shown in named):
        notes.append(_("The Forecast column includes the recorded full outage."))
    if any(shown.outage_planned for shown in named):
        notes.append(_("The Forecast column includes the planned full outage."))
    if len(named) < len(included):
        notes.append(
            _(
                "The Forecast column is zero in the low-price hours, "
                "in which the plant is expected to stand."
            )
        )
    notes.extend(
        dict.fromkeys(
            line.replace(NBSP, " ")
            for item in days
            for line in trading_lines(item, report.display_units)
        )
    )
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
        elif shown.outage == "excluded":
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
    names = figure_columns(report.display_units, other)
    return tuple(
        DocumentColumn(name, span=span - len(names) + 1 if index == 0 else 1)
        for index, name in enumerate(names)
    )


@dataclass(frozen=True, slots=True)
class _InteractiveDay:
    day: date
    controls: DocumentControls
    total_value: float
    hourly_indices: dict[datetime, int]
    quarter_indices: dict[datetime, int]


def _station_numbers(numbers: Sequence[int]) -> str:
    runs: list[list[int]] = []
    for num in sorted(set(numbers)):
        if runs and num == runs[-1][-1] + 1:
            runs[-1].append(num)
        else:
            runs.append([num])
    return ", ".join(
        f"{run[0]}–{run[-1]}" if len(run) > 2 else ", ".join(map(str, run))  # noqa: RUF001 -- range
        for run in runs
    )


def _outage_label(outage: OpenOutageItem, units: DisplayUnits) -> str:
    if outage.effect == OutageEffect.PLANT_STOPPED.value:
        return _("Full outage")
    if outage.stations_out:
        return ngettext(
            "Inverter station %(numbers)s",
            "Inverter stations %(numbers)s",
            len(outage.stations_out),
        ) % {"numbers": _station_numbers(outage.stations_out)}
    if outage.grid_limit_mw is not None:
        return grid_text(outage.grid_limit_mw, units).replace(NBSP, " ")
    if outage.available_dc_mw is not None:
        return _("In service: %(state)s") % {
            "state": panels_text(outage.available_dc_mw, units).replace(NBSP, " ")
        }
    return _("Partial outage")


def distinct_outage_labels(
    outages: Sequence[OpenOutageItem], units: DisplayUnits
) -> tuple[str, ...]:
    raw = [_outage_label(outage, units) for outage in outages]
    totals: dict[str, int] = {}
    for label in raw:
        totals[label] = totals.get(label, 0) + 1
    seen: dict[str, int] = {}
    labels: list[str] = []
    for label in raw:
        if totals[label] == 1:
            labels.append(label)
        else:
            seen[label] = seen.get(label, 0) + 1
            labels.append(f"{label} ({seen[label]})")
    return tuple(labels)


def return_hour_choices(
    hours: Sequence[datetime], zone: ZoneInfo
) -> list[tuple[str, int, float | None]]:
    local_starts = [moment.astimezone(zone) for moment in hours]
    plain_labels = [f"{moment:%H:%M}" for moment in local_starts]
    show_offset = len(set(plain_labels)) != len(plain_labels)
    choices: list[tuple[str, int, float | None]] = [(_("Start of day"), 0, None)]
    for idx, (moment, plain) in enumerate(zip(local_starts, plain_labels, strict=True)):
        label = f"{plain} ({utc_offset(moment)})" if show_offset else plain
        minutes = moment.hour * 60 + moment.minute
        serial = None if show_offset or minutes == 0 else minutes / 1440.0
        choices.append((label, idx, serial))
    return choices


def _build_interactive(
    report: ForecastReport, item: ReportDay, shown: Figure
) -> _InteractiveDay | None:
    states = item.return_hours
    if (
        states is None
        or item.other is None
        or item.other.assumption != Assumption.OUTAGE_OVER
        or shown.gap != ""
        or not item.intervals
        or not 1 <= len(states.outages) <= 3
        or len(states.hourly_states) != (1 << len(states.outages))
    ):
        return None
    units = report.display_units
    scale = float(units.scale)
    zone = ZoneInfo(report.timezone)
    if states.hours:
        by_start = {slot.start.astimezone(UTC).isoformat(): slot for slot in item.intervals}
        if any(hour not in by_start for hour in states.hours):
            return None
        all_hours = tuple(by_start[hour] for hour in states.hours)
    else:
        all_hours = item.intervals
    hourly_indices: dict[datetime, int] = {}
    hourly_rows: list[tuple[float, ...]] = []
    mask0_mwh: list[float] = []
    for idx, slot in enumerate(all_hours):
        start_utc = slot.start.astimezone(UTC)
        key = start_utc.isoformat()
        if any(key not in state for state in states.hourly_states):
            return None
        hourly_indices[start_utc] = idx
        hourly_rows.append(tuple(state[key] * scale for state in states.hourly_states))
        mask0_mwh.append(states.hourly_states[0][key])

    choices = return_hour_choices([slot.start for slot in all_hours], zone)

    quarter_indices: dict[datetime, int] = {}
    quarter_rows: list[tuple[int, tuple[float, ...]]] = []
    if item.quarter_intervals and states.quarter_states:
        if len(states.quarter_states) != (1 << len(states.outages)):
            return None
        listed_q = listed_intervals(item.listed_quarters, units, item.other)
        for q_idx, q_slot in enumerate(listed_q):
            q_start = q_slot.start.astimezone(UTC)
            q_key = q_start.isoformat()
            if any(q_key not in state for state in states.quarter_states):
                return None
            parent_idx = next(
                (
                    idx
                    for idx, hour_slot in enumerate(all_hours)
                    if hour_slot.start.astimezone(UTC) <= q_start < hour_slot.end.astimezone(UTC)
                ),
                None,
            )
            if parent_idx is None:
                return None
            quarter_indices[q_start] = q_idx
            quarter_rows.append(
                (parent_idx, tuple(state[q_key] * scale for state in states.quarter_states))
            )

    total_rounded = cast(float, units.round_summary(fsum(mask0_mwh)))
    labels = distinct_outage_labels(states.outages, units)
    controls = DocumentControls(
        label_heading=f"{day_text(item.day)} · {_('Outage')}",
        choice_heading=_("End time"),
        notice=_(
            "Open the file in Excel to change the time. Your choice applies only in this file."
        ),
        error_title=_("Choose from the list"),
        error_message=_("Choose one of the hours in the list."),
        table_sheet_name=pgettext("workbook sheet", "Table"),
        controls=tuple(ChoiceControl(label=label, default=choices[0][0]) for label in labels),
        choices=tuple(choices),
        hourly_states=tuple(hourly_rows),
        quarter_states=tuple(quarter_rows),
    )
    return _InteractiveDay(
        day=item.day,
        controls=controls,
        total_value=total_rounded,
        hourly_indices=hourly_indices,
        quarter_indices=quarter_indices,
    )


def _daily_block(
    report: ForecastReport,
    days: Sequence[tuple[ReportDay, Figure]],
    *,
    span: int,
    interactive: _InteractiveDay | None = None,
) -> DocumentBlock:
    units = report.display_units

    def total(value: float | None) -> CellValue:
        return number(units.round_summary(value), decimals=units.summary_decimals)

    other = next((item.other for item, _shown in days if item.other), None)
    rows: list[tuple[CellValue, ...]] = []
    for item, shown in days:
        cells: list[CellValue] = [day(item.day), total(shown.value)]
        if other:
            if interactive is not None and item.day == interactive.day:
                cells.append(
                    LookupCell("total", 0, interactive.total_value, decimals=units.summary_decimals)
                )
            else:
                cells.append(total(item.other.day.total if item.other else None))
        rows.append(tuple(cells))
    columns = (DocumentColumn(_("Date"), span=2), *_value_columns(report, other, span=span))
    return DocumentBlock(columns=columns, rows=tuple(rows))


def _daily_section(
    report: ForecastReport,
    days: Sequence[ReportDay],
    figures: Sequence[Figure],
    *,
    span: int,
    interactive: _InteractiveDay | None = None,
) -> DocumentSection:
    shown = tuple(zip(days, figures, strict=True))
    # One table, unless the two days ask different things of their outage.
    names = {item.other.assumption for item in days if item.other}
    tables = [shown] if len(names) < 2 else [(entry,) for entry in shown]
    return DocumentSection(
        heading=_("Daily totals"),
        blocks=tuple(
            _daily_block(report, table, span=span, interactive=interactive) for table in tables
        ),
        leading_note=" ".join(stale_notice(report)).strip(),
        notes=_notes(report, days, figures),
    )


def _interval_section(
    report: ForecastReport,
    entries: Sequence[tuple[ReportDay, Figure, tuple[ReportInterval, ...]]],
    *,
    heading: str,
    span: int,
    interactive: _InteractiveDay | None = None,
    quarter: bool = False,
) -> DocumentSection:
    units = report.display_units
    zone = ZoneInfo(report.timezone)
    blocks: list[DocumentBlock] = []
    for item, shown, intervals in entries:
        start, end = local_day_bounds(item.day, report.timezone)
        offset = end - start != timedelta(days=1)
        use_lookup = interactive is not None and item.day == interactive.day
        indices = (
            (interactive.quarter_indices if quarter else interactive.hourly_indices)
            if interactive is not None
            else {}
        )
        offer = None if quarter else item.offer
        rows: list[tuple[CellValue, ...]] = []
        for slot in listed_intervals(intervals, units, item.other):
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
                slot_key = slot.start.astimezone(UTC)
                if use_lookup and energy is not None and slot_key in indices:
                    cells.append(
                        LookupCell(
                            "quarter" if quarter else "hourly",
                            indices[slot_key],
                            energy,
                            decimals=units.hourly_decimals,
                        )
                    )
                else:
                    cells.append(number(energy, decimals=units.hourly_decimals))
            if offer:
                cells.append(
                    number(offer["lots"][slot.start.astimezone(zone).hour][-1], decimals=0)
                )
            rows.append(tuple(cells))
        columns = (
            DocumentColumn(_("From")),
            DocumentColumn(_("To")),
            *_value_columns(report, item.other, span=span - int(offer is not None)),
            *((DocumentColumn(_("Offer (lots)")),) if offer else ()),
        )
        blocks.append(DocumentBlock(banner=day(item.day), columns=columns, rows=tuple(rows)))
    return DocumentSection(heading=heading, blocks=tuple(blocks))


def build_workbook(report: ForecastReport) -> bytes:
    require_forecast_interval(report.resolution_minutes)
    ordered_days = tuple(reversed(report.mailed_days))
    figures = [figure(item) for item in ordered_days]
    span = max(
        (1 + int(bool(item.other)) + int(bool(item.offer)) for item in ordered_days), default=1
    )
    interactive = _build_interactive(report, ordered_days[0], figures[0]) if ordered_days else None
    hourly_entries = [
        (item, shown, item.intervals) for item, shown in zip(ordered_days, figures, strict=True)
    ]
    sections = [
        _daily_section(report, ordered_days, figures, span=span, interactive=interactive),
        _interval_section(
            report,
            hourly_entries,
            heading=_("Hourly values"),
            span=span,
            interactive=interactive,
        ),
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
                interactive=interactive,
                quarter=True,
            )
        )
    sheet = DocumentSheet(
        name=pgettext("workbook sheet", "Forecast"),
        title=workbook_heading(report),
        subtitles=(_("Generation forecast"), _zone_text(report)),
        sections=tuple(sections),
        controls=interactive.controls if interactive is not None else None,
    )
    return render(
        Workbook(
            sheets=(sheet,),
            title=workbook_heading(report, " " + day_text(report.days[-1].day)),
            constant_memory=False,
            created=report.prepared_at,
        )
    )
