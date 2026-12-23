import math
from collections.abc import Mapping
from datetime import UTC, date, datetime, timedelta
from typing import Any

HOUR = timedelta(hours=1)
DAY = date(2026, 12, 8)
FIRST_HOUR = datetime(2026, 12, 8, 5, tzinfo=UTC)
HOURS = tuple(FIRST_HOUR + index * HOUR for index in range(3))
VARIANTS = (
    "settlement_all_hours",
    "settlement_without_outages",
    "provisional_all_hours",
    "provisional_without_outages",
)


def by_hour(*values: float) -> dict[datetime, float]:
    return dict(zip(HOURS, values, strict=False))


def evidence(
    day: date = DAY,
    *,
    issued: bool = True,
    hours: tuple[datetime, ...] = HOURS,
    outages: frozenset[datetime] = frozenset(),
    forecast: Mapping[datetime, float] | None = None,
    provisional: Mapping[datetime, float] | None = None,
    settlement: Mapping[datetime, float] | None = None,
    plan: Mapping[datetime, float] | None = None,
) -> Any:
    from pyracast.method_forecasts.as_issued_scores import CountedIssue, DayEvidence

    issued_at = datetime.combine(day - timedelta(days=1), datetime.min.time(), UTC) + 5 * HOUR
    return DayEvidence(
        day=day,
        issue=CountedIssue(id=7, slot_at=issued_at, issued_at=issued_at) if issued else None,
        scored_hours=hours,
        outage_hours={"settlement": outages, "provisional": outages},
        forecast=(forecast if forecast is not None else {}) if issued else {},
        provisional=provisional if provisional is not None else {},
        settlement=settlement if settlement is not None else {},
        plan=plan,
    )


def one_hour(day: date) -> datetime:
    return datetime.combine(day, datetime.min.time(), UTC) + 9 * HOUR


def single(
    day: date,
    *,
    forecast: float | None = None,
    settlement: float | None = None,
    provisional: float | None = None,
    plan: float | None = None,
    outage: bool = False,
) -> Any:
    hour = one_hour(day)
    return evidence(
        day,
        issued=forecast is not None,
        hours=(hour,),
        outages=frozenset({hour}) if outage else frozenset(),
        forecast={hour: forecast} if forecast is not None else {},
        settlement={hour: settlement} if settlement is not None else {},
        provisional={hour: provisional} if provisional is not None else {},
        plan={hour: plan} if plan is not None else None,
    )


def test_a_day_sums_each_series_over_the_scored_hours_and_rounds_once() -> None:
    from pyracast.method_forecasts.as_issued_scores import energy_over, score_day

    day = score_day(
        evidence(
            forecast=by_hour(1.111, 2.222, 3.333),
            settlement=by_hour(2, 2, 2),
            provisional=by_hour(3, 3, 3),
            plan=by_hour(2.5, 2.5, 2.5),
        )
    )

    settled = day.variants["settlement_all_hours"]
    assert settled.hours == 3
    assert settled.forecast_mwh == 6.67
    assert settled.meter_mwh == 6.0
    assert settled.plan_mwh == 7.5
    assert settled.forecast_error_mwh == 0.67
    assert settled.forecast_absolute_error_mwh == 0.67
    assert settled.plan_error_mwh == 1.5
    assert settled.plan_absolute_error_mwh == 1.5
    assert settled.missing == ()
    provisional = day.variants["provisional_all_hours"]
    assert provisional.forecast_error_mwh == -2.33
    assert provisional.forecast_absolute_error_mwh == 2.33
    assert provisional.plan_error_mwh == -1.5
    assert energy_over((), by_hour(1, 2, 3)) is None


def test_a_meter_missing_one_scored_hour_has_no_energy_never_a_partial_sum() -> None:
    from pyracast.method_forecasts.as_issued_scores import score_day

    day = score_day(
        evidence(
            forecast=by_hour(1, 1, 1),
            settlement=by_hour(1, 1),
            provisional=by_hour(1, 1, 1),
            plan=by_hour(1, 1, 1),
        )
    )

    settled = day.variants["settlement_all_hours"]
    assert settled.meter_mwh is None
    assert settled.forecast_error_mwh is None
    assert settled.forecast_absolute_error_mwh is None
    assert settled.plan_error_mwh is None
    assert settled.forecast_mwh == 3.0
    assert settled.missing == ("meter",)
    assert day.variants["provisional_all_hours"].missing == ()


