"""Whether a period may be set against the plant's own plan, and what it says. Hours come in, a
`Period` goes out; no screen, mail or form decides a second time."""

from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from enum import StrEnum

DAYS_A_MONTH = 25
MONTHS_OF_A_QUARTER = 3
# Under this share of less error a month is chance as often as not.
_CLEAR_SHARE = Decimal("0.10")
_COUNTED_SHARE = Decimal("0.90")
_STOPPED_SHARE = Decimal("0.02")
# One inverter station out for months is no stop: the plan and our forecast both know of it.
_STOP_OF_THE_POWER = Decimal("0.1")
BEST_DAYS_A_MONTH = 3
_ZERO = Decimal(0)


class Origin(StrEnum):
    ISSUED = "issued"
    RECALCULATED = "recalculated"


class LeftOut(StrEnum):
    NO_PRODUCTION = "no_production"
    # A zero the plant itself called wrong.
    WRONG_READING = "wrong_reading"
    # The month's output does not stand at the hours of the sun.
    CLOCK = "clock"
    NO_PLAN = "no_plan"
    NO_FORECAST = "no_forecast"


@dataclass(frozen=True, slots=True)
class Errors:
    """Sums of the absolute hourly errors of both sides over the same hours."""

    plan: Decimal = _ZERO
    ours: Decimal = _ZERO

    def __add__(self, other: Errors) -> Errors:
        return Errors(self.plan + other.plan, self.ours + other.ours)

    @property
    def lead(self) -> Decimal:
        return self.plan - self.ours

    @property
    def clearly_ours(self) -> bool:
        return self.plan > 0 and self.lead >= _CLEAR_SHARE * self.plan

    @property
    def clearly_the_plans(self) -> bool:
        return self.ours > 0 and -self.lead >= _CLEAR_SHARE * self.ours


@dataclass(frozen=True, slots=True)
class PowerOut:
    """What was out of service or limited in an hour; None where nobody stated how much."""

    mwp: Decimal | None = None
    share: Decimal | None = None

    @property
    def is_stop(self) -> bool:
        """An outage of unknown size counts, for it may have been a stop."""
        return self.share is None or self.share >= _STOP_OF_THE_POWER


@dataclass(frozen=True, slots=True)
class Hour:
    """One daylight hour, in MWh; None is missing, never zero."""

    day: date
    start: datetime
    production: Decimal | None
    plan: Decimal | None
    forecast: Decimal | None
    issued_at: datetime | None = None
    power_out: PowerOut | None = None
    unusable: LeftOut | None = None

    @property
    def stopped(self) -> bool:
        return self.power_out is not None and self.power_out.is_stop

    @property
    def left_out(self) -> LeftOut | None:
        if self.production is None:
            return LeftOut.NO_PRODUCTION
        if self.unusable is not None:
            return self.unusable
        if self.plan is None:
            return LeftOut.NO_PLAN
        return LeftOut.NO_FORECAST if self.forecast is None else None

    @property
    def errors(self) -> Errors | None:
        """None for an hour left out, on both sides alike."""
        if (
            self.unusable is not None
            or self.production is None
            or self.plan is None
            or self.forecast is None
        ):
            return None
        return Errors(abs(self.plan - self.production), abs(self.forecast - self.production))


@dataclass(frozen=True, slots=True)
class Month:
    first: date
    origin: Origin
    hours: tuple[Hour, ...]
    # Issuing began after the first of this month; its earlier days are never filled up.
    began_inside: bool = False
    # Days whose recalculated forecast knew a partial outage that was recorded later.
    later_outages: tuple[date, ...] = ()
    # Days whose forecasts we deleted.
    deleted: tuple[date, ...] = ()

    @property
    def usable(self) -> bool:
        issued = {hour.day for hour in self.hours if hour.forecast is not None}
        return not self.began_inside or len(issued) >= DAYS_A_MONTH


class Reason(StrEnum):
    """Why a period claims nothing."""

    DELETED = "deleted"
    TWO_ORIGINS = "two_origins"
    NO_PLAN = "no_plan"
    CLOCK = "clock"
    MISSING = "missing"
    STOPPED = "stopped"
    PLAN_CLOSER = "plan_closer"
    SMALL = "small"
    FEW_DAYS = "few_days"
    NOT_LASTING = "not_lasting"


