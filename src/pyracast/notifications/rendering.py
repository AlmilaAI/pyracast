from base64 import b64encode
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from typing import cast
from zoneinfo import ZoneInfo

from django.template.loader import render_to_string
from django.utils.translation import gettext as _
from django.utils.translation import ngettext, pgettext

from pyracast.incidents.models import OutageEffect
from pyracast.incidents.open_losses import OpenLossPrompt, OpenLossQuestionKind, StopQuestionKind
from pyracast.method_forecasts.assumed_state import AssumedState
from pyracast.method_forecasts.issue_basis import latest_usable_production_is_behind
from pyracast.notifications.event_messages import Step
from pyracast.notifications.formats import (
    assumed_day,
    day_text,
    energy_number,
    file_name,
    long_day,
    recorded_day,
    subject_day,
    utc_offset,
)
from pyracast.notifications.links import forecast_day_url
from pyracast.notifications.models import PreparedMessageFormat
from pyracast.notifications.presentation import (
    Figure,
    ForecastReport,
    LastMailNote,
    ReportDay,
    figure,
    interval_value,
    listed_intervals,
    present_report,
)
from pyracast.notifications.report_notes import (
    NBSP,
    assumed_state_line,
    back_in_service_lines,
    figure_columns,
    grid_text,
    other_figure_name,
    panels_text,
    since_day_text,
    stale_notice,
    trading_lines,
    unchecked_outages_line,
    update_status_line,
)
from pyracast.notifications.workbook import build_workbook
from pyracast.plants.display_units import DisplayUnits, round_energy_decimal
from pyracast.plants.report_identity import MailIdentity


@dataclass(frozen=True)
class ForecastMail:
    footer: str
    plant_url: str
    edition: str | None = None
    outages_url: str = ""
    production_upload_url: str = ""
    settings_url: str = ""
    privacy_url: str = ""
    stop_url: str = ""


def text_heading(plant: str) -> str:
    return _("%(plant)s: generation forecast") % {"plant": plant}


def _subject_values(identity: MailIdentity, day: date) -> dict[str, str]:
    return {
        "plant": identity.mail_plant(short=True),
        "workspace": identity.mail_workspace(short=True),
        "date": subject_day(day),
    }


def workspace_line(identity: MailIdentity) -> str:
    return _("Workspace: %(workspace)s") % {"workspace": identity.mail_workspace()}


def recipient_notice(identity: MailIdentity) -> str:
    return _("You receive this email because %(company)s added your address.") % {
        "company": identity.mail_workspace()
    }


def no_forecast_subject(plant: MailIdentity, day: date, *, still_coming: bool) -> str:
    subject = (
        _("%(plant)s: forecast for %(date)s in preparation · %(workspace)s")
        if still_coming
        else _("%(plant)s: no forecast for %(date)s · %(workspace)s")
    )
    return subject % _subject_values(plant, day)


def _no_forecast_headline(*, still_coming: bool) -> str:
    return (
        _("Tomorrow's forecast is being prepared.")
        if still_coming
        else _("There is no forecast for tomorrow.")
    )


def _forecast_still_coming(report: ForecastReport) -> bool:
    return report.missing_forecast is None and report.later_mail_by is not None


def _gap_text(gap: str, promise: str, later_mail_by: datetime | None, timezone: str) -> str:
    if later_mail_by is None:
        return gap
    clock = later_mail_by.astimezone(ZoneInfo(timezone)).strftime("%H:%M")
    return f"{gap} {promise % {'time': clock}}"


def not_ready_text(later_mail_by: datetime | None, timezone: str) -> str:
    return _gap_text(
        _no_forecast_headline(still_coming=later_mail_by is not None),
        _("If it is ready by %(time)s, we will email you again."),
        later_mail_by,
        timezone,
    )


def _missing_text(report: ForecastReport) -> str:
    if (step := report.missing_forecast) is None:
        return not_ready_text(report.later_mail_by, report.timezone)
    return f"{_no_forecast_headline(still_coming=False)} {step.text}"