def test_an_outage_hour_leaves_forecast_meter_and_plan_alike() -> None:
    from pyracast.method_forecasts.as_issued_scores import score_day

    day = score_day(
        evidence(
            outages=frozenset({HOURS[1]}),
            forecast=by_hour(1.111, 2.222, 3.333),
            settlement=by_hour(2, 5, 2),
            provisional=by_hour(3, 3, 3),
            plan=by_hour(1, 10, 1),
        )
    )

    whole = day.variants["settlement_all_hours"]
    screened = day.variants["settlement_without_outages"]
    assert (whole.hours, whole.forecast_mwh, whole.meter_mwh, whole.plan_mwh) == (
        3,
        6.67,
        9.0,
        12.0,
    )
    assert (screened.hours, screened.forecast_mwh, screened.meter_mwh, screened.plan_mwh) == (
        2,
        4.44,
        4.0,
        2.0,
    )
    assert screened.forecast_error_mwh == 0.44
    assert screened.plan_error_mwh == -2.0


def test_a_day_under_outages_in_every_hour_lacks_no_data_and_is_not_scored() -> None:
    from pyracast.method_forecasts.as_issued_scores import score_day

    day = score_day(
        evidence(
            outages=frozenset(HOURS),
            forecast=by_hour(1, 1, 1),
            settlement=by_hour(1, 1, 1),
            provisional=by_hour(1, 1, 1),
            plan=by_hour(1, 1, 1),
        )
    )

    for key in ("settlement_without_outages", "provisional_without_outages"):
        variant = day.variants[key]
        assert variant.hours == 0
        assert variant.missing == ()
        assert (
            variant.forecast_mwh,
            variant.meter_mwh,
            variant.plan_mwh,
            variant.forecast_error_mwh,
            variant.forecast_absolute_error_mwh,
            variant.plan_error_mwh,
            variant.plan_absolute_error_mwh,
        ) == (None,) * 7
    for key in ("settlement_all_hours", "provisional_all_hours"):
        assert day.variants[key].hours == 3
        assert day.variants[key].forecast_error_mwh == 0.0


def test_a_day_without_a_plan_still_scores_the_forecast() -> None:
    from pyracast.method_forecasts.as_issued_scores import score_day

    day = score_day(
        evidence(
            forecast=by_hour(1, 1, 1), settlement=by_hour(1, 1, 1), provisional=by_hour(1, 1, 1)
        )
    )

    for key in VARIANTS:
        variant = day.variants[key]
        assert variant.missing == ("plan",)
        assert variant.plan_mwh is None
        assert variant.plan_error_mwh is None
        assert variant.forecast_error_mwh == 0.0


def test_a_missed_day_lacks_the_forecast_in_every_variant() -> None:
    from pyracast.method_forecasts.as_issued_scores import score_day

    day = score_day(
        evidence(
            issued=False,
            settlement=by_hour(1, 1, 1),
            provisional=by_hour(1, 1, 1),
            plan=by_hour(1, 1, 1),
        )
    )

    assert day.issue is None
    for key in VARIANTS:
        assert day.variants[key].missing == ("forecast",)
        assert day.variants[key].meter_mwh == 3.0
        assert day.variants[key].plan_mwh == 3.0


def span(*days: Any) -> Any:
    from pyracast.method_forecasts.as_issued_scores import span_report

    return span_report(
        plant_id=12,
        decision_rule="12:00 Europe/Istanbul on the day before",
        plan_source="epias_first_kgup",
        read_at=datetime(2026, 12, 11, 9, tzinfo=UTC),
        evidence=days,
    )


def test_the_summary_scores_each_sample_on_its_own_days_with_percents_of_the_metered_sum() -> None:
    complete = single(date(2026, 12, 8), forecast=2.01, settlement=2.0, plan=1.9)
    without_plan = single(date(2026, 12, 9), forecast=2.0, settlement=2.0)
    missed = single(date(2026, 12, 10), settlement=2.0, plan=2.1)

    report = span(complete, without_plan, missed)

    summary = report.summary["settlement_all_hours"]
    assert summary.scored.days == 2
    assert summary.scored.mean_metered_mwh == 2.0
    assert summary.scored.forecast.daily_mae_mwh == 0.01
    assert summary.scored.forecast.daily_bias_mwh == 0.01
    assert summary.scored.forecast.daily_mae_percent == 0.3
    assert summary.scored.forecast.daily_bias_percent == 0.3
    assert summary.scored.plan is None
    assert summary.paired.days == 1
    assert summary.paired.mean_metered_mwh == 2.0
    assert summary.paired.forecast.daily_mae_mwh == 0.01
    assert summary.paired.forecast.daily_mae_percent == 0.5
    assert summary.paired.plan is not None
    assert summary.paired.plan.daily_mae_mwh == 0.1
    assert summary.paired.plan.daily_bias_mwh == -0.1
    assert summary.paired.plan.daily_mae_percent == 5.0
    assert summary.paired.plan.daily_bias_percent == -5.0
    assert summary.days_without_meter == 0
    assert summary.days_without_hours == 0
    assert report.missed_days == (date(2026, 12, 10),)
    assert report.missed_count == 1
    assert report.days_in_span == 3
    assert [day.day for day in report.days] == [
        date(2026, 12, 8),
        date(2026, 12, 9),
        date(2026, 12, 10),
    ]
    assert (report.first_day, report.last_day) == (date(2026, 12, 8), date(2026, 12, 10))


