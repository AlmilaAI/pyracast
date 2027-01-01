from datetime import date, datetime, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

from django.utils.formats import number_format
from django.utils.translation import gettext as _
from django.utils.translation import ngettext, pgettext

from pyracast.errors import CONTACT_EMAIL
from pyracast.method_forecasts.assumed_state import AssumedState
from pyracast.method_forecasts.other_figure import Assumption
from pyracast.notifications.formats import (
    assumed_day,
    day_text,
    moment_text,
    nearby_day,
    panel_power_number,
    recorded_day,
    update_moment_text,
)
from pyracast.notifications.models import ForecastMailUpdateStatus
from pyracast.notifications.presentation import ForecastReport, OtherDay, ReportDay, figure
from pyracast.outreach.last_mail import LastMailLine, LastMailState
from pyracast.plants.display_units import DisplayUnits

NBSP = "\u00a0"


def _power_text(value: float, unit: str, units: DisplayUnits) -> str:
    number = panel_power_number(value, scale=units.scale, decimals=units.summary_decimals)
    return f"{number}{NBSP}{unit}"


def grid_text(limit: float, units: DisplayUnits) -> str:
    if limit == 0:
        return _("No export")
    scaled = Decimal(str(limit)) * units.scale
    digits = len(format(scaled, "f").partition(".")[2].rstrip("0"))
    number = number_format(scaled, decimal_pos=digits, force_grouping=True)
    return _("Grid limit %(power)s") % {"power": f"{number}{NBSP}{units.ac_power}"}


def trading_lines(day: ReportDay, units: DisplayUnits) -> list[str]:
    lines = []
    if day.offer:
        price = number_format(Decimal(str(day.offer["minimum"])), decimal_pos=2)
        lines.append(_("Day-ahead · Lowest price %(price)s TL/MWh") % {"price": price})
    for start, end, limit in day.grid_limits:
        period = (
            f"{start:%d.%m %H:%M} \u2013 {end:%d.%m %H:%M}"
            if end
            else _("From %(start)s") % {"start": start.strftime("%d.%m %H:%M")}
        )
        lines.append(f"{grid_text(limit, units)} · {period}")
    return lines


def panels_text(panels_mwp: float, units: DisplayUnits) -> str:
    return _power_text(panels_mwp, units.dc_power, units)


def since_day_text(day: date) -> str:
    return assumed_day(day).replace(" ", NBSP)


def last_mail_text(line: LastMailLine, *, in_last_mail: bool) -> str:
    if line.state == LastMailState.GOES_ON:
        return _("The forecast emails will keep coming after %(day)s.") % {
            "day": nearby_day(line.day)
        }
    if in_last_mail:
        return _(
            "This is the last forecast email; it covers %(next_day)s. From then on you need a "
            "forecast of your own. Questions: %(contact)s"
        ) % {"next_day": nearby_day(line.day + timedelta(days=1)), "contact": CONTACT_EMAIL}
    return _(
        "The last forecast email comes on %(day)s and covers %(next_day)s. From then on you need a "
        "forecast of your own. Questions: %(contact)s"
    ) % {
        "day": nearby_day(line.day),
        "next_day": nearby_day(line.day + timedelta(days=1)),
        "contact": CONTACT_EMAIL,
    }


def assumed_state_line(state: AssumedState, report: ForecastReport) -> str:
    today, tomorrow = report.days[0], report.days[-1]
    in_service = panels_text(state.panels_mwp, report.display_units)
    if state.stations_in_service != state.station_count:
        in_service = _("%(working)d/%(count)d stations, %(panels)s") % {
            "working": state.stations_in_service,
            "count": state.station_count,
            "panels": in_service,
        }
    if state.since is not None and state.since <= today.day:
        in_service = _("%(state)s (since %(day)s)") % {
            "state": in_service,
            "day": recorded_day(state.since, today.day).replace(" ", NBSP),
        }
    if figure(tomorrow).outage == "included":
        return _("In service outside the full outage: %(state)s") % {"state": in_service}
    return _("In service: %(state)s") % {"state": in_service}


