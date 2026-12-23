from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from itertools import groupby
from math import isfinite
from operator import attrgetter
from typing import TYPE_CHECKING
from zoneinfo import ZoneInfo

from django.utils.formats import date_format, localize
from django.utils.translation import gettext, gettext_lazy

from pyracast.errors import DomainError, ErrorCode
from pyracast.forecast_method.contract import DatedFacts
from pyracast.incidents.capacity_timeline import (
    CapacityInServiceError,
    CapacityTimeline,
    PartialOutage,
    Span,
    capacity_timeline,
    in_force,
)
from pyracast.incidents.evidence import IncidentEvidence
from pyracast.incidents.models import PARTIAL_EFFECTS
from pyracast.irradiance import local_day_bounds
from pyracast.plants.capacity import Row, covering, first_difference, local_day
from pyracast.plants.display_units import DisplayUnits, display_units_for
from pyracast.plants.incident_policy import hides_detection_hours
from pyracast.plants.layout import method_cap_mw

if TYPE_CHECKING:
    from django_stubs_ext import StrOrPromise

WHOLE_DAYS = gettext_lazy("Choose whole days for stations out or less panel capacity.")
WHOLE_HOUR = gettext_lazy("Choose a whole hour.")


@dataclass(frozen=True)
class DatedInService:
    first_day: date
    dc_mw: float
    export_limit_mw: float | None


def partial_outages(evidence: Iterable[IncidentEvidence]) -> tuple[PartialOutage, ...]:
    return tuple(
        PartialOutage(row.starts_at, row.ends_at, frozenset(row.stations_out), row.available_dc_mw)
        for row in evidence
        if row.cancelled_at is None and row.effect in PARTIAL_EFFECTS
    )


def _first_of_each_run[T: (DatedInService, DatedFacts)](facts: Iterable[T]) -> tuple[T, ...]:
    return tuple(
        next(run) for _, run in groupby(facts, key=lambda fact: (fact.dc_mw, fact.export_limit_mw))
    )


def capacity_in_service(
    rows: Sequence[Row], outages: Sequence[PartialOutage], zone: str
) -> tuple[DatedInService, ...]:
    """One fact per change of the panels in service or the export limit; without partial
    outages these are the plant's dated limits."""
    timeline = capacity_timeline(rows, outages, zone)
    return _first_of_each_run(
        DatedInService(state.day, state.dc_mw, state.row.export_limit_mw)
        for state in map(timeline.on, timeline.change_days())
    )


def first_capacity_change(
    before: Sequence[Row], after: Sequence[Row], outages: Sequence[PartialOutage], zone: str
) -> date | None:
    """The first day whose limits or panels in service differ: while stations are out, a change
    of their own powers alone moves the panels."""
    days = (
        first_difference(before, after),
        first_difference(
            capacity_in_service(before, outages, zone),
            capacity_in_service(after, outages, zone),
            key=attrgetter("dc_mw"),
        ),
    )
    return min((day for day in days if day is not None), default=None)


def dated_facts_in_service(
    rows: Sequence[Row],
    outages: Sequence[PartialOutage],
    zone: str,
    measurement_basis: str,
) -> tuple[DatedFacts, ...]:
    """One method fact per change of panels in service or active method power cap."""
    timeline = capacity_timeline(rows, outages, zone)
    return _first_of_each_run(
        DatedFacts(state.day, state.dc_mw, method_cap_mw(state.row, measurement_basis))
        for state in map(timeline.on, timeline.change_days())
    )


@dataclass(frozen=True)
class DetectionInputs:
    """What the outage records change in a scan, with the capacity rows: the partial outages
    scale the panels in service and the hidden spans keep their readings out."""

    partial: tuple[PartialOutage, ...]
    hidden: tuple[Span, ...]


def merged_spans(spans: Iterable[Span]) -> tuple[Span, ...]:
    """An open end (None) runs on without limit."""
    merged: list[Span] = []
    for start, end in sorted(spans, key=lambda span: span[0]):
        if merged and (merged[-1][1] is None or start <= merged[-1][1]):
            last = merged[-1][1]
            merged[-1] = (merged[-1][0], None if last is None or end is None else max(last, end))
        else:
            merged.append((start, end))
    return tuple(merged)