class Verdict(StrEnum):
    CLOSER = "closer"
    NO_CLEAR_DIFFERENCE = "no_clear_difference"
    FEW_DAYS = "few_days"
    NOT_LASTING = "not_lasting"
    PLAN_CLOSER = "plan_closer"
    STOPPED = "stopped"
    UNDECIDED = "undecided"


_VERDICTS = {
    None: Verdict.CLOSER,
    Reason.SMALL: Verdict.NO_CLEAR_DIFFERENCE,
    Reason.FEW_DAYS: Verdict.FEW_DAYS,
    Reason.NOT_LASTING: Verdict.NOT_LASTING,
    Reason.PLAN_CLOSER: Verdict.PLAN_CLOSER,
    Reason.STOPPED: Verdict.STOPPED,
}
_NOTHING_TO_SHOW = {Reason.DELETED, Reason.TWO_ORIGINS, Reason.NO_PLAN, Reason.CLOCK}


@dataclass(frozen=True, slots=True)
class Period:
    months: tuple[Month, ...]
    counted: tuple[Hour, ...]
    errors: Errors
    reason: Reason | None
    # Of the whole record: each mail also shows the longest period.
    deleted: tuple[date, ...] = ()

    @property
    def first(self) -> date:
        return self.months[0].first

    @property
    def last(self) -> date:
        return self.months[-1].first

    @property
    def span(self) -> tuple[date, date]:
        return self.first, self.last

    @property
    def origin(self) -> Origin:
        return self.months[-1].origin

    @property
    def begins_metered(self) -> bool:
        """A record with no month of enough output spans more months than it covers."""
        return _metered_days(self.months[0]) >= DAYS_A_MONTH

    @property
    def clock_doubted(self) -> bool:
        return any(hour.unusable == LeftOut.CLOCK for hour in self.hours)

    @property
    def comparable(self) -> bool:
        """Whether its figures may be shown at all, whoever leads."""
        return bool(self.counted) and self.reason not in _NOTHING_TO_SHOW and not self.clock_doubted

    @property
    def hours(self) -> tuple[Hour, ...]:
        return tuple(hour for month in self.months for hour in month.hours)

    @property
    def days(self) -> int:
        return len({hour.day for hour in self.hours})

    @property
    def counted_days(self) -> int:
        return len({hour.day for hour in self.counted})

    @property
    def stops(self) -> tuple[PowerOut, ...]:
        """One for each counted hour in which the plant was stopped or limited."""
        outs = (hour.power_out for hour in self.counted)
        return tuple(out for out in outs if out is not None and out.is_stop)

    @property
    def later_outages(self) -> tuple[date, ...]:
        return tuple(day for month in self.months for day in month.later_outages)

    @property
    def mean_plan_error(self) -> Decimal:
        return self.errors.plan / len(self.counted)

    @property
    def mean_error(self) -> Decimal:
        return self.errors.ours / len(self.counted)

    @property
    def verdict(self) -> Verdict:
        return _VERDICTS.get(self.reason, Verdict.UNDECIDED)

    @property
    def percent(self) -> int:
        """How much less error the closer side has, in whole percent and never rounded up."""
        larger = max(self.errors.plan, self.errors.ours)
        return int(100 * abs(self.errors.lead) / larger) if larger else 0

    @property
    def largest_gap(self) -> tuple[LeftOut, int]:
        """What is missing most, and on how many days; only for a period with hours left out."""
        days: defaultdict[LeftOut, set[date]] = defaultdict(set)
        for hour in self.hours:
            if (left_out := hour.left_out) is not None:
                days[left_out].add(hour.day)
        cause = max(days, key=lambda cause: len(days[cause]))
        return cause, len(days[cause])

    def may_be_sent(self, *, to_a_user: bool) -> bool:
        """A firm that uses the product gets its report in bad months too, with the verdict."""
        return self.comparable if to_a_user else self.reason is None


@dataclass(frozen=True, slots=True)
class Figures:
    month: Period
    quarter: Period
    # The second row of every mail, so a chosen month never stands alone.
    longest: Period

    @property
    def offered(self) -> tuple[Period, Period, Period]:
        return self.month, self.quarter, self.longest


