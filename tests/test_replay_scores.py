from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import TYPE_CHECKING, Literal

from pyracast.method_forecasts.as_issued_scores import VARIANTS, DayScore, Series, VariantScore

if TYPE_CHECKING:
    from pyracast.method_forecasts.replay_scores import DayReplay

FIRST = date(2026, 11, 10)
READ_AT = datetime(2026, 12, 2, 10, tzinfo=UTC)
WHOLE = "settlement_all_hours"
SCREENED = "settlement_without_outages"


def variant(forecast: float | None, meter: float | None, plan: float | None) -> VariantScore:
    error = None if forecast is None or meter is None else forecast - meter
    plan_error = None if plan is None or meter is None else plan - meter
    series: tuple[tuple[Series, float | None], ...] = (
        ("forecast", forecast),
        ("meter", meter),
        ("plan", plan),
    )
    missing = tuple(name for name, value in series if value is None)
    return VariantScore(
        10,
        forecast,
        meter,
        plan,
        error,
        None if error is None else abs(error),
        plan_error,
        None if plan_error is None else abs(plan_error),
        missing,
    )


def score(
    day: date,
    forecast: float | None,
    meter: float | None,
    plan: float | None = None,
    *,
    all_outage: bool = False,
) -> DayScore:
    empty = VariantScore(0, None, None, None, None, None, None, None, ())
    return DayScore(
        day,
        None,
        {
            item.key: empty
            if all_outage and item.without_outages
            else variant(forecast, meter, plan)
            for item in VARIANTS
        },
    )


def replayed(
    offset: int,
    a: tuple[float | None, ...],
    b: tuple[float | None, ...] | None,
    kind: Literal["recorded", "stand_in"] = "recorded",
    *,
    all_outage: bool = False,
    b_status: str = "issued",
) -> DayReplay:
    from pyracast.method_forecasts.replay_scores import (
        ArmDay,
        DayInputs,
        DayReplay,
        pair_day,
        unpaired,
    )

    day = FIRST + timedelta(days=offset)
    a_score = score(day, *a, all_outage=all_outage)
    b_score = None if b is None else score(day, *b, all_outage=all_outage)
    slot = datetime.combine(day - timedelta(days=1), datetime.min.time(), UTC)
    return DayReplay(
        day,
        DayInputs(
            kind,
            None if kind == "recorded" else "missed",
            offset if kind == "recorded" else None,
            slot,
            READ_AT,
            None,
            "receipt_time",
            {},
        ),
        ArmDay("issued", None, None, 1, slot, slot, a_score),
        ArmDay(b_status, None, None, 1, slot, slot, b_score),
        unpaired() if b_score is None else pair_day(a_score, b_score),
    )


def test_a_pair_is_b_minus_a_per_variant_and_absent_without_both_errors() -> None:
    from pyracast.method_forecasts.replay_scores import PairedScore, pair_day

    a = score(FIRST, 100.0, 80.0)
    b = score(FIRST, 70.0, 80.0)

    assert pair_day(a, b)[WHOLE] == PairedScore(-10.0, -30.0)
    assert pair_day(b, a)[WHOLE] == PairedScore(10.0, 30.0)
    assert all(value is None for value in pair_day(a, score(FIRST, None, 80.0)).values())
    screened = pair_day(score(FIRST, 100.0, 80.0, all_outage=True), score(FIRST, 90.0, 80.0))
    assert screened[WHOLE] == PairedScore(-10.0, -10.0)
    assert screened[SCREENED] is None


def comparison_days() -> list[DayReplay]:
    return [
        replayed(0, (100.0, 80.0, 85.0), (90.0, 80.0, 85.0)),
        replayed(1, (50.0, 80.0, 120.0), (70.0, 80.0, 120.0)),
        replayed(2, (200.0, 80.0, None), (150.0, 80.0, None)),
        replayed(3, (60.0, 80.0, 80.0), None, b_status="too_few_members"),
        replayed(4, (30.0, 0.0), (10.0, 0.0), "stand_in", all_outage=True),
    ]


def test_a_group_summarises_both_arms_and_the_plan_on_the_same_paired_days() -> None:
    from pyracast.method_forecasts.replay_scores import compare_group

    recorded = compare_group(comparison_days()[:4])[WHOLE]

    assert (recorded.paired_days, recorded.unpaired_days) == (3, 1)
    assert recorded.a.scored.days == recorded.b.scored.days == 3
    assert recorded.a.scored.forecast.daily_mae_mwh == 56.67
    assert recorded.a.scored.forecast.daily_bias_mwh == 36.67
    assert recorded.a.scored.forecast.daily_mae_percent == 70.8
    assert recorded.b.scored.forecast.daily_mae_mwh == 30.0
    assert recorded.b.scored.forecast.daily_bias_mwh == 23.33
    assert recorded.a.paired.days == recorded.b.paired.days == 2
    assert recorded.a.paired.forecast.daily_mae_mwh == 25.0
    assert recorded.b.paired.forecast.daily_mae_mwh == 10.0
    assert recorded.a.paired.plan is not None
    assert recorded.a.paired.plan.daily_mae_mwh == 22.5
    assert recorded.absolute_error_change_sum_mwh == -80.0
    assert (recorded.b_closer, recorded.a_closer, recorded.equal) == (3, 0, 0)


