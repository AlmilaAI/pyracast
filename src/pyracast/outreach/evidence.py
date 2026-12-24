"""The closed months of one plant as the comparison counts them, read once and as known now."""

from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal

from pyracast.db import limited_savepoint, read_snapshot
from pyracast.incidents.models import PARTIAL_EFFECTS
from pyracast.irradiance import local_day_bounds
from pyracast.method_forecasts.as_issued_reads import (
    SpanTruth,
    counted_figure,
    day_ahead_decision_cutoff,
    day_evidence,
    span_truth,
)
from pyracast.method_forecasts.as_issued_scores import Meter
from pyracast.outreach.departure import ZONE
from pyracast.outreach.figures import Hour, LeftOut, Month, Origin
from pyracast.plants.capacity import Row, in_force, plant_capacity
from pyracast.plants.compared_hours import as_decimal
from pyracast.plants.issued_forecasts import day_ahead_issues, recalculated_issues
from pyracast.plants.models import (
    MethodIssue,
    MethodIssueOrigin,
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


def read_evidence(plant: Plant, now: datetime) -> Evidence:
    today = now.astimezone(ZONE).date()
    months = closed_months(today)
    if not months:
        return Evidence((), public=False)
    first, last = months[0], month_after(months[-1]) - timedelta(days=1)
    with read_snapshot(), limited_savepoint(READ_LIMIT):
        truth = span_truth(plant, first, last, now)
        issued = day_ahead_issues(
            plant.pk, {day: day_ahead_decision_cutoff(day) for day in _days(first, last)}
        )
        recalculated = recalculated_issues(plant.pk, first, last, today, known_by=now)
        meter: Meter = "provisional" if truth.meters.provisional else "settlement"
        reading = _Reading(
            truth, meter, issued, recalculated, plant_capacity(plant)[1], min(issued, default=None)
        )
        return Evidence(tuple(map(reading.month, months)), public=meter == "provisional")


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
    issued: Mapping[date, MethodIssue]
    recalculated: Mapping[date, MethodIssue]
    capacity: Sequence[Row]
    first_issued: date | None

    def month(self, first: date) -> Month:
        days = _days(first, month_after(first) - timedelta(days=1))
        since = self.first_issued
        was_issued = since is not None and since <= days[-1]
        issues = self.issued if was_issued else self.recalculated
        doubted = not self._clock_proven(days)
        return Month(
            first=first,
            origin=Origin.ISSUED if was_issued else Origin.RECALCULATED,
            hours=tuple(
                hour for day in days for hour in self._hours(day, issues.get(day), doubted=doubted)
            ),
            began_inside=since is not None and first < since <= days[-1],
            later_outages=tuple(
                day
                for day in days
                if not was_issued and day in issues and self._knew_later_outage(day)
            ),
            methods=frozenset(issues[day].version for day in days if day in issues),
        )

    def _hours(self, day: date, issue: MethodIssue | None, *, doubted: bool) -> Iterator[Hour]:
        evidence = day_evidence(
            self.truth, day, None, counted_figure(issue, context="company_comparison")
        )
        production, plan = self._production, evidence.plan or {}
        issued_at = (
            issue.issued_at
            if issue is not None and issue.origin == MethodIssueOrigin.LIVE
            else None
        )
        wrong = evidence.false_zero_hours.get(self.meter, frozenset())
        for start in evidence.scored_hours:
            unusable = LeftOut.CLOCK if doubted else None
            yield Hour(
                day=day,
                start=start,
                production=_decimal(production.get(start)),
                plan=_decimal(plan.get(start)),
                forecast=_decimal(evidence.forecast.get(start)),
                issued_at=issued_at,
                stopped=start in evidence.outage_hours[self.meter]
                or start in evidence.curtailed_hours,
                unusable=LeftOut.WRONG_READING if start in wrong else unusable,
            )

    @property
    def _production(self) -> Mapping[datetime, float]:
        meters = self.truth.meters
        return meters.provisional if self.meter == "provisional" else meters.settlement

    def _clock_proven(self, days: Sequence[date]) -> bool:
        """The platform prints the output of some plants an hour early or late."""
        location = self.truth.location
        installed = {day: row for day in days if (row := in_force(self.capacity, day)) is not None}
        readings = {
            day: rows for day in installed if (rows := self._readings(day, location.timezone))
        }
        if not readings or not isinstance(location, PlantConfiguration):
            return True
        site = Site(location.timezone, float(location.latitude), float(location.longitude))
        conditions = day_conditions(
            location,
            {day: installed[day] for day in readings},
            site.timezone,
            site.latitude,
            site.longitude,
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
            for row in self.truth.outages[self.meter]
        )


def _decimal(value: float | None) -> Decimal | None:
    return None if value is None else as_decimal(value)