def detection_inputs(evidence: Iterable[IncidentEvidence]) -> DetectionInputs:
    rows = tuple(evidence)
    return DetectionInputs(
        partial_outages(rows),
        merged_spans((row.starts_at, row.ends_at) for row in rows if hides_detection_hours(row)),
    )


def first_detection_change(
    rows: Sequence[Row],
    before: DetectionInputs,
    after: DetectionInputs,
    zone: str,
    *,
    since: date | None,
) -> date | None:
    """The first local day from `since` whose capacity in service or hidden hours differ."""
    old, new = (
        capacity_timeline(rows, inputs.partial, zone, inputs.hidden) for inputs in (before, after)
    )
    changes = {period.starts_at for period in (*old.periods, *new.periods)}
    if since is not None:
        floor = max(local_day_bounds(since, zone)[0], old.periods[0].starts_at)
        changes = {moment for moment in changes if moment > floor} | {floor}

    def read(timeline: CapacityTimeline, moment: datetime) -> tuple[float, bool]:
        period = timeline.at(moment)
        return period.capacity.dc_mw, period.whole_plant_out

    return next(
        (
            local_day(moment, zone)
            for moment in sorted(changes)
            if read(old, moment) != read(new, moment)
        ),
        None,
    )


def _day(day: date) -> str:
    return date_format(day, "j F Y")


def _refuse(message: StrOrPromise, field: str) -> DomainError:
    return DomainError(ErrorCode.INVALID_REQUEST, message, field=field)


def is_whole_plant_hour(moment: datetime, zone: str) -> bool:
    local = moment.astimezone(ZoneInfo(zone))
    return (local.minute, local.second, local.microsecond) == (0, 0, 0)


def _is_midnight(moment: datetime, zone: str) -> bool:
    return local_day_bounds(local_day(moment, zone), zone)[0] == moment


def check_whole_days(outage: PartialOutage, zone: str) -> None:
    """The forecast method reads whole days, so no record of single hours is accepted yet."""
    for field, moment in (("starts_at", outage.starts_at), ("ends_at", outage.ends_at)):
        if moment is not None and not _is_midnight(moment, zone):
            raise _refuse(WHOLE_DAYS, field)


def _rows_during(rows: Sequence[Row], outage: PartialOutage, zone: str) -> list[Row]:
    periods = capacity_timeline(rows, (outage,), zone).periods
    return [period.capacity.row for period in periods if period.capacity.losses]


def _check_station_numbers(rows: Sequence[Row], outage: PartialOutage, zone: str) -> None:
    during = _rows_during(rows, outage, zone)
    first = local_day(outage.starts_at, zone)
    for index, row in enumerate(during):
        if row.inverter_station_count is None:
            raise _refuse(
                gettext(
                    "No number of inverter stations is entered for %(date)s. "
                    "Enter it under Capacity first."
                )
                % {"date": _day(row.first_day if index else first)},
                "stations_out",
            )
    for row in during[1:]:
        if row.inverter_station_count != during[0].inverter_station_count:
            raise _refuse(
                gettext(
                    "The number of inverter stations changes on %(date)s. Record the days "
                    "before it and the days from it as separate outages."
                )
                % {"date": _day(row.first_day)},
                "ends_at",
            )
    count = during[0].inverter_station_count
    if count is not None and (number := max(outage.stations)) > count:
        raise _refuse(
            gettext("Station %(number)s is not in the station count on %(date)s.")
            % {"number": number, "date": _day(first)},
            "stations_out",
        )


def _dc_value(value_mw: float, units: DisplayUnits) -> str:
    scaled = Decimal(repr(value_mw))
    if units.scale == 1000:
        scaled = scaled.scaleb(3)
    return str(localize(scaled.normalize()))


