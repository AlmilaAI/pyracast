from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal
from itertools import groupby
from math import isfinite
from typing import TYPE_CHECKING

from django.utils.formats import date_format, localize
from django.utils.translation import gettext, gettext_lazy

from pyracast.errors import DomainError, ErrorCode
from pyracast.forecast_method.contract import DatedFacts
from pyracast.incidents.evidence import IncidentEvidence
from pyracast.incidents.models import PARTIAL_EFFECTS
from pyracast.irradiance import local_day_bounds
from pyracast.plants.capacity import Row, covering, first_difference, local_day
from pyracast.plants.display_units import DisplayUnits, display_units_for
from pyracast.plants.incident_policy import hides_detection_hours
from pyracast.plants.layout import method_cap_mw

if TYPE_CHECKING:
    from django_stubs_ext import StrOrPromise

DAY = timedelta(days=1)
WHOLE_DAYS = gettext_lazy("Choose whole days for stations out or less panel capacity.")


@dataclass(frozen=True)
class DatedInService:
    first_day: date
    dc_mw: float
    export_limit_mw: float | None


@dataclass(frozen=True)
class PartialOutage:
    starts_at: datetime
    ends_at: datetime | None
    stations: frozenset[int]
    panels_mw: float | None


class CapacityInServiceError(ValueError):
    def __init__(self, day: date) -> None:
        super().__init__(f"No finite positive panel capacity stays in service on {day}.")
        self.day = day


def partial_outages(evidence: Iterable[IncidentEvidence]) -> tuple[PartialOutage, ...]:
    return tuple(
        PartialOutage(row.starts_at, row.ends_at, frozenset(row.stations_out), row.available_dc_mw)
        for row in evidence
        if row.cancelled_at is None and row.effect in PARTIAL_EFFECTS
    )


def covers(outage: PartialOutage, day: date, zone: str) -> bool:
    start, end = local_day_bounds(day, zone)
    return outage.starts_at <= start and (outage.ends_at is None or end <= outage.ends_at)


def stations_out_on(day: date, outages: Iterable[PartialOutage], zone: str) -> frozenset[int]:
    """A station named by two records counts once."""
    return frozenset().union(*(row.stations for row in outages if covers(row, day, zone)))


def dc_in_service_on(day: date, row: Row, outages: Sequence[PartialOutage], zone: str) -> float:
    """Distinct stations out reduce the row's panels by equal shares; a stated panel total is an
    absolute ceiling in MWp and the lowest one in force wins."""
    in_service = row.dc_capacity_mw
    if out := stations_out_on(day, outages, zone):
        count = row.inverter_station_count
        if count is None or max(out) > count:
            raise ValueError(f"Stations out on {day} are not in the row's station count.")
        in_service = in_service * (count - len(out)) / count
    ceilings = [
        outage.panels_mw
        for outage in outages
        if outage.panels_mw is not None and covers(outage, day, zone)
    ]
    return min([in_service, *ceilings])


def _boundary_days(moment: datetime, zone: str) -> tuple[date, date]:
    day = local_day(moment, zone)
    return day, day + DAY


def change_days(rows: Sequence[Row], outages: Iterable[PartialOutage], zone: str) -> list[date]:
    days = {row.first_day for row in rows}
    for outage in outages:
        days.update(_boundary_days(outage.starts_at, zone))
        if outage.ends_at is not None:
            days.update(_boundary_days(outage.ends_at, zone))
    return sorted(day for day in days if day >= rows[0].first_day)


def capacity_in_service(
    rows: Sequence[Row], outages: Sequence[PartialOutage], zone: str
) -> tuple[DatedInService, ...]:
    """One fact per change of the panels in service or the export limit; without partial
    outages these are the plant's dated limits."""
    facts = []
    for day in change_days(rows, outages, zone):
        row = covering(rows, day)
        dc_mw = dc_in_service_on(day, row, outages, zone)
        if not isfinite(dc_mw) or dc_mw <= 0:
            raise CapacityInServiceError(day)
        facts.append(DatedInService(day, dc_mw, row.export_limit_mw))
    return tuple(
        next(run) for _, run in groupby(facts, key=lambda fact: (fact.dc_mw, fact.export_limit_mw))
    )


