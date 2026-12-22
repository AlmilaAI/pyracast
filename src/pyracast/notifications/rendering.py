from base64 import b64encode
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date, datetime
from zoneinfo import ZoneInfo

from django.template.loader import render_to_string
from django.utils.translation import gettext as _
from django.utils.translation import ngettext, pgettext

from pyracast.incidents.models import OutageEffect
from pyracast.incidents.open_losses import OpenLossPrompt, OpenLossQuestionKind, StopQuestionKind
from pyracast.method_forecasts.issue_basis import latest_usable_production_is_behind
from pyracast.notifications.formats import (
    assumed_day,
    day_text,
    energy_number,
    file_name,
    long_day,
    subject_day,
    utc_offset,
)
from pyracast.notifications.links import forecast_day_url, stop_hours_url
from pyracast.notifications.models import PreparedMessageFormat
from pyracast.notifications.presentation import (
    Figure,
    ForecastReport,
    ReportDay,
    figure,
    interval_value,
    present_report,
)
from pyracast.notifications.report_notes import (
    NBSP,
    panels_text,
    since_day_text,
    stale_notice,
    update_status_line,
)
from pyracast.notifications.workbook import build_workbook
from pyracast.notifications.zero_price_question import (
    question_action,
    question_advice,
    question_details,
    question_headline,
)
from pyracast.plants.display_units import DisplayUnits
from pyracast.plants.report_identity import MailIdentity


@dataclass(frozen=True)
class ForecastMail:
    footer: str
    plant_url: str
    edition: str | None = None
    due_line: str = ""
    outages_url: str = ""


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


def no_forecast_subject(plant: MailIdentity, day: date) -> str:
    return _("%(plant)s: no forecast for %(date)s · %(workspace)s") % _subject_values(plant, day)


def no_forecast_sentence(day: date) -> str:
    return _("The forecast for %(date)s could not be prepared.") % {"date": long_day(day)}


def _subject(report: ForecastReport, shown: Figure) -> str:
    tomorrow = report.days[-1]
    if shown.gap == "missing":
        return no_forecast_subject(report, tomorrow.day)
    values = _subject_values(report, tomorrow.day)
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


def _notes(shown: Figure, units: DisplayUnits, space: str) -> list[str]:
    if shown.outage == "included":
        note = (
            _("Includes the planned full outage. Without it: %(energy)s.")
            if shown.outage_planned
            else _("Includes the recorded full outage. Without it: %(energy)s.")
        )
        return [
            note % {"energy": _amount(shown.without_outage or 0, units, space)},
            *([_("An outage of unknown effect is not included.")] if shown.outage_unknown else []),
        ]
    if shown.outage in ("excluded", "unknown"):
        return [_("The recorded outage is not included in this figure.")]
    return []


def _gap(shown: Figure) -> str:
    if shown.gap == "incomplete":
        return _("Data is missing for part of the day, so no daily total is given.")
    return _("No forecast data for this day.")


def _loss_state(prompt: OpenLossPrompt, units: DisplayUnits) -> str:
    if prompt.effect == OutageEffect.STATIONS_OUT and prompt.stations_out_count is not None:
        return ngettext(
            "%(count)d inverter station out",
            "%(count)d inverter stations out",
            prompt.stations_out_count,
        ) % {"count": prompt.stations_out_count}
    if prompt.effect == OutageEffect.REDUCED_CAPACITY and prompt.panels_mwp is not None:
        return _("%(panels)s of panel capacity in service") % {
            "panels": panels_text(prompt.panels_mwp, units)
        }
    raise ValueError("Invalid open-loss prompt.")


def _loss_line(prompt: OpenLossPrompt, units: DisplayUnits) -> str:
    day = since_day_text(prompt.since)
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
        return _(
            "The plant is recorded as stopped since %(day)s %(time)s. Has production resumed?"
        ) % {"day": day, "time": prompt.since_clock}
    state = _loss_state(prompt, units)
    if prompt.question == OpenLossQuestionKind.EXPECTED_RETURN:
        if prompt.expected_return_on is None:
            raise ValueError("Invalid expected-return open-loss prompt.")
        return _(
            "Since %(day)s, %(state)s counted. %(expected_day)s was given as the expected "
            "return. Is it back in service?"
        ) % {"day": day, "state": state, "expected_day": since_day_text(prompt.expected_return_on)}
    return _("Since %(day)s, %(state)s counted. Still so?") % {"day": day, "state": state}