def check_partial_outage(
    rows: Sequence[Row],
    outage: PartialOutage,
    zone: str,
    *,
    units: DisplayUnits | None = None,
) -> None:
    """The record's own rules: whole plant hours from the first capacity row, a panel total below
    the panels of its first day, and stations named within one station count."""
    for field, moment in (("starts_at", outage.starts_at), ("ends_at", outage.back_at)):
        if moment is not None and not is_whole_plant_hour(moment, zone):
            raise _refuse(WHOLE_HOUR, field)
    first = local_day(outage.starts_at, zone)
    if first < rows[0].first_day:
        raise _refuse(
            gettext("Choose %(date)s or a later day.") % {"date": _day(rows[0].first_day)},
            "starts_at",
        )
    if outage.panels_mw is not None:
        capacity = covering(rows, first).dc_capacity_mw
        if not isfinite(outage.panels_mw) or not 0 < outage.panels_mw < capacity:
            active_units = units or display_units_for(None, None)
            raise DomainError(
                ErrorCode.INCIDENT_CAPACITY_EXCEEDED,
                gettext("Enter less than the panel capacity of %(value)s %(unit)s.")
                % {"value": _dc_value(capacity, active_units), "unit": active_units.dc_power},
                field="available_dc_mw",
            )
    if outage.stations:
        _check_station_numbers(rows, outage, zone)


def check_capacity_in_service(
    rows: Sequence[Row], outages: Sequence[PartialOutage], zone: str, *, field: str
) -> None:
    """Every hour some station and some panel capacity stay in service."""
    capacities = [period.capacity for period in capacity_timeline(rows, outages, zone).periods]
    for capacity in capacities:
        if capacity.every_station_out:
            raise _refuse(
                gettext("Every station would be out on %(date)s. Report a full outage instead.")
                % {"date": _day(capacity.day)},
                field,
            )
    for capacity in capacities:
        try:
            _ = capacity.dc_mw
        except CapacityInServiceError as error:
            raise _refuse(
                gettext("No panel capacity would stay in service on %(date)s.")
                % {"date": _day(error.day)},
                field,
            ) from error


def check_partial_outages(
    rows: Sequence[Row],
    written: PartialOutage,
    others: Sequence[PartialOutage],
    zone: str,
    *,
    units: DisplayUnits | None = None,
) -> None:
    check_partial_outage(rows, written, zone, units=units)
    field = "stations_out" if written.stations else "available_dc_mw"
    check_capacity_in_service(rows, (*others, written), zone, field=field)


def _check_panel_total_kept(
    rows: Sequence[Row],
    outage: PartialOutage,
    first: date,
    *,
    units: DisplayUnits | None = None,
) -> None:
    if outage.panels_mw is not None and outage.panels_mw >= covering(rows, first).dc_capacity_mw:
        active_units = units or display_units_for(None, None)
        raise _refuse(
            gettext(
                "An outage record states %(value)s %(unit)s of panels in service from %(date)s. "
                "Enter more panel capacity than that."
            )
            % {
                "value": _dc_value(outage.panels_mw, active_units),
                "unit": active_units.dc_power,
                "date": _day(first),
            },
            "dc_capacity_mw",
        )


def _check_station_count_kept(
    before: Sequence[Row], after: Sequence[Row], outage: PartialOutage, first: date, zone: str
) -> None:
    later = {row.first_day for row in (*before, *after) if row.first_day > first}
    covered = {
        day
        for day in later
        if in_force((outage.starts_at, outage.back_at), local_day_bounds(day, zone)[0])
    }
    for day in sorted({first} | covered):
        if covering(before, day).inverter_station_count != (
            covering(after, day).inverter_station_count
        ):
            raise _refuse(
                gettext(
                    "Outage records name stations on %(date)s. End them before you "
                    "change the station count."
                )
                % {"date": _day(day)},
                "inverter_station_count",
            )


def check_capacity_change(
    before: Sequence[Row],
    after: Sequence[Row],
    outages: Sequence[PartialOutage],
    zone: str,
    *,
    units: DisplayUnits | None = None,
) -> None:
    """A capacity save keeps every partial record valid: on or after the first row, its panel
    total below its first day's panels, its station count unchanged, capacity left in service."""
    for outage in outages:
        first = local_day(outage.starts_at, zone)
        if first < after[0].first_day:
            raise _refuse(
                gettext("Outage records cover %(date)s. Choose that day or an earlier day.")
                % {"date": _day(first)},
                "first_day",
            )
        _check_panel_total_kept(after, outage, first, units=units)
        if outage.stations:
            _check_station_count_kept(before, after, outage, first, zone)
    check_capacity_in_service(after, outages, zone, field="dc_capacity_mw")