def test_a_span_without_a_meter_gives_no_mean_and_no_percent() -> None:
    report = span(
        single(date(2026, 12, 8), forecast=2.0, settlement=2.0, plan=2.0),
        single(date(2026, 12, 9), forecast=2.0, settlement=2.0),
    )

    summary = report.summary["provisional_all_hours"]
    assert summary.scored.days == 0
    assert summary.scored.mean_metered_mwh is None
    assert summary.scored.forecast.daily_mae_mwh is None
    assert summary.scored.forecast.daily_bias_mwh is None
    assert summary.scored.forecast.daily_mae_percent is None
    assert summary.scored.forecast.daily_bias_percent is None
    assert summary.paired.days == 0
    assert summary.paired.plan is not None
    assert summary.paired.plan.daily_mae_mwh is None
    assert summary.paired.plan.daily_mae_percent is None
    assert summary.days_without_meter == 2


def test_metered_days_summing_to_zero_keep_their_energies_and_give_no_percent() -> None:
    report = span(
        single(date(2026, 12, 8), forecast=0.5, settlement=0.0),
        single(date(2026, 12, 9), forecast=0.25, settlement=0.0),
    )

    summary = report.summary["settlement_all_hours"]
    assert summary.scored.days == 2
    assert summary.scored.mean_metered_mwh == 0.0
    assert summary.scored.forecast.daily_mae_mwh == 0.38
    assert summary.scored.forecast.daily_bias_mwh == 0.38
    assert summary.scored.forecast.daily_mae_percent is None
    assert summary.scored.forecast.daily_bias_percent is None


def test_a_mean_that_rounds_to_zero_is_positive_zero() -> None:
    from pyracast.plants.compared_hours import rounded_mean

    zero = rounded_mean([-0.001])

    assert zero == 0.0
    assert zero is not None
    assert math.copysign(1, zero) == 1


def test_a_bias_that_rounds_to_zero_is_positive_zero() -> None:
    report = span(
        single(date(2026, 12, 8), forecast=1.99, settlement=2.0),
        single(date(2026, 12, 9), forecast=2.0, settlement=2.0),
        single(date(2026, 12, 10), forecast=2.0, settlement=2.0),
    )

    bias = report.summary["settlement_all_hours"].scored.forecast.daily_bias_mwh
    assert bias == 0.0
    assert bias is not None
    assert math.copysign(1, bias) == 1
    percent = report.summary["settlement_all_hours"].scored.forecast.daily_bias_percent
    assert percent == -0.2


def test_a_day_under_outages_counts_as_without_hours_not_as_without_meter() -> None:
    report = span(
        single(date(2026, 12, 8), forecast=2.0, settlement=2.0, provisional=2.0, outage=True),
        single(date(2026, 12, 9), forecast=2.0, settlement=2.0, provisional=2.0),
    )

    screened = report.summary["settlement_without_outages"]
    assert screened.days_without_hours == 1
    assert screened.days_without_meter == 0
    assert screened.scored.days == 1
    whole = report.summary["settlement_all_hours"]
    assert whole.days_without_hours == 0
    assert whole.scored.days == 2


def test_the_decision_time_is_noon_in_istanbul_on_the_day_before() -> None:
    from pyracast.method_forecasts.as_issued_reads import day_ahead_decision_cutoff

    assert day_ahead_decision_cutoff(date(2026, 12, 8)) == datetime(2026, 12, 7, 9, tzinfo=UTC)


