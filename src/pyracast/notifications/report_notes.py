from datetime import date
from zoneinfo import ZoneInfo

from django.utils.translation import gettext as _
from django.utils.translation import pgettext

from pyracast.method_forecasts.assumed_state import AssumedState
from pyracast.notifications.formats import (
    assumed_day,
    moment_text,
    panel_power_number,
    recorded_day,
    update_moment_text,
)
from pyracast.notifications.models import ForecastMailUpdateStatus
from pyracast.notifications.presentation import ForecastReport, ReportDay, figure
from pyracast.plants.display_units import DisplayUnits

NBSP = "\u00a0"


def _power_text(value: float, unit: str, units: DisplayUnits) -> str:
    number = panel_power_number(value, scale=units.scale, decimals=units.summary_decimals)
    return f"{number}{NBSP}{unit}"


def panels_text(panels_mwp: float, units: DisplayUnits) -> str:
    return _power_text(panels_mwp, units.dc_power, units)


def since_day_text(day: date) -> str:
    return assumed_day(day).replace(" ", NBSP)


def assumed_state_line(state: AssumedState, report: ForecastReport) -> str:
    today, tomorrow = report.days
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
    slot_at = next(
        (day.slot_at for day in reversed(report.days) if day.slot_at is not None),
        None,
    )
    headline = _("The forecast could not be updated.")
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