def test_groups_are_summarised_apart_and_a_variant_without_hours_pairs_no_day() -> None:
    from pyracast.method_forecasts.replay_scores import compare_groups

    summary = compare_groups(comparison_days())

    assert summary.keys() == {"recorded", "stand_in"}
    stand_in = summary["stand_in"]
    assert (stand_in[WHOLE].paired_days, stand_in[WHOLE].unpaired_days) == (1, 0)
    assert stand_in[WHOLE].a.scored.forecast.daily_mae_percent is None
    assert (stand_in[SCREENED].paired_days, stand_in[SCREENED].unpaired_days) == (0, 1)
    assert stand_in[SCREENED].absolute_error_change_sum_mwh is None
    assert summary["recorded"][WHOLE].paired_days == 3


def test_the_text_prints_each_group_with_its_plan_subset_and_marks_unpaired_days() -> None:
    from pyracast.method_forecasts.hourly_errors import HourlyErrors
    from pyracast.method_forecasts.replay_hours import PairedHours, ReplayedHours, hourly_report
    from pyracast.method_forecasts.replay_scores import (
        Mismatch,
        ReplayArm,
        ReplayCheck,
        ReplayReport,
        compare_groups,
    )
    from pyracast.method_forecasts.replay_text import report_text

    days = comparison_days()
    hours = PairedHours(
        HourlyErrors(4, Decimal(6), Decimal(-2), Decimal("3.5")),
        HourlyErrors(4, Decimal("5.00584"), Decimal(1), Decimal(3)),
        missing=1,
    )
    paired = dict.fromkeys((item.key for item in VARIANTS), hours)
    hourly = hourly_report(
        [
            ReplayedHours(item.day, item.inputs.kind, None if offset == 2 else paired)
            for offset, item in enumerate(days[:3])
        ],
        Decimal(8),
    )
    report = ReplayReport(
        plant_id=12,
        first_day=days[0].day,
        last_day=days[-1].day,
        read_at=READ_AT,
        decision_rule="12:00 Europe/Istanbul on the day before",
        arms={
            "a": ReplayArm("open-blend-v2", None),
            "b": ReplayArm("candidate", READ_AT - timedelta(hours=2)),
        },
        days=tuple(days),
        replay_check=ReplayCheck(4, 3, (Mismatch(2, days[2].day, True, False, None),)),
        summary=compare_groups(days),
        hourly=hourly,
    )

    lines = report_text(report).splitlines()

    assert lines[:2] == ["Method replay · plant 12", "MISMATCH: 1 of 4 recorded issues differ"]
    assert lines[2] == f" issue 2 {days[2].day}: inputs equal, output differs"
    assert " records known at 2026-12-02T08:00:00+00:00" in lines
    assert "Days: REC 4 · PRE 0 · MIS 1" in lines
    assert "Replay check: 4 recorded, 3 equal" in lines
    section = lines[lines.index("Settlement meter, all daylight hours") :]
    assert section[1].split() == ["day", "in", "A|err|", "B|err|", "change"]
    assert section[2].split() == [days[0].day.isoformat(), "REC", "20.00", "10.00", "-10.00"]
    assert section[4].endswith("replay mismatch")
    assert section[5].endswith("B too_few_members")
    recorded = section[section.index("Recorded: 3 paired days") :]
    assert recorded[1:11] == [
        " A daily MAE 56.67 MWh (70.8 %)",
        " A daily bias +36.67 MWh (+45.8 %)",
        " B daily MAE 30.00 MWh (37.5 %)",
        " B daily bias +23.33 MWh (+29.2 %)",
        " Change in |error|: -80.00 MWh in sum",
        " B closer 3 · A closer 0 · equal 0",
        " With a plan, 2 of these days:",
        "  A daily MAE 25.00 MWh (31.3 %)",
        "  B daily MAE 10.00 MWh (12.5 %)",
        "  Plan daily MAE 22.50 MWh (28.1 %)",
    ]
    assert recorded[11] == " Unpaired days: 1"
    stand_in = section[section.index("Stand-in: 1 paired day") :]
    assert stand_in[1] == " A daily MAE 30.00 MWh (-)"
    block = section[section.index("Hour by hour, limit 8 % of each version's own forecast") :]
    assert block[1:9] == [
        "                             A          B   B less A",
        "Recorded: 8 paired hours, 2 missing",
        " mean |error| MW        1.5000     1.2515    -0.2485",
        " mean error MW         -0.5000    +0.2500    +0.7500",
        " beyond limit MWh       7.0000     6.0000    -1.0000",
        f" Unpaired days: {days[2].day.isoformat()}",
        "Stand-in: 0 paired hours, 0 missing",
        "",
    ]
    assert max(map(len, block)) <= 80
    screened = lines[lines.index("Settlement meter, daylight hours without outages") :]
    assert "Stand-in: no paired day" in screened
# Run once beside this change.
