from base64 import b64encode
from dataclasses import dataclass
from datetime import date, datetime
from zoneinfo import ZoneInfo

from django.template.loader import render_to_string
from django.utils.translation import gettext as _

from pyracast.notifications.formats import (
    day_text,
    energy_number,
    file_name,
    long_day,
    moment_text,
    subject_day,
    utc_offset,
    with_edition,
)
from pyracast.notifications.links import forecast_day_url
from pyracast.notifications.models import PreparedMessageFormat
from pyracast.notifications.presentation import (
    Figure,
    ForecastReport,
    ReportDay,
    figure,
    present_report,
)
from pyracast.notifications.workbook import build_workbook
from pyracast.plants.display_units import DisplayUnits

NBSP = "\u00a0"


@dataclass(frozen=True)
class ForecastMail:
    footer: str
    plant_url: str
    edition: str | None = None
    due_line: str = ""


def text_heading(plant: str) -> str:
    return _("%(plant)s: generation forecast") % {"plant": plant}


def no_forecast_subject(plant: str, day: date, edition: str | None) -> str:
    return with_edition(
        _("%(plant)s: no forecast for %(date)s")
        % {"plant": " ".join(plant.split()), "date": subject_day(day)},
        edition,
    )


def no_forecast_sentence(day: date) -> str:
    return _("The forecast for %(date)s could not be prepared. This email contains no figures.") % {
        "date": long_day(day)
    }


def _subject(report: ForecastReport, shown: Figure, edition: str | None) -> str:
    tomorrow = report.days[-1]
    if shown.gap == "missing":
        return no_forecast_subject(report.plant_name, tomorrow.day, edition)
    values = {"plant": " ".join(report.plant_name.split()), "date": subject_day(tomorrow.day)}
    if shown.gap == "incomplete":
        subject = _("%(plant)s: forecast for %(date)s is incomplete")
    else:
        subject = _("%(plant)s: forecast for %(date)s")
    return with_edition(subject % values, edition)


def _amount(value: float, units: DisplayUnits, space: str) -> str:
    formatted = energy_number(value, scale=units.scale, decimals=units.summary_decimals)
    return f"{formatted}{space}{units.energy}"


def _notes(shown: Figure, units: DisplayUnits, space: str) -> list[str]:
    if shown.outage == "included":
        return [
            _("Includes the recorded full outage. Without it: %(energy)s.")
            % {"energy": _amount(shown.without_outage or 0, units, space)}
        ]
    if shown.outage in ("excluded", "unknown"):
        return [_("The recorded outage is not included in this figure.")]
    return []


def _gap(shown: Figure) -> str:
    if shown.gap == "incomplete":
        return _("Data is missing for some hours, so no daily total is given.")
    return _("No forecast data for this day.")


def _day(day: ReportDay, word: str, units: DisplayUnits) -> dict[str, object]:
    shown = figure(day)
    return {
        "word": word,
        "date": day_text(day.day),
        "value": ""
        if shown.value is None
        else energy_number(shown.value, scale=units.scale, decimals=units.summary_decimals),
        "gap": "" if shown.value is not None else _gap(shown),
        "notes": _notes(shown, units, NBSP),
        "text_notes": _notes(shown, units, " "),
    }


def _data_line(slot_at: datetime | None, timezone: str) -> str:
    if slot_at is None:
        return ""
    local = slot_at.astimezone(ZoneInfo(timezone))
    return _("Forecast data: %(time)s (%(offset)s)") % {
        "time": moment_text(local),
        "offset": utc_offset(local),
    }


def render_no_forecast(plant: str, tomorrow: date, mail: ForecastMail) -> dict[str, str]:
    context = {
        "subject": no_forecast_subject(plant, tomorrow, mail.edition),
        "heading": text_heading(plant),
        "kind": _("Generation forecast"),
        "plant": plant,
        "no_data": no_forecast_sentence(tomorrow),
        "due_line": mail.due_line,
        "action_label": _("Open plant in Pyracast"),
        "url": mail.plant_url,
        "footer": mail.footer,
    }
    return {
        "subject": str(context["subject"]),
        "body": render_to_string("notifications/forecast.txt", context).strip(),
        "html": render_to_string("notifications/forecast.html", context),
    }


def render_forecast(
    *,
    prepared_at: datetime,
    report_context: dict[str, object],
    stale: bool,
    mail: ForecastMail,
) -> dict[str, str]:
    report = present_report(report_context, prepared_at=prepared_at, stale=stale)
    today, tomorrow = report.days
    if all(figure(day).gap == "missing" for day in report.days):
        rendered = render_no_forecast(report.plant_name, tomorrow.day, mail)
        return {"format": PreparedMessageFormat.XLSX, **rendered}
    subject = _subject(report, figure(tomorrow), mail.edition)
    shared_slot = report.shared_slot_at
    days = [
        {
            **_day(day, label, report.display_units),
            "data_line": _data_line(day.slot_at, report.timezone) if shared_slot is None else "",
        }
        for day, label in ((tomorrow, _("Tomorrow")), (today, _("Today")))
    ]
    template_context = {
        "subject": subject,
        "heading": text_heading(report.plant_name),
        "kind": _("Generation forecast"),
        "plant": report.plant_name,
        "days": days,
        "unit": report.unit,
        "stale": _("Newer forecast data was not available.") if report.stale else "",
        "data_line": _data_line(shared_slot, report.timezone),
        "attachment_line": _("Hourly values are in the attached Excel file."),
        "due_line": mail.due_line,
        "action_label": _("Open forecast in Pyracast"),
        "url": forecast_day_url(mail.plant_url, tomorrow.day),
        "footer": mail.footer,
    }
    return {
        "format": PreparedMessageFormat.XLSX,
        "subject": subject,
        "body": render_to_string("notifications/forecast.txt", template_context).strip(),
        "html": render_to_string("notifications/forecast.html", template_context),
        "attachment_name": file_name(report.plant_name, tomorrow.day, mail.edition),
        "attachment_base64": b64encode(build_workbook(report)).decode("ascii"),
    }