def _incomplete_text(later_mail_by: datetime | None, timezone: str) -> str:
    return _gap_text(
        _("Data is missing for part of the day, so no daily total is given."),
        _("If it is completed, a new email follows by %(time)s."),
        later_mail_by,
        timezone,
    )


def _subject(report: ForecastReport, shown: Figure) -> str:
    tomorrow = report.days[-1]
    if shown.gap == "missing":
        return no_forecast_subject(
            report, tomorrow.day, still_coming=_forecast_still_coming(report)
        )
    values = _subject_values(report, tomorrow.day)
    if report.only_today_changed:
        return (
            pgettext(
                "forecast mail update subject",
                "%(plant)s: today's forecast updated, tomorrow unchanged · %(workspace)s",
            )
            % values
        )
    if report.update_lead:
        return (
            pgettext(
                "forecast mail update subject",
                "%(plant)s: updated forecast for %(date)s · %(workspace)s",
            )
            % values
        )
    if shown.gap == "incomplete":
        subject = _("%(plant)s: forecast for %(date)s is incomplete · %(workspace)s")
    else:
        subject = _("%(plant)s: forecast for %(date)s · %(workspace)s")
    return subject % values


def _amount(value: float, units: DisplayUnits, space: str) -> str:
    formatted = energy_number(value, scale=units.scale, decimals=units.summary_decimals)
    return f"{formatted}{space}{units.energy}"


def _previous_total(
    previous: float | None, shown: Figure, units: DisplayUnits, space: str
) -> list[str]:
    if previous is None or shown.value is None:
        return []
    scale, decimals = units.scale, units.summary_decimals
    if round_energy_decimal(previous, scale=scale, decimals=decimals) == round_energy_decimal(
        shown.value, scale=scale, decimals=decimals
    ):
        return []
    return [_("In the previous email: %(energy)s") % {"energy": _amount(previous, units, space)}]


def _notes(day: ReportDay, shown: Figure, units: DisplayUnits, space: str) -> list[str]:
    notes = [line.replace(NBSP, space) for line in trading_lines(day, units)]
    if shown.outage == "included":
        if shown.price_stop:
            notes.append(
                _(
                    "The plant is expected to stand in the low-price hours; "
                    "the forecast is zero then."
                )
            )
        elif shown.outage_planned:
            notes.append(_("Includes the planned full outage."))
        else:
            notes.append(_("Includes the recorded full outage."))
    if day.other and day.other.day.total is not None:
        energy = _amount(day.other.day.total, units, space)
        notes.append(f"{other_figure_name(day.other.assumption)}: {energy}")
    if shown.outage_unknown:
        notes.append(_("An outage of unknown effect is not included."))
    if shown.outage == "excluded":
        notes.append(_("The recorded outage is not included in this figure."))
    return notes


def _station_numbers(stations: tuple[int, ...]) -> str:
    runs: list[list[int]] = []
    for number in stations:
        if runs and number == runs[-1][-1] + 1:
            runs[-1].append(number)
        else:
            runs.append([number])
    return ", ".join(
        f"{run[0]}–{run[-1]}" if len(run) > 2 else ", ".join(map(str, run))  # noqa: RUF001 -- a range.
        for run in runs
    )


def _station_subject(prompt: OpenLossPrompt) -> str:
    if prompt.stations_out:
        return ngettext(
            "Inverter station %(numbers)s",
            "Inverter stations %(numbers)s",
            len(prompt.stations_out),
        ) % {"numbers": _station_numbers(prompt.stations_out)}
    if prompt.stations_out_count is not None:
        return ngettext(
            "%(count)d inverter station",
            "%(count)d inverter stations",
            prompt.stations_out_count,
        ) % {"count": prompt.stations_out_count}
    raise ValueError("Invalid open-loss prompt.")


def _loss_state(prompt: OpenLossPrompt, units: DisplayUnits) -> str:
    if prompt.grid_limit_mw is not None:
        return grid_text(prompt.grid_limit_mw, units)
    if prompt.effect == OutageEffect.STATIONS_OUT:
        return _("%(stations)s out") % {"stations": _station_subject(prompt)}
    if prompt.effect == OutageEffect.REDUCED_CAPACITY and prompt.panels_mwp is not None:
        return _("Only %(panels)s of panel capacity in service") % {
            "panels": panels_text(prompt.panels_mwp, units)
        }
    raise ValueError("Invalid open-loss prompt.")


