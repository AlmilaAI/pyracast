"""The closed months of one plant as the comparison counts them, read once and as known now."""

from collections import Counter
from collections.abc import Collection, Iterator, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta
from decimal import Decimal

from pyracast.db import limited_savepoint, no_query_after, read_snapshot
from pyracast.incidents.capacity_in_service import partial_outages
from pyracast.incidents.capacity_timeline import CapacityInService
from pyracast.incidents.evidence import IncidentEvidence, pinned_incidents
from pyracast.incidents.models import PARTIAL_EFFECTS
from pyracast.local_time import local_day_bounds
from pyracast.method_forecasts.as_issued_reads import (
    SpanTruth,
    counted_figure,
    day_ahead_decision_cutoff,
    day_evidence,
    span_truth,
)
from pyracast.method_forecasts.as_issued_scores import Meter
from pyracast.method_forecasts.deleted_days import (
    days_without_their_forecast,
    first_deleted_live_day,
)
from pyracast.method_forecasts.kgup_reads import KgupDay, kgup_forecast_days
from pyracast.outreach.departure import ZONE
from pyracast.outreach.figures import (
    DAYS_A_MONTH,
    Hour,
    LeftOut,
    Month,
    Origin,
    PowerOut,
)
from pyracast.outreach.moved_output import stands_an_hour_off
from pyracast.plants.capacity import Row, in_force, plant_capacity
from pyracast.plants.compared_hours import as_decimal
from pyracast.plants.issued_forecasts import (
    counted_outage_ids,
    live_issue_rounds,
    recalculated_issues,
)
from pyracast.plants.measurements import MeterHoursBySource
from pyracast.plants.models import (
    MethodIssue,
    ObservationQuality,
    Plant,
    PlantConfiguration,
)
from pyracast.plants.production_import_clock import WARNED_MINUTES, time_shift
from pyracast.plants.reading_checks import day_conditions
from pyracast.plants.sensor_readings import Site

# Older months rest on stand-in weather or chose the settings of the method.
FIRST_MONTH = date(2026, 5, 1)
MOST_MONTHS = 12
# Output and plans of a month are in by this day of the next one.
CLOSING_DAY = 5
READ_LIMIT = timedelta(seconds=15)
_HOUR = timedelta(hours=1)


def month_after(first: date) -> date:
    return (first + timedelta(days=31)).replace(day=1)


def _month_before(first: date) -> date:
    return (first - timedelta(days=1)).replace(day=1)


def _days(first: date, last: date) -> list[date]:
    return [first + timedelta(days=offset) for offset in range((last - first).days + 1)]


def closed_months(today: date) -> list[date]:
    month = _month_before(today.replace(day=1))
    if today.day < CLOSING_DAY:
        month = _month_before(month)
    closed: list[date] = []
    while month >= FIRST_MONTH and len(closed) < MOST_MONTHS:
        closed.insert(0, month)
        month = _month_before(month)
    return closed


def record_start(now: datetime) -> date:
    """The first day of the twelve closed months that a figure for a firm may draw on."""
    return closed_months(now.astimezone(ZONE).date())[0]


def deleted_from_the_record(plant_id: int, now: datetime, first: date | None = None) -> list[date]:
    """The days whose forecasts we deleted, also those before the record from `first` on. With one
    of them no comparison, no offer mail and no pack shows a figure of the plant: what is left
    would look better than the record was, and an older month would stand in for it."""
    start = record_start(now)
    return sorted(days_without_their_forecast(plant_id, min(start, first or start)))


def next_to_close(today: date) -> tuple[date, date]:
    """The month that can be compared next, and from which day on."""
    month = today.replace(day=1)
    if today.day < CLOSING_DAY:
        month = _month_before(month)
    return month, month_after(month).replace(day=CLOSING_DAY)


@dataclass(frozen=True, slots=True)
class Evidence:
    months: tuple[Month, ...]
    # Real-time generation, which anyone can read; else the plant's own settlement meter.
    public: bool
    deleted: tuple[date, ...]


def read_evidence(plant: Plant, now: datetime) -> Evidence:
    today = now.astimezone(ZONE).date()
    months = closed_months(today)
    first, last = months[0], month_after(months[-1]) - timedelta(days=1)
    with read_snapshot(), limited_savepoint(READ_LIMIT), no_query_after(READ_LIMIT):
        truth = span_truth(plant, first, last, now)
        # Even a superseded or deleted forecast marks the start of live months. Never backfill them.
        live = (
            live_issue_rounds(plant.pk, date.min, last, known_by=now)
            .order_by("target_date")
            .values_list("target_date", flat=True)
            .first()
        )
        starts = (live, first_deleted_live_day(plant.pk, last))
        first_live = min((day for day in starts if day is not None), default=None)
        issued = kgup_forecast_days(plant, first, last, now)
        recalculated = recalculated_issues(plant.pk, first, last, today, known_by=now)
        meter = _covering_meter(truth.meters)
        reading = _Reading(
            truth,
            meter,
            issued,
            recalculated,
            _counted_outages(plant.pk, recalculated.values()),
            plant_capacity(plant)[1],
            first_live,
        )
        return Evidence(
            tuple(map(reading.month, months)),
            public=meter == "provisional",
            deleted=tuple(deleted_from_the_record(plant.pk, now)),
        )


def _covering_meter(meters: MeterHoursBySource) -> Meter:
    """The public meter, unless only the settlement meter covers the newest month."""
    newest_public, newest_settled = (
        max(_covered_months(readings), default=date.min)
        for readings in (meters.provisional, meters.settlement)
    )
    if not meters.provisional or newest_settled > newest_public:
        return "settlement"
    return "provisional"