def compare(months: Sequence[Month]) -> Figures:
    """`months` follow each other and end with the last closed one. A day we deleted closes every
    period: what is left of the record would look better than the record was."""
    deleted = tuple(day for month in months for day in month.deleted)
    end = next((i for i in range(len(months), 0, -1) if months[i - 1].usable), len(months))
    window = tuple(months[:end])
    quarter = window[-MONTHS_OF_A_QUARTER:]
    lasting = _errors(_counted(window)).lead > 0 and _errors(_counted(quarter)).lead > 0
    return Figures(
        month=_period(window[-1:], deleted, lasting=lasting),
        quarter=_period(quarter, deleted, lasting=lasting),
        longest=_period(_longest(_since_it_was_metered(window)), deleted, lasting=lasting),
    )


def _metered_days(month: Month) -> int:
    return len({hour.day for hour in month.hours if hour.production is not None})


def _counted_days(month: Month) -> int:
    return len({hour.day for hour in _counted((month,))})


def _since_it_was_metered(window: tuple[Month, ...]) -> tuple[Month, ...]:
    """From the first month with enough output; a later month stays, good or bad."""
    for index, month in enumerate(window):
        if _metered_days(month) >= DAYS_A_MONTH:
            return window[index:]
    return window


def _longest(window: tuple[Month, ...]) -> tuple[Month, ...]:
    issued = tuple(m for m in window if m.origin == Origin.ISSUED and m.usable)
    recalculated = tuple(m for m in window if m.origin == Origin.RECALCULATED)
    if len(issued) >= MONTHS_OF_A_QUARTER or not _counted(recalculated):
        return issued or recalculated
    return recalculated


def _counted(months: Sequence[Month]) -> tuple[Hour, ...]:
    return tuple(hour for month in months for hour in month.hours if hour.errors is not None)


def _errors(hours: Sequence[Hour]) -> Errors:
    return sum((hour.errors for hour in hours if hour.errors is not None), Errors())


def _period(months: tuple[Month, ...], deleted: tuple[date, ...], *, lasting: bool) -> Period:
    counted = _counted(months)
    errors = _errors(counted)
    reason = Reason.DELETED if deleted else _reason(months, counted, errors, lasting=lasting)
    return Period(months, counted, errors, reason, deleted)


def _reason(
    months: tuple[Month, ...], counted: tuple[Hour, ...], errors: Errors, *, lasting: bool
) -> Reason | None:
    hours = [hour for month in months for hour in month.hours]
    if len({month.origin for month in months}) > 1 or not months[-1].usable:
        return Reason.TWO_ORIGINS
    if all(hour.plan is None for hour in hours):
        return Reason.NO_PLAN
    if any(_metered_days(month) < DAYS_A_MONTH for month in months):
        return Reason.MISSING
    if any(hour.unusable == LeftOut.CLOCK for hour in hours):
        return Reason.CLOCK
    if any(_counted_days(month) < DAYS_A_MONTH for month in months) or len(
        counted
    ) < _COUNTED_SHARE * len(hours):
        return Reason.MISSING
    if sum(hour.stopped for hour in counted) > _STOPPED_SHARE * len(counted):
        return Reason.STOPPED
    if errors.clearly_the_plans:
        return Reason.PLAN_CLOSER
    if not errors.clearly_ours:
        return Reason.SMALL
    if _without_best_days(months, counted).lead <= 0:
        return Reason.FEW_DAYS
    return None if lasting else Reason.NOT_LASTING


def _without_best_days(months: tuple[Month, ...], counted: tuple[Hour, ...]) -> Errors:
    by_day: defaultdict[date, Errors] = defaultdict(Errors)
    for hour in counted:
        by_day[hour.day] += hour.errors or Errors()
    if len(months) > MONTHS_OF_A_QUARTER:
        best = len({hour.day for month in months for hour in month.hours}) // 10
    else:
        best = BEST_DAYS_A_MONTH * len(months)
    ranked = sorted(by_day.values(), key=lambda errors: errors.lead, reverse=True)
    return sum(ranked[best:], Errors())