EXPECTED_TEXT = "\n".join(
    (
        "Day-ahead accuracy as issued · plant 12 · 2026-12-01 to 2026-12-03",
        "Decision time: 12:00 Europe/Istanbul on the day before · plan: First KGÜP · read at "
        "2026-12-04T09:00:00+00:00",
        "Missed days (1): 2026-12-02",
        "",
        "Settlement meter, all daylight hours",
        "day         hours issue  issued (UTC)      forecast  meter    error   |error|  plan "
        "   plan error",
        "2026-12-01  1     277    2026-11-30 05:45  5.00      4.00     +1.00   1.00     4.50 "
        "   +0.50",
        "2026-12-02  1     -      -                 missing   3.00     -       -        missing -",
        "2026-12-03  1     280    2026-12-02 06:10  0.50      missing  -       -        missing -",
        "Forecast: 1 day, daily MAE 1.00 MWh (25.0 %), daily bias +1.00 MWh (25.0 %), mean "
        "metered day 4.00 MWh",
        "Forecast and plan on the same 1 day: forecast daily MAE 1.00 MWh (25.0 %), daily "
        "bias +1.00 MWh (25.0 %); plan daily MAE 0.50 MWh (12.5 %), daily bias +0.50 MWh "
        "(12.5 %); mean metered day 4.00 MWh",
        "Days without this meter: 1 · days with no hour to score: 0",
        "",
        "Settlement meter, daylight hours without outages",
        "day         hours issue  issued (UTC)      forecast  meter    error   |error|  plan "
        "   plan error",
        "2026-12-01  0     277    2026-11-30 05:45  -         -        -       -        -       -",
        "2026-12-02  1     -      -                 missing   3.00     -       -        missing -",
        "2026-12-03  1     280    2026-12-02 06:10  0.50      missing  -       -        missing -",
        "Forecast: no day with the forecast and this meter.",
        "Forecast and plan: no day with the forecast, the plan and this meter.",
        "Days without this meter: 1 · days with no hour to score: 1",
        "Hours left out: 1 outage",
        "",
        "Provisional meter, all daylight hours",
        "day         hours issue  issued (UTC)      forecast  meter    error   |error|  plan "
        "   plan error",
        "2026-12-01  1     277    2026-11-30 05:45  5.00      missing  -       -        4.50    -",
        "2026-12-02  1     -      -                 missing   missing  -       -        missing -",
        "2026-12-03  1     280    2026-12-02 06:10  0.50      0.00     +0.50   0.50     missing -",
        "Forecast: 1 day, daily MAE 0.50 MWh (-), daily bias +0.50 MWh (-), mean metered day "
        "0.00 MWh",
        "Forecast and plan: no day with the forecast, the plan and this meter.",
        "Days without this meter: 2 · days with no hour to score: 0",
        "",
        "Provisional meter, daylight hours without outages",
        "day         hours issue  issued (UTC)      forecast  meter    error   |error|  plan "
        "   plan error",
        "2026-12-01  0     277    2026-11-30 05:45  -         -        -       -        -       -",
        "2026-12-02  1     -      -                 missing   missing  -       -        missing -",
        "2026-12-03  1     280    2026-12-02 06:10  0.50      0.00     +0.50   0.50     missing -",
        "Forecast: 1 day, daily MAE 0.50 MWh (-), daily bias +0.50 MWh (-), mean metered day "
        "0.00 MWh",
        "Forecast and plan: no day with the forecast, the plan and this meter.",
        "Days without this meter: 1 · days with no hour to score: 1",
        "Hours left out: 1 outage",
    )
)


def test_the_text_report_shows_missing_series_and_inapplicable_values_apart() -> None:
    from pyracast.method_forecasts.as_issued_scores import (
        CountedIssue,
        DayEvidence,
        report_text,
        span_report,
    )

    first, second, third = (one_hour(date(2026, 12, day)) for day in (1, 2, 3))
    days = (
        DayEvidence(
            day=date(2026, 12, 1),
            issue=CountedIssue(
                id=277,
                slot_at=datetime(2026, 11, 30, 5, 45, tzinfo=UTC),
                issued_at=datetime(2026, 11, 30, 5, 45, tzinfo=UTC),
            ),
            scored_hours=(first,),
            outage_hours={"settlement": frozenset({first}), "provisional": frozenset({first})},
            forecast={first: 5.0},
            provisional={},
            settlement={first: 4.0},
            plan={first: 4.5},
        ),
        DayEvidence(
            day=date(2026, 12, 2),
            issue=None,
            scored_hours=(second,),
            outage_hours={"settlement": frozenset(), "provisional": frozenset()},
            forecast={},
            provisional={},
            settlement={second: 3.0},
            plan=None,
        ),
        DayEvidence(
            day=date(2026, 12, 3),
            issue=CountedIssue(
                id=280,
                slot_at=datetime(2026, 12, 2, 6, tzinfo=UTC),
                issued_at=datetime(2026, 12, 2, 6, 10, tzinfo=UTC),
            ),
            scored_hours=(third,),
            outage_hours={"settlement": frozenset(), "provisional": frozenset()},
            forecast={third: 0.5},
            provisional={third: 0.0},
            settlement={},
            plan=None,
        ),
    )
    report = span_report(
        plant_id=12,
        decision_rule="12:00 Europe/Istanbul on the day before",
        plan_source="epias_first_kgup",
        read_at=datetime(2026, 12, 4, 9, tzinfo=UTC),
        evidence=days,
    )

    assert report_text(report) == EXPECTED_TEXT