def _covered_months(readings: Collection[datetime]) -> list[date]:
    days = {hour.astimezone(ZONE).date() for hour in readings}
    by_month = Counter(day.replace(day=1) for day in days)
    return [month for month, count in by_month.items() if count >= DAYS_A_MONTH]


def _counted_outages(
    plant_id: int, estimates: Collection[MethodIssue]
) -> dict[date, tuple[IncidentEvidence, ...]]:
    """The outages as each estimate read them; the records can have changed since."""
    ids_by_day = counted_outage_ids(estimates)
    revisions = sorted({pk for ids in ids_by_day.values() for pk in ids})
    outages = {row.revision_id: row for row in pinned_incidents(plant_id, revisions)}
    return {day: tuple(outages[pk] for pk in ids) for day, ids in ids_by_day.items()}


@dataclass(frozen=True, slots=True)
class _Metered:
    starts_at: datetime
    day: date
    energy_mwh: Decimal
    quality: str = ObservationQuality.VALID

    @property
    def ends_at(self) -> datetime:
        return self.starts_at + _HOUR


@dataclass(frozen=True, slots=True)
class _Reading:
    truth: SpanTruth
    meter: Meter
    issued: Mapping[date, KgupDay]
    recalculated: Mapping[date, MethodIssue]
    counted_outages: Mapping[date, tuple[IncidentEvidence, ...]]
    capacity: Sequence[Row]
    first_issued: date | None

    def month(self, first: date) -> Month:
        days = _days(first, month_after(first) - timedelta(days=1))
        since = self.first_issued
        was_issued = since is not None and since <= days[-1]
        hours = tuple(
            hour
            for day in days
            for hour in self._hours(day, self.issued[day] if was_issued else None)
        )
        if not self._clock_proven(days, hours):
            hours = tuple(replace(h, unusable=h.unusable or LeftOut.CLOCK) for h in hours)
        return Month(
            first=first,
            origin=Origin.ISSUED if was_issued else Origin.RECALCULATED,
            hours=hours,
            began_inside=since is not None and first < since <= days[-1],
            later_outages=tuple(
                day for day in days if not was_issued and self._knew_later_outage(day)
            ),
        )

    def _hours(self, day: date, live: KgupDay | None) -> Iterator[Hour]:
        forecast = (
            live.forecast
            if live is not None
            else counted_figure(self.recalculated.get(day), context="company_comparison")
        )
        evidence = day_evidence(self.truth, day, None, forecast)
        production, plan = self._production, evidence.plan or {}
        wrong = evidence.false_zero_hours.get(self.meter, frozenset())
        for start in evidence.scored_hours:
            yield Hour(
                day=day,
                start=start,
                production=_decimal(production.get(start)),
                plan=_decimal(plan.get(start)),
                forecast=_decimal(evidence.forecast.get(start)),
                issued_at=live.available_at if live and live.selected else None,
                power_out=self._power_out(day, start, limited=start in evidence.curtailed_hours),
                unusable=LeftOut.WRONG_READING if start in wrong else None,
            )

    def _power_out(self, day: date, start: datetime, *, limited: bool) -> PowerOut | None:
        outages = self.truth.outages_in(self.meter, start)
        if not outages and not limited:
            return None
        installed, partial = in_force(self.capacity, day), partial_outages(outages)
        stopped = any(row.stops_plant for row in outages)
        if installed is None or (not stopped and (limited or len(partial) < len(outages))):
            return PowerOut()
        share = 1 if stopped else CapacityInService(day, installed, partial).share_out
        return PowerOut(
            mwp=_decimal(round(share * installed.dc_capacity_mw, 3)),
            # One station of ten is a tenth, whatever binary fractions make of it.
            share=_decimal(round(share, 6)),
        )

    @property
    def _production(self) -> Mapping[datetime, float]:
        meters = self.truth.meters
        return meters.provisional if self.meter == "provisional" else meters.settlement

    def _clock_proven(self, days: Sequence[date], hours: Sequence[Hour]) -> bool:
        """The platform prints the output of some plants an hour early or late."""
        location = self.truth.location
        readings = {day: rows for day in days if (rows := self._readings(day, location.timezone))}
        if not readings:
            return True
        installed = {
            day: row for day in readings if (row := in_force(self.capacity, day)) is not None
        }
        if (
            not isinstance(location, PlantConfiguration)
            or len(installed) < len(readings)
            or stands_an_hour_off(hours, self._production)
        ):
            return False
        site = Site(location.timezone, float(location.latitude), float(location.longitude))
        conditions = day_conditions(
            location, installed, site.timezone, site.latitude, site.longitude
        )
        shift = time_shift(readings, conditions, site)
        return shift is not None and abs(shift.minutes) < WARNED_MINUTES

    def _readings(self, day: date, zone: str) -> list[_Metered]:
        start, end = local_day_bounds(day, zone)
        hours = (start + index * _HOUR for index in range((end - start) // _HOUR))
        return [
            _Metered(hour, day, as_decimal(energy))
            for hour in hours
            if (energy := self._production.get(hour)) is not None
        ]

    def _knew_later_outage(self, day: date) -> bool:
        """Only a partial outage lowers a recalculated forecast; a full stop never does."""
        start, end = local_day_bounds(day, self.truth.location.timezone)
        return any(
            row.effect in PARTIAL_EFFECTS
            and row.recorded_at > day_ahead_decision_cutoff(day)
            and row.overlaps(start, end)
            for row in self.counted_outages.get(day, ())
        )


def _decimal(value: float | None) -> Decimal | None:
    return None if value is None else as_decimal(value)