def _power_text(power_mw: float, units: DisplayUnits) -> str:
    decimals = 0 if units.scale == 1000 else 1
    return f"{energy_number(power_mw, scale=units.scale, decimals=decimals)}{NBSP}{units.power}"


def _which_are_back(stations: tuple[int, ...], recorded_out: int) -> str:
    """Names the stations of this record where others are out too, so each question is its own."""
    if stations and len(stations) < recorded_out:
        return ngettext(
            "Is station %(numbers)s back in service?",
            "Which of stations %(numbers)s are back?",
            len(stations),
        ) % {"numbers": _station_numbers(stations)}
    return _("Which ones are back?") if recorded_out > 1 else _("Is it back in service?")


def _contradiction_line(
    prompt: OpenLossPrompt,
    units: DisplayUnits,
    *,
    timezone: str | None,
    today: date | None,
) -> str:
    evidence = prompt.contradiction
    if evidence is None:
        raise ValueError("Invalid contradiction open-loss prompt.")
    zone = ZoneInfo(timezone) if timezone else evidence.starts_at.tzinfo
    start_local = evidence.starts_at.astimezone(zone) if zone else evidence.starts_at
    end_local = evidence.ends_at.astimezone(zone) if zone else evidence.ends_at
    start_clock = start_local.strftime("%H:%M")
    end_clock = end_local.strftime("%H:%M")
    power = _power_text(evidence.peak_mw, units)
    is_yesterday = today is not None and start_local.date() == today - timedelta(days=1)
    if is_yesterday:
        produced = _(
            "Yesterday between %(start)s–%(end)s, output reached %(power)s."  # noqa: RUF001 -- range
        ) % {
            "start": start_clock,
            "end": end_clock,
            "power": power,
        }
    else:
        produced = _(
            "On %(day)s between %(start)s–%(end)s, output reached %(power)s."  # noqa: RUF001 -- range
        ) % {
            "day": since_day_text(start_local.date()),
            "start": start_clock,
            "end": end_clock,
            "power": power,
        }
    if prompt.effect == OutageEffect.STATIONS_OUT:
        count = (
            evidence.recorded_stations_out_count
            or len(prompt.stations_out)
            or prompt.stations_out_count
        )
        if not count:
            raise ValueError("Invalid station contradiction open-loss prompt.")
        impossible = ngettext(
            "This is not possible with %(count)d station out.",
            "This is not possible with %(count)d stations out.",
            count,
        ) % {"count": count}
        ask = _which_are_back(prompt.stations_out, count)
        return f"{produced} {impossible} {ask}"
    if prompt.effect == OutageEffect.REDUCED_CAPACITY and prompt.panels_mwp is not None:
        impossible = _("This is not possible with %(panels)s of panels in service.") % {
            "panels": panels_text(prompt.panels_mwp, units)
        }
        return f"{produced} {impossible} {_('Is it back in service?')}"
    raise ValueError("Invalid contradiction open-loss prompt.")


def _stated_end(prompt: OpenLossPrompt, timezone: str | None) -> datetime:
    if prompt.stated_end is None or timezone is None:
        raise ValueError("An open-loss prompt lacks the stated end.")
    return prompt.stated_end.astimezone(ZoneInfo(timezone))


def _ended_at_midnight(prompt: OpenLossPrompt, timezone: str | None) -> bool:
    return _stated_end(prompt, timezone).time() == time.min


def _stated_end_text(prompt: OpenLossPrompt, timezone: str | None) -> str:
    end = _stated_end(prompt, timezone)
    return f"{since_day_text(end.date())} {end:%H:%M}"


def _back_since(prompt: OpenLossPrompt, timezone: str | None, today: date | None) -> str | None:
    """None for what is back since midnight, which the email calls "from today"."""
    if prompt.stated_end is None:
        return None
    if not _ended_at_midnight(prompt, timezone):
        return _stated_end_text(prompt, timezone)
    ended_on = _stated_end(prompt, timezone).date()
    return None if today in (None, ended_on) else since_day_text(ended_on)


