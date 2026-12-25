from collections.abc import Collection, Mapping
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

import pytest

from pyracast.local_time import local_day_bounds
from pyracast.method_forecasts.as_issued_scores import DayEvidence, score_day
from pyracast.method_forecasts.replay_hours import (
    Group,
    HourlyComparison,
    HourlyFigures,
    HourlyReport,
    ReplayedHours,
    hourly_report,
    pair_hours,
)
from pyracast.method_forecasts.replay_scores import pair_day

DAY = date(2026, 11, 10)
HOUR = timedelta(hours=1)
WHOLE = "settlement_all_hours"
SCREENED = "settlement_without_outages"
EIGHT = Decimal("8")
ZEROS = HourlyFigures(0.0, 0.0, 0.0)


def hours_from(values: Collection[float | None], start: datetime) -> dict[datetime, float]:
    return {start + index * HOUR: value for index, value in enumerate(values) if value is not None}


def evidence(
    forecast: Collection[float | None],
    meter: Collection[float | None],
    *,
    day: date = DAY,
    start: datetime | None = None,
    outage: Collection[int] = (),
) -> DayEvidence:
    first_hour = start or datetime(day.year, day.month, day.day, 6, tzinfo=UTC)
    hours = tuple(hours_from([0.0] * len(meter), first_hour))
    stopped = frozenset(hours[index] for index in outage)
    metered = hours_from(meter, first_hour)
    return DayEvidence(
        day=day,
        issue=None,
        scored_hours=hours,
        outage_hours={"settlement": stopped, "provisional": stopped},
        forecast=hours_from(forecast, first_hour),
        provisional=metered,
        settlement=metered,
        plan=None,
    )


def replayed(a: DayEvidence, b: DayEvidence, kind: Group = "recorded") -> ReplayedHours:
    return ReplayedHours(a.day, kind, pair_hours(a, b, EIGHT))


def report(*days: ReplayedHours) -> HourlyReport:
    return hourly_report(days, EIGHT)


def day_figures(a: DayEvidence, b: DayEvidence) -> Mapping[str, HourlyComparison]:
    (day,) = report(replayed(a, b)).days
    assert day.variants is not None
    return day.variants


def test_opposite_misses_cancel_over_the_day_but_not_over_its_hours() -> None:
    meter = (10.0, 10.0)
    a, b = evidence((10.0, 10.0), meter), evidence((12.0, 8.0), meter)

    daily = pair_day(score_day(a), score_day(b))[WHOLE]
    hourly = day_figures(a, b)[WHOLE]

    assert daily is not None
    assert daily.absolute_error_change_mwh == 0
    assert hourly == HourlyComparison(
        paired_hours=2,
        missing_hours=0,
        a=ZEROS,
        b=HourlyFigures(2.0, 0.0, 2.4),
        b_less_a=HourlyFigures(2.0, 0.0, 2.4),
    )


def test_the_tolerance_is_a_share_of_each_versions_own_forecast() -> None:
    a, b = evidence((10.0,), (9.2,)), evidence((0.0,), (9.2,))

    hourly = day_figures(a, b)[WHOLE]

    assert hourly.a == HourlyFigures(0.8, 0.8, 0.0)
    assert hourly.b == HourlyFigures(9.2, -9.2, 9.2)
    assert hourly.b_less_a == HourlyFigures(8.4, -10.0, 9.2)


@pytest.mark.parametrize("absent", [None, float("nan"), float("inf")])
def test_an_hour_without_a_finite_meter_or_forecast_is_missing_and_the_others_count(
    absent: float | None,
) -> None:
    whole = (5.0, 5.0, 5.0)
    a = evidence((6.0, 6.0, 6.0), (5.0, absent, 5.0))
    b = evidence((absent, 7.0, 7.0), (5.0, absent, 5.0))

    hourly = day_figures(a, b)[WHOLE]

    assert (hourly.paired_hours, hourly.missing_hours) == (1, 2)
    assert hourly.a == HourlyFigures(1.0, 1.0, 0.52)
    assert hourly.b == HourlyFigures(2.0, 2.0, 1.44)
    swapped = day_figures(evidence((absent, 6.0, 6.0), whole), evidence(whole, whole))[WHOLE]
    assert (swapped.paired_hours, swapped.missing_hours) == (2, 1)