def _loss_prompt(
    prompts: tuple[OpenLossPrompt, ...], units: DisplayUnits, mail: ForecastMail
) -> dict[str, object]:
    lines = [_loss_line(prompt, units) for prompt in prompts]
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


def _zero_price_question(report: ForecastReport, mail: ForecastMail) -> dict[str, object]:
    question = report.zero_price_hours
    if question is None:
        return {}
    return {
        "zero_price_headline": question_headline(question),
        "zero_price_details": question_details(question, report.display_units, report.timezone),
        "zero_price_advice": question_advice(),
        "zero_price_action": question_action(),
        "zero_price_url": stop_hours_url(mail.outages_url, question.day),
    }


def format_open_loss_prompt(
    prompts: tuple[OpenLossPrompt, ...], units: DisplayUnits, mail: ForecastMail
) -> dict[str, object]:
    return _loss_prompt(prompts, units, mail)


def _hourly_rows(
    day: ReportDay, shown: Figure, units: DisplayUnits, timezone: str
) -> list[tuple[str, str]]:
    zone = ZoneInfo(timezone)
    entries: list[tuple[datetime, str]] = []
    hours = day.intervals
    positive = [i for i, item in enumerate(hours) if item.energy and item.energy > 0]
    if positive:
        hours = hours[positive[0] : positive[-1] + 1]
    for item in hours:
        value = interval_value(item, shown)
        entries.append(
            (
                item.start.astimezone(zone),
                "—"
                if value is None
                else energy_number(value, scale=units.scale, decimals=units.hourly_decimals),
            )
        )
    clocks = [local.strftime("%H:%M") for local, _ in entries]
    duplicate_clocks = len(set(clocks)) != len(clocks)
    return [
        (
            f"{local.strftime('%H:%M')} ({utc_offset(local)})"
            if duplicate_clocks
            else local.strftime("%H:%M"),
            formatted,
        )
        for local, formatted in entries
    ]


def _day(
    day: ReportDay,
    word: str,
    units: DisplayUnits,
    *,
    timezone: str,
    today: date,
    include_hours: bool = False,
) -> dict[str, object]:
    shown = figure(day)
    notes = _notes(shown, units, NBSP)
    text_notes = _notes(shown, units, " ")
    status_line = update_status_line(day, timezone=timezone, today=today)
    if status_line:
        notes.append(status_line)
        text_notes.append(status_line.replace(NBSP, " "))
    return {
        "word": word,
        "date": day_text(day.day),
        "value": ""
        if shown.value is None
        else energy_number(shown.value, scale=units.scale, decimals=units.summary_decimals),
        "gap": "" if shown.value is not None else _gap(shown),
        "notes": notes,
        "text_notes": text_notes,
        "hours": _hourly_rows(day, shown, units, timezone) if include_hours else [],
    }


def _preheader(shown: Figure, value: str, unit: str) -> str:
    if value:
        return _("Tomorrow: %(value)s %(unit)s") % {"value": value, "unit": unit}
    if shown.gap == "incomplete":
        return _("Tomorrow's forecast is incomplete")
    return _("Forecast could not be prepared")


def render_no_forecast(
    plant: MailIdentity,
    tomorrow: date,
    mail: ForecastMail,
    open_losses: tuple[OpenLossPrompt, ...] = (),
    *,
    units: DisplayUnits,
    subject: str | None = None,
    loss_prompt: Mapping[str, object] | None = None,
) -> dict[str, str]:
    label = plant.mail_plant()
    resolved_subject = no_forecast_subject(plant, tomorrow) if subject is None else subject
    resolved_loss_prompt = (
        _loss_prompt(open_losses, units, mail) if loss_prompt is None else loss_prompt
    )
    context = {
        **resolved_loss_prompt,
        "subject": resolved_subject,
        "preheader": _("Forecast could not be prepared"),
        "heading": text_heading(label),
        "workspace": workspace_line(plant),
        "kind": _("Generation forecast"),
        "plant": label,
        "no_data": no_forecast_sentence(tomorrow),
        "due_line": mail.due_line,
        "action_label": _("Open plant in Pyracast"),
        "url": mail.plant_url,
        "footer": mail.footer,
    }
    return {
        "subject": resolved_subject,
        "body": render_to_string("notifications/forecast.txt", context).strip(),
        "html": render_to_string("notifications/forecast.html", context),
    }