def _ran_over_partial_line(prompt: OpenLossPrompt, timezone: str | None, today: date | None) -> str:
    if prompt.effect == OutageEffect.GRID_LIMIT:
        return _("Has the grid limit been lifted?")
    moment = _back_since(prompt, timezone, today)
    if prompt.effect == OutageEffect.REDUCED_CAPACITY:
        if moment is None:
            return _("All panels count as in service again from today. Still out?")
        return _("All panels count as in service again since %(moment)s. Still out?") % {
            "moment": moment
        }
    if prompt.stations_out:
        if moment is None:
            return ngettext(
                "Inverter station %(numbers)s counts as in service again from today. Still out?",
                "Inverter stations %(numbers)s count as in service again from today. Still out?",
                len(prompt.stations_out),
            ) % {"numbers": _station_numbers(prompt.stations_out)}
        return ngettext(
            "Inverter station %(numbers)s counts as in service again since %(moment)s. Still out?",
            "Inverter stations %(numbers)s count as in service again since %(moment)s. Still out?",
            len(prompt.stations_out),
        ) % {"numbers": _station_numbers(prompt.stations_out), "moment": moment}
    if prompt.stations_out_count is None:
        raise ValueError("Invalid ran-over open-loss prompt.")
    if moment is None:
        return ngettext(
            "%(count)d inverter station counts as in service again from today. Still out?",
            "%(count)d inverter stations count as in service again from today. Still out?",
            prompt.stations_out_count,
        ) % {"count": prompt.stations_out_count}
    return ngettext(
        "%(count)d inverter station counts as in service again since %(moment)s. Still out?",
        "%(count)d inverter stations count as in service again since %(moment)s. Still out?",
        prompt.stations_out_count,
    ) % {"count": prompt.stations_out_count, "moment": moment}


def _loss_line(
    prompt: OpenLossPrompt,
    units: DisplayUnits,
    *,
    tomorrow_state: AssumedState | None = None,
    timezone: str | None = None,
    today: date | None = None,
) -> str:
    day = since_day_text(prompt.since)
    if prompt.question == OpenLossQuestionKind.METER_CONTRADICTION:
        return _contradiction_line(prompt, units, timezone=timezone, today=today)
    if prompt.question == StopQuestionKind.STOPPED_YESTERDAY:
        return _(
            "The plant produced nothing yesterday from %(time)s until the evening. "
            "Is it producing again?"
        ) % {"time": prompt.since_clock}
    if prompt.question == StopQuestionKind.STOPPED_EARLIER:
        return _(
            "The plant has produced nothing since %(day)s %(time)s. Is it producing again?"
        ) % {"day": day, "time": prompt.since_clock}
    if prompt.effect == OutageEffect.PLANT_STOPPED:
        if prompt.question == OpenLossQuestionKind.REOPENED:
            return _(
                "The plant did not produce after its stated end, %(moment)s. The outage counts as "
                "going on. When will it end?"
            ) % {"moment": _stated_end_text(prompt, timezone)}
        if prompt.question == OpenLossQuestionKind.RAN_OVER:
            if _ended_at_midnight(prompt, timezone):
                return _("The plant counts as running again from today. Still stopped?")
            return _("The plant counts as running again since %(moment)s. Still stopped?") % {
                "moment": _stated_end_text(prompt, timezone)
            }
        return _(
            "The plant is recorded as stopped since %(day)s %(time)s. Has production resumed?"
        ) % {"day": day, "time": prompt.since_clock}
    if prompt.question == OpenLossQuestionKind.RAN_OVER:
        return _ran_over_partial_line(prompt, timezone, today)
    since = f"{day}{NBSP}{prompt.since_clock}" if prompt.since_clock else day
    counted = None if tomorrow_state is None else tomorrow_state.counts_loss(prompt)
    if prompt.effect == OutageEffect.STATIONS_OUT and counted is not None:
        template = (
            _("%(stations)s out since %(day)s, counted as out for tomorrow. Still out?")
            if counted
            else _("%(stations)s out since %(day)s, not counted as out for tomorrow. Still out?")
        )
        return template % {"day": since, "stations": _station_subject(prompt)}
    state = _loss_state(prompt, units)
    question = (
        _("%(state)s since %(day)s. Still out?")
        if prompt.effect == OutageEffect.STATIONS_OUT
        else _("%(state)s since %(day)s. Still so?")
    )
    return question % {"day": since, "state": state}