def test_an_outage_over_part_of_a_day_leaves_only_its_hours_out_of_the_screened_variant() -> None:
    meter = (0.0, 5.0)
    a, b = (
        evidence((4.0, 5.0), meter, outage=(0,)),
        evidence((2.0, 6.0), meter, outage=(0,)),
    )

    figures = day_figures(a, b)

    assert figures[WHOLE].paired_hours == 2
    assert figures[WHOLE].a == HourlyFigures(2.0, 2.0, 3.68)
    assert (figures[SCREENED].paired_hours, figures[SCREENED].missing_hours) == (1, 0)
    assert figures[SCREENED].a == ZEROS
    assert figures[SCREENED].b == HourlyFigures(1.0, 1.0, 0.52)


@pytest.mark.parametrize(
    ("day", "count"), [(date(2026, 3, 29), 23), (date(2026, 10, 25), 25)], ids=["short", "long"]
)
def test_every_hour_of_a_clock_change_day_counts_once(day: date, count: int) -> None:
    start, end = local_day_bounds(day, "Europe/Berlin")
    assert (end - start) // HOUR == count
    meter = (1.0,) * count

    hourly = day_figures(
        evidence((2.0,) * count, meter, day=day, start=start),
        evidence((1.0,) * count, meter, day=day, start=start),
    )[WHOLE]

    assert (hourly.paired_hours, hourly.missing_hours) == (count, 0)
    assert hourly.a == HourlyFigures(1.0, 1.0, round(0.84 * count, 4))
    assert hourly.b == ZEROS


def test_equal_versions_differ_by_exact_zeros() -> None:
    same = evidence((0.1, 0.2, 0.7), (0.3, 0.3, 0.3))

    hourly = day_figures(same, same)[WHOLE]

    assert hourly.a == hourly.b
    assert hourly.b_less_a == ZEROS


def test_a_group_averages_over_its_hours_not_over_its_days() -> None:
    next_day = DAY + timedelta(days=1)
    three_hours = replayed(evidence((1.0,) * 3, (1.0,) * 3), evidence((2.0,) * 3, (1.0,) * 3))
    one_hour = replayed(
        evidence((5.0,), (1.0,), day=next_day), evidence((1.0,), (1.0,), day=next_day)
    )

    total = report(three_hours, one_hour).summary["recorded"].variants[WHOLE]

    assert total.paired_hours == 4
    assert total.a == HourlyFigures(1.0, 1.0, 3.6)
    assert total.b == HourlyFigures(0.75, 0.75, 2.52)
    assert total.b_less_a == HourlyFigures(-0.25, -0.25, -1.08)


def test_a_group_sums_its_days_before_rounding() -> None:
    small = pair_hours(evidence((1.00003,), (1.0,)), evidence((1.0,), (1.0,)), Decimal(0))
    days = [ReplayedHours(DAY + timedelta(days=offset), "recorded", small) for offset in (0, 1)]

    hourly = hourly_report(days, Decimal(0))

    assert hourly.days[0].variants is not None
    assert hourly.days[0].variants[WHOLE].a == ZEROS
    total = hourly.summary["recorded"].variants[WHOLE].a
    assert total is not None
    assert total.beyond_tolerance_mwh == 0.0001


def test_stand_ins_alone_leave_the_recorded_group_without_a_number() -> None:
    stand_in = replayed(evidence((2.0,), (1.0,)), evidence((1.0,), (1.0,)), "stand_in")

    summary = report(stand_in).summary

    assert summary["stand_in"].variants[WHOLE].paired_hours == 1
    assert summary["recorded"].variants[WHOLE] == HourlyComparison(0, 0, None, None, None)
    assert summary["recorded"].unpaired_days == ()


def test_a_day_that_may_not_be_compared_is_named_and_adds_no_hour() -> None:
    unmetered = replayed(evidence((2.0,), (None,)), evidence((1.0,), (None,)))
    mismatched = ReplayedHours(DAY + timedelta(days=1), "recorded", None)

    hourly = report(unmetered, mismatched)

    assert hourly.days[1].variants is None
    assert hourly.summary["recorded"].unpaired_days == (mismatched.day,)
    assert hourly.summary["recorded"].variants[WHOLE] == HourlyComparison(0, 1, None, None, None)
# Run once beside this change.