def dated_facts_in_service(
    rows: Sequence[Row],
    outages: Sequence[PartialOutage],
    zone: str,
    measurement_basis: str,
) -> tuple[DatedFacts, ...]:
    """One method fact per change of panels in service or active method power cap."""
    facts = []
    for day in change_days(rows, outages, zone):
        row = covering(rows, day)
        dc_mw = dc_in_service_on(day, row, outages, zone)
        if not isfinite(dc_mw) or dc_mw <= 0:
            raise CapacityInServiceError(day)
        facts.append(DatedFacts(day, dc_mw, method_cap_mw(row, measurement_basis)))
    return tuple(
        next(run) for _, run in groupby(facts, key=lambda fact: (fact.dc_mw, fact.export_limit_mw))
    )


type Span = tuple[datetime, datetime | None]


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


def _covered(spans: Iterable[Span], moment: datetime) -> bool:
    return any(start <= moment and (end is None or moment < end) for start, end in spans)


def _first_hidden_difference(
    before: tuple[Span, ...], after: tuple[Span, ...], floor: datetime | None
) -> datetime | None:
    """The earliest instant at or after `floor` that exactly one of the two hides."""
    edges = {edge for start, end in (*before, *after) for edge in (start, end) if edge is not None}
    if floor is not None:
        edges = {edge for edge in edges if edge > floor} | {floor}
    return next(
        (moment for moment in sorted(edges) if _covered(before, moment) != _covered(after, moment)),
        None,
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
    capacity = first_difference(
        capacity_in_service(rows, before.partial, zone),
        capacity_in_service(rows, after.partial, zone),
        key=lambda fact: (fact.dc_mw, fact.export_limit_mw),
        since=since,
    )
    floor = None if since is None else local_day_bounds(since, zone)[0]
    moment = _first_hidden_difference(before.hidden, after.hidden, floor)
    hidden = None if moment is None else local_day(moment, zone)
    return min((day for day in (capacity, hidden) if day is not None), default=None)


def _day(day: date) -> str:
    return date_format(day, "j F Y")


def _refuse(message: StrOrPromise, field: str) -> DomainError:
    return DomainError(ErrorCode.INVALID_REQUEST, message, field=field)


def _is_midnight(moment: datetime, zone: str) -> bool:
    return local_day_bounds(local_day(moment, zone), zone)[0] == moment


def _rows_during(rows: Sequence[Row], outage: PartialOutage, zone: str) -> list[Row]:
    first = local_day(outage.starts_at, zone)
    back = None if outage.ends_at is None else local_day(outage.ends_at, zone)
    return [covering(rows, first)] + [
        row for row in rows if first < row.first_day and (back is None or row.first_day < back)
    ]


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
    """The record's own rules: whole local days from the first capacity row, a panel total below
    the panels of its first day, and stations named within one station count."""
    if not _is_midnight(outage.starts_at, zone):
        raise _refuse(WHOLE_DAYS, "starts_at")
    if outage.ends_at is not None and not _is_midnight(outage.ends_at, zone):
        raise _refuse(WHOLE_DAYS, "ends_at")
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
    """Every day some station and some panel capacity stay in service."""
    for day in change_days(rows, outages, zone):
        count = covering(rows, day).inverter_station_count
        if count is not None and len(stations_out_on(day, outages, zone)) >= count:
            raise _refuse(
                gettext("Every station would be out on %(date)s. Report a full outage instead.")
                % {"date": _day(day)},
                field,
            )
    try:
        capacity_in_service(rows, outages, zone)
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
    days = {first} | {row.first_day for row in (*before, *after) if row.first_day > first}
    for day in sorted(day for day in days if covers(outage, day, zone)):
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