def _loss_prompt(
    prompts: tuple[OpenLossPrompt, ...],
    units: DisplayUnits,
    mail: ForecastMail,
    *,
    tomorrow_state: AssumedState | None = None,
    timezone: str | None = None,
    today: date | None = None,
) -> dict[str, object]:
    return _outage_lines(
        [
            _loss_line(
                prompt,
                units,
                tomorrow_state=tomorrow_state,
                timezone=timezone,
                today=today,
            )
            for prompt in prompts
        ],
        mail,
    )


def _outage_lines(lines: list[str], mail: ForecastMail) -> dict[str, object]:
    return {
        "loss_lines": lines,
        "text_loss_lines": [line.replace(NBSP, " ") for line in lines],
        "outages_label": _("Update outages"),
        "outages_url": mail.outages_url,
    }


EMPTY_LOSS_PROMPT: Mapping[str, object] = {
    "loss_lines": [],
    "text_loss_lines": [],
    "outages_label": "",
    "outages_url": "",
}


def format_open_loss_prompt(
    prompts: tuple[OpenLossPrompt, ...],
    units: DisplayUnits,
    mail: ForecastMail,
    *,
    tomorrow_state: AssumedState | None = None,
    timezone: str | None = None,
    today: date | None = None,
) -> dict[str, object]:
    return _loss_prompt(
        prompts,
        units,
        mail,
        tomorrow_state=tomorrow_state,
        timezone=timezone,
        today=today,
    )


def _hourly_rows(
    day: ReportDay, shown: Figure, units: DisplayUnits, timezone: str
) -> list[tuple[str, list[str]]]:
    zone = ZoneInfo(timezone)

    def amount(value: float | None) -> str:
        if value is None:
            return "—"
        return energy_number(value, scale=units.scale, decimals=units.hourly_decimals)

    entries: list[tuple[datetime, list[str]]] = []
    for item in listed_intervals(day.intervals, units, day.other):
        amounts = [amount(interval_value(item, shown))]
        if day.other:
            amounts.append(amount(day.other.energy(item)))
        local = item.start.astimezone(zone)
        if day.offer:
            amounts.append(str(day.offer["lots"][local.hour][-1]))
        entries.append((local, amounts))
    clocks = [local.strftime("%H:%M") for local, _ in entries]
    duplicate_clocks = len(set(clocks)) != len(clocks)
    return [
        (
            f"{local.strftime('%H:%M')} ({utc_offset(local)})"
            if duplicate_clocks
            else local.strftime("%H:%M"),
            amounts,
        )
        for local, amounts in entries
    ]


def _day(
    day: ReportDay,
    heading: str,
    units: DisplayUnits,
    *,
    timezone: str,
    today: date,
    missing: str,
    later_mail_by: datetime | None = None,
    previous_total: float | None = None,
    include_hours: bool = False,
    assumed_state: str = "",
    unchecked_outages: str = "",
) -> dict[str, object]:
    shown = figure(day)
    gap = {
        "": "",
        "incomplete": _incomplete_text(later_mail_by, timezone),
        "missing": missing,
    }[shown.gap]
    notes, text_notes = (
        _previous_total(previous_total, shown, units, space) + _notes(day, shown, units, space)
        for space in (NBSP, " ")
    )
    for line in (
        unchecked_outages,
        assumed_state,
        update_status_line(day, timezone=timezone, today=today),
    ):
        if line:
            notes.append(line)
            text_notes.append(line.replace(NBSP, " "))
    columns = figure_columns(units, day.other) if day.other else (units.energy,)
    if day.offer:
        columns = (*columns, _("Offer (lots)"))
    return {
        "heading": heading,
        "value": ""
        if shown.value is None
        else energy_number(shown.value, scale=units.scale, decimals=units.summary_decimals),
        "gap": gap,
        "notes": notes,
        "text_notes": text_notes,
        "hours": _hourly_rows(day, shown, units, timezone) if include_hours else [],
        "columns": columns,
    }


