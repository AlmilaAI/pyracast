from datetime import date

from django.utils.translation import gettext as _
from django.utils.translation import ngettext, pgettext

from pyracast.method_forecasts.assumed_state import AssumedState
from pyracast.notifications.formats import assumed_day, panel_power_number, update_moment_text
from pyracast.notifications.models import ForecastMailUpdateStatus
from pyracast.notifications.presentation import ReportDay, figure
from pyracast.plants.display_units import DisplayUnits
from pyracast.plants.models import MeasurementBasis
from pyracast.plants.report_identity import limit_label

NBSP = "\u00a0"


def _power_text(value: float, unit: str, units: DisplayUnits) -> str:
    number = panel_power_number(value, scale=units.scale, decimals=units.summary_decimals)
    return f"{number}{NBSP}{unit}"


def panels_text(panels_mwp: float, units: DisplayUnits) -> str:
    return _power_text(panels_mwp, units.dc_power, units)


def since_day_text(day: date) -> str:
    return assumed_day(day).replace(" ", NBSP)


def _assumption(state: AssumedState, units: DisplayUnits, stopped: bool) -> str:
    panels = panels_text(state.panels_mwp, units)
    count = state.station_count
    if state.whole_plant and not stopped:
        if count is None:
            detail = _("whole plant in service (%(panels)s of panel capacity)")
        else:
            detail = ngettext(
                "whole plant in service (%(count)d inverter station, %(panels)s of panel capacity)",
                "whole plant in service (%(count)d inverter stations, "
                "%(panels)s of panel capacity)",
                count,
            )
    elif count is None:
        detail = _("%(panels)s of panel capacity in service")
    else:
        detail = ngettext(
            "%(working)d of %(count)d inverter station and %(panels)s of panel capacity in service",
            "%(working)d of %(count)d inverter stations and "
            "%(panels)s of panel capacity in service",
            count,
        )
    text = detail % {"count": count, "working": state.stations_in_service, "panels": panels}
    if state.since:
        text = _("%(state)s since %(day)s") % {"state": text, "day": since_day_text(state.since)}
    prefix = (
        _("Apart from the recorded full outage: %(state)s") if stopped else _("Assumes: %(state)s")
    )
    return prefix % {"state": text}


def day_notes(day: ReportDay, units: DisplayUnits) -> list[str]:
    notes = []
    state = day.assumed_state
    if state:
        notes.append(_assumption(state, units, figure(day).outage == "included"))
    basis = day.forecast_basis
    if not basis:
        return notes

    parts = []
    if not state or not state.whole_plant:
        parts.append(
            _("Panel capacity: %(panels)s")
            % {"panels": panels_text(basis.panel_capacity_mwp, units)}
        )
    if basis.limit_mw is not None and basis.limit_kind:
        parts.append(
            f"{limit_label(basis.limit_kind)}: {_power_text(basis.limit_mw, units.power, units)}"
        )
    parts.append(
        _("Meter point: %(basis)s") % {"basis": MeasurementBasis(basis.measurement_basis).label}
    )
    if basis.history_from:
        first = assumed_day(basis.history_from)
        if basis.history_through:
            history = _("History used: %(first)s \u2013 %(last)s") % {
                "first": first,
                "last": assumed_day(basis.history_through),
            }
            if basis.meter_days is not None:
                count = ngettext(
                    "%(count)d measured day", "%(count)d measured days", basis.meter_days
                ) % {"count": basis.meter_days}
                history += f" ({count})"
        else:
            history = _("History from: %(first)s") % {"first": first}
        parts.append(history)
    notes.append(" · ".join(parts))
    return notes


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