def _render_report_bodies(
    report: ForecastReport,
    *,
    mail: ForecastMail,
    subject: str | None = None,
    loss_prompt: Mapping[str, object] | None = None,
) -> tuple[dict[str, str], bool]:
    today, tomorrow = report.days
    if all(figure(day).gap == "missing" for day in report.days):
        return (
            render_no_forecast(
                report,
                tomorrow.day,
                mail,
                report.open_losses,
                units=report.display_units,
                subject=subject,
                loss_prompt=loss_prompt,
            ),
            True,
        )
    tomorrow_shown = figure(tomorrow)
    resolved_subject = _subject(report, tomorrow_shown) if subject is None else subject
    days = [
        _day(
            tomorrow,
            _("Tomorrow"),
            report.display_units,
            timezone=report.timezone,
            today=today.day,
            include_hours=True,
        ),
        _day(
            today,
            _("Today"),
            report.display_units,
            timezone=report.timezone,
            today=today.day,
        ),
    ]
    stale, stale_time = stale_notice(report)
    label = report.mail_plant()
    resolved_loss_prompt = (
        _loss_prompt(report.open_losses, report.display_units, mail)
        if loss_prompt is None
        else loss_prompt
    )
    warning = ""
    latest = report.latest_usable_production_day
    if latest and latest_usable_production_is_behind(tomorrow.day, latest):
        line = pgettext("forecast mail latest production", "Latest usable production: %(day)s") % {
            "day": assumed_day(latest)
        }
        explanation = _(
            "Until new production data arrives, the forecast cannot be corrected "
            "by the plant's own data."
        )
        warning = f"{line}. {explanation}"
    template_context = {
        **resolved_loss_prompt,
        **_zero_price_question(report, mail),
        "update_lead": report.update_lead,
        "production_warning": warning,
        "subject": resolved_subject,
        "preheader": _preheader(tomorrow_shown, str(days[0]["value"]), report.unit),
        "heading": text_heading(label),
        "workspace": workspace_line(report),
        "kind": _("Generation forecast"),
        "plant": label,
        "days": days,
        "hour_label": _("Hour"),
        "unit": report.unit,
        "stale": stale,
        "stale_time": stale_time,
        "due_line": mail.due_line,
        "action_label": _("Open forecast in Pyracast"),
        "url": forecast_day_url(mail.plant_url, tomorrow.day),
        "footer": mail.footer,
    }
    return (
        {
            "subject": resolved_subject,
            "body": render_to_string("notifications/forecast.txt", template_context).strip(),
            "html": render_to_string("notifications/forecast.html", template_context),
        },
        False,
    )


def render_forecast_bodies(
    *,
    prepared_at: datetime,
    report_context: dict[str, object],
    stale: bool,
    mail: ForecastMail,
    subject: str | None = None,
) -> dict[str, str]:
    report = present_report(report_context, prepared_at=prepared_at, stale=stale)
    rendered, _no_forecast = _render_report_bodies(report, mail=mail, subject=subject)
    return rendered


def render_forecast(
    *,
    prepared_at: datetime,
    report_context: dict[str, object],
    stale: bool,
    mail: ForecastMail,
    loss_prompt: Mapping[str, object] | None = None,
) -> dict[str, str]:
    report = present_report(report_context, prepared_at=prepared_at, stale=stale)
    rendered, no_forecast = _render_report_bodies(report, mail=mail, loss_prompt=loss_prompt)
    if no_forecast:
        return {"format": PreparedMessageFormat.XLSX, **rendered}
    tomorrow = report.days[-1]
    return {
        "format": PreparedMessageFormat.XLSX,
        **rendered,
        "attachment_name": file_name(report, tomorrow.day, mail.edition),
        "attachment_base64": b64encode(build_workbook(report)).decode("ascii"),
    }