def _preheader(shown: Figure, value: str, unit: str, *, still_coming: bool) -> str:
    if value:
        return _("Tomorrow: %(value)s %(unit)s") % {"value": value, "unit": unit}
    if shown.gap == "incomplete":
        return _("Tomorrow's forecast is incomplete")
    return _no_forecast_headline(still_coming=still_coming)


def render_no_forecast(
    plant: MailIdentity,
    tomorrow: date,
    mail: ForecastMail,
    open_losses: tuple[OpenLossPrompt, ...] = (),
    *,
    not_ready: str,
    still_coming: bool = False,
    step: Step | None = None,
    units: DisplayUnits,
    subject: str | None = None,
    loss_prompt: Mapping[str, object] | None = None,
    last_mail: LastMailNote | None = None,
    timezone: str | None = None,
    today: date | None = None,
) -> dict[str, str]:
    label = plant.mail_plant()
    resolved_subject = (
        no_forecast_subject(plant, tomorrow, still_coming=still_coming)
        if subject is None
        else subject
    )
    resolved_loss_prompt = (
        _loss_prompt(open_losses, units, mail, timezone=timezone, today=today)
        if loss_prompt is None
        else loss_prompt
    )
    context = {
        **resolved_loss_prompt,
        "subject": resolved_subject,
        "preheader": _no_forecast_headline(still_coming=still_coming),
        "heading": text_heading(label),
        "workspace": workspace_line(plant),
        "kind": _("Generation forecast"),
        "plant": label,
        "last_mail": last_mail,
        "no_data": not_ready,
        "step": step,
        "action_label": _("Open plant in Pyracast"),
        "url": mail.plant_url,
        "footer": mail.footer,
        "settings_url": mail.settings_url,
        "recipient_notice": recipient_notice(plant) if mail.stop_url else "",
        "privacy_url": mail.privacy_url,
        "stop_url": mail.stop_url,
    }
    return {
        "subject": resolved_subject,
        "body": render_to_string("notifications/forecast.txt", context).strip(),
        "html": render_to_string("notifications/forecast.html", context),
    }


def _production_warning(report: ForecastReport, mail: ForecastMail) -> Step | None:
    today, tomorrow = (day.day for day in report.days)
    if old := report.old_production_day:
        return Step(
            _(
                "The last production record is from %(day)s. Upload the current production file; "
                "the forecast adjusts to the new production."
            )
            % {"day": recorded_day(old, today)},
            _("Upload production file"),
            mail.production_upload_url,
        )
    latest = report.latest_usable_production_day
    if latest is None or not latest_usable_production_is_behind(tomorrow, latest):
        return None
    line = pgettext("forecast mail latest production", "Latest usable production: %(day)s") % {
        "day": assumed_day(latest)
    }
    explanation = _("The forecast updates automatically as new production data arrives.")
    return Step(f"{line}. {explanation}", "", "")


def _unasked_state_line(report: ForecastReport) -> str:
    state = report.state_in_service
    if state is None or state.asked_about_in_full(report.open_losses):
        return ""
    return assumed_state_line(state, report)


def _unchecked_outages_note(report: ForecastReport) -> str:
    line = unchecked_outages_line(report)
    if not line or report.later_mail_by is None or figure(report.days[-1]).gap:
        return line
    return f"{line} {_('If the forecast changes, a new email follows.')}"