def _runs_again_text(back_at: datetime, report: ForecastReport) -> str:
    local = back_at.astimezone(ZoneInfo(report.timezone))
    clock = {"time": local.strftime("%H:%M")}
    if local.date() == report.days[0].day:
        return _("The plant counts as running again from %(time)s today.") % clock
    if local.hour or local.minute:
        return _("The plant counts as running again from %(time)s tomorrow.") % clock
    return _("The plant counts as running again from tomorrow.")


def back_in_service_lines(report: ForecastReport) -> list[str]:
    """Said on the day tomorrow's plan is filed, while a longer outage can still be recorded."""
    counted = []
    if stations := report.stations_back:
        counted.append(
            ngettext(
                "%(count)d inverter station counts as in service again from tomorrow.",
                "%(count)d inverter stations count as in service again from tomorrow.",
                stations,
            )
            % {"count": stations}
        )
    if back_at := report.plant_runs_again_at:
        counted.append(_runs_again_text(back_at, report))
    return [f"{line} {_('If the outage will last longer, update its end.')}" for line in counted]


def back_in_service_notes(report: ForecastReport) -> list[str]:
    """For the workbook, which is passed on: with the date, and without a request."""
    notes = []
    if stations := report.stations_back:
        line = ngettext(
            "%(count)d inverter station counts as in service again.",
            "%(count)d inverter stations count as in service again.",
            stations,
        ) % {"count": stations}
        notes.append(f"{day_text(report.days[-1].day)}: {line}")
    if back_at := report.plant_runs_again_at:
        local = back_at.astimezone(ZoneInfo(report.timezone))
        line = _("The plant counts as running again from %(time)s.") % {
            "time": local.strftime("%H:%M")
        }
        notes.append(f"{day_text(local.date())}: {line}")
    return notes


def other_figure_name(assumption: Assumption) -> str:
    return {
        Assumption.OUTAGE_OVER: _("If the outage ends"),
        Assumption.OUTAGE_GOES_ON: _("If the outage goes on"),
        Assumption.NO_OUTAGE: _("Without an outage"),
    }[assumption]


def figure_columns(units: DisplayUnits, other: OtherDay | None) -> tuple[str, ...]:
    """Over the hours, with the other figure of the day where it has one."""
    columns = [_("Forecast (%(unit)s)") % {"unit": units.energy}]
    if other is not None:
        columns.append(f"{other_figure_name(other.assumption)} ({units.energy})")
    return tuple(columns)


def unchecked_outages_line(report: ForecastReport) -> str:
    if report.outages_unchecked_since is None:
        return ""
    since = update_moment_text(
        report.outages_unchecked_since, timezone=report.timezone, today=report.days[0].day
    )
    return _("Outages entered or changed after %(time)s could not be checked.") % {"time": since}


def stale_notice(report: ForecastReport) -> tuple[str, str]:
    if not report.stale:
        return "", ""
    slot_at = report.days[-1].slot_at
    headline = (
        _("Tomorrow\u2019s forecast could not be updated.")
        if report.days[0].slot_at is not None and report.days[0].slot_at != slot_at
        else _("The forecast could not be updated.")
    )
    if slot_at is None:
        return headline, ""
    local = slot_at.astimezone(ZoneInfo(report.timezone))
    return headline, _("Last update: %(time)s") % {"time": moment_text(local)}


def update_status_line(day: ReportDay, *, timezone: str, today: date) -> str:
    if day.update_status == ForecastMailUpdateStatus.UPDATING:
        return pgettext("forecast mail update", "Updating")
    if day.update_status == ForecastMailUpdateStatus.FAILED:
        if day.update_as_of is not None:
            when = update_moment_text(day.update_as_of, timezone=timezone, today=today)
            return pgettext(
                "forecast mail update",
                "Could not update. Showing the forecast as of %(when)s.",
            ) % {"when": when}
        return pgettext("forecast mail update", "Could not update.")
    return ""