def _render_report_bodies(
    report: ForecastReport,
    *,
    mail: ForecastMail,
    subject: str | None = None,
    loss_prompt: Mapping[str, object] | None = None,
) -> dict[str, str]:
    today, tomorrow = report.days
    not_ready = _missing_text(report)
    if all(figure(day).gap == "missing" for day in report.days):
        return render_no_forecast(
            report,
            tomorrow.day,
            mail,
            report.open_losses,
            not_ready=not_ready,
            still_coming=_forecast_still_coming(report),
            step=report.missing_forecast,
            units=report.display_units,
            subject=subject,
            loss_prompt=loss_prompt,
            last_mail=report.last_mail,
            timezone=report.timezone,
            today=today.day,
        )
    tomorrow_shown = figure(tomorrow)
    resolved_subject = _subject(report, tomorrow_shown) if subject is None else subject
    days = [
        _day(
            tomorrow,
            f"{_('Tomorrow')} · {day_text(tomorrow.day)}",
            report.display_units,
            timezone=report.timezone,
            today=today.day,
            missing=not_ready,
            later_mail_by=report.later_mail_by,
            previous_total=report.previous_total,
            include_hours=True,
            assumed_state=_unasked_state_line(report),
            unchecked_outages=_unchecked_outages_note(report),
        )
    ]
    if today in report.mailed_days:
        days.append(
            _day(
                today,
                f"{_("Today's forecast")} · {long_day(today.day)}",
                report.display_units,
                timezone=report.timezone,
                today=today.day,
                missing=_("No forecast data for this day."),
            )
        )
    stale, stale_time = stale_notice(report)
    preview = _preheader(
        tomorrow_shown,
        str(days[0]["value"]),
        report.unit,
        still_coming=_forecast_still_coming(report),
    )
    label = report.mail_plant()
    resolved_loss_prompt = (
        _loss_prompt(
            report.open_losses,
            report.display_units,
            mail,
            tomorrow_state=report.tomorrow_assumed_state,
            timezone=report.timezone,
            today=today.day,
        )
        if loss_prompt is None
        else loss_prompt
    )
    if back_in_service := back_in_service_lines(report):
        asked = cast(list[str], resolved_loss_prompt["loss_lines"])
        resolved_loss_prompt = _outage_lines([*back_in_service, *asked], mail)
    template_context = {
        **resolved_loss_prompt,
        "update_lead": report.update_lead,
        "update_details": report.update_details,
        "warnings": [
            warning
            for warning in (report.details_to_check, _production_warning(report, mail))
            if warning
        ],
        "subject": resolved_subject,
        "preheader": " ".join(filter(None, (stale, stale_time, preview))),
        "heading": text_heading(label),
        "workspace": workspace_line(report),
        "kind": _("Generation forecast"),
        "plant": label,
        "last_mail": report.last_mail,
        "days": days,
        "step": report.missing_forecast,
        "hour_label": _("Hour"),
        "unit": report.unit,
        "stale": stale,
        "stale_time": stale_time,
        "action_label": _("Open forecast in Pyracast"),
        "url": forecast_day_url(
            mail.plant_url, today.day if report.only_today_changed else tomorrow.day
        ),
        "footer": mail.footer,
        "settings_url": mail.settings_url,
        "recipient_notice": recipient_notice(report) if mail.stop_url else "",
        "privacy_url": mail.privacy_url,
        "stop_url": mail.stop_url,
    }
    return {
        "subject": resolved_subject,
        "body": render_to_string("notifications/forecast.txt", template_context).strip(),
        "html": render_to_string("notifications/forecast.html", template_context),
    }


def render_forecast_bodies(
    *,
    prepared_at: datetime,
    report_context: dict[str, object],
    stale: bool,
    mail: ForecastMail,
    subject: str | None = None,
) -> dict[str, str]:
    report = present_report(report_context, prepared_at=prepared_at, stale=stale)
    return _render_report_bodies(report, mail=mail, subject=subject)


def render_forecast(
    *,
    prepared_at: datetime,
    report_context: dict[str, object],
    stale: bool,
    mail: ForecastMail,
    loss_prompt: Mapping[str, object] | None = None,
) -> dict[str, str]:
    report = present_report(report_context, prepared_at=prepared_at, stale=stale)
    rendered = _render_report_bodies(report, mail=mail, loss_prompt=loss_prompt)
    tomorrow = report.days[-1]
    if figure(tomorrow).gap == "missing":
        return {"format": PreparedMessageFormat.XLSX, **rendered}
    return {
        "format": PreparedMessageFormat.XLSX,
        **rendered,
        "attachment_name": file_name(report, tomorrow.day, mail.edition),
        "attachment_base64": b64encode(build_workbook(report)).decode("ascii"),
    }
