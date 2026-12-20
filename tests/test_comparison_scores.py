from collections.abc import Mapping
from datetime import UTC, date, datetime, time, timedelta
from decimal import ROUND_HALF_UP, Decimal
from io import BytesIO
from math import copysign
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from openpyxl import load_workbook

from pyracast.plants.compared_hours import rounded_mwh
from pyracast.plants.models import MeasurementBasis, ProductionObservation
from tests.support.invariants import stored_again
from tests.support.meter_periods import meter_source
from tests.support.series_reads import (
    HOUR,
    SeriesReads,
    company_plan,
    local_day,
    official_day,
    official_mapping,
    plan_day_start,
)
from tests.support.series_reads import series_reads_fixture as series_reads_fixture
from tests.support.settlement_calibration import settlement

pytestmark = pytest.mark.django_db(transaction=True)

DECEMBER_HOURS = (
    ("0", "0.05", "0.27"),
    ("0", "2.03", "10.30"),
    ("6.28", "4.07", "20.30"),
    ("13.90", "9.60", "29.00"),
    ("31.18", "13.08", "23.60"),
    ("38.42", "13.87", "25.30"),
    ("37.18", "11.76", "20.00"),
    ("27.89", "7.34", "21.30"),
    ("11.01", "3.00", "19.10"),
    ("2.89", "1.62", "10.30"),
    ("0", "0.06", "0.22"),
)


def _morning(offset: int) -> datetime:
    return datetime.combine(local_day(offset - 1), time(9, 50), ZoneInfo("Europe/Istanbul"))


def _seed_two_day_hourly_errors(read: SeriesReads, *, include_late_day: bool = False) -> None:
    mapping = official_mapping(read, MeasurementBasis.NET_EXPORT)
    read.meter(-1, 0, by_hour={hour: float(a) for hour, (a, _, _) in enumerate(DECEMBER_HOURS, 7)})
    read.issue(
        -1,
        issued_at=_morning(-1),
        power_mw=0,
        by_hour={hour: float(f) for hour, (_, f, _) in enumerate(DECEMBER_HOURS, 7)},
    )
    official_day(
        read,
        mapping,
        -1,
        energy={hour: Decimal(p) for hour, (_, _, p) in enumerate(DECEMBER_HOURS, 7)},
    )
    read.meter(-2, 0, by_hour={11: 10, 12: 10, 13: 10})
    start = plan_day_start(read, -2)
    ProductionObservation.objects.filter(plant=read.plant, starts_at__gte=start).filter(
        starts_at__lt=start + 24 * HOUR
    ).exclude(starts_at__in=[start + hour * HOUR for hour in (11, 12, 13)]).delete()
    read.issue(-2, issued_at=_morning(-2), power_mw=0, by_hour={11: 11, 12: 8, 13: 13})
    official_day(
        read, mapping, -2, energy={11: Decimal("9.50"), 12: Decimal("10.50"), 13: Decimal("10.51")}
    )
    if include_late_day:
        official_day(read, mapping, -3)
        read.meter(-3, 8)
        read.issue(-3, issued_at=_morning(-3).replace(hour=13, minute=0), power_mw=3)


def _range_query(first: int, last: int = -1) -> dict[str, str]:
    return {
        "start_date": local_day(first).isoformat(),
        "end_date": local_day(last).isoformat(),
        "plan_mode": "automatic",
    }


def test_range_hourly_totals_add_paired_errors_before_averaging(series_reads: SeriesReads) -> None:
    read = series_reads
    _seed_two_day_hourly_errors(read)

    answer = read.read("performance", **_range_query(-2))
    summary = answer["plan_comparison"]
    assert (summary["matched_hours"], summary["compared_hour_days"]) == (14, 2)
    assert (summary["forecast_hourly_mae_mwh"], summary["plan_hourly_mae_mwh"]) == (8.04, 7.24)
    assert summary["forecast_hourly_error_sum_mwh"] == 112.55
    assert summary["plan_hourly_error_sum_mwh"] == 101.39
    reports = [day["plan_comparison"] for day in answer["days"]]
    pairs = [
        hour
        for report in reports
        for hour in report["hours"]
        if hour["actual_energy_mwh"] is not None and hour["forecast_energy_mwh"] is not None
    ]
    for side, field in (("forecast", "forecast_energy_mwh"), ("plan", "planned_energy_mwh")):
        sum_key = f"{side}_hourly_error_sum_mwh"
        assert all(sum_key not in report for report in reports)
        total = sum(
            (
                abs(Decimal(str(hour[field])) - Decimal(str(hour["actual_energy_mwh"])))
                for hour in pairs
            ),
            Decimal(0),
        )
        mean = Decimal(str(summary[f"{side}_hourly_mae_mwh"]))
        assert Decimal(str(summary[sum_key])) == total
        assert mean == (total / 14).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        assert mean * 14 != total
    single = read.read("performance", **_range_query(-1))["plan_comparison"]
    assert single["forecast_hourly_error_sum_mwh"] == 106.55
    assert single["plan_hourly_error_sum_mwh"] == 99.88


def test_range_hourly_totals_can_favor_a_different_side_from_daily_error(
    series_reads: SeriesReads,
) -> None:
    read = series_reads
    mapping = official_mapping(read, MeasurementBasis.NET_EXPORT)
    for offset in (-2, -1):
        read.meter(offset, 0, by_hour={11: 10, 12: 10})
        read.issue(offset, issued_at=_morning(offset), power_mw=0, by_hour={11: 15, 12: 5})
        official_day(read, mapping, offset, energy={11: 13, 12: 13})
    ProductionObservation.objects.get(
        plant=read.plant, starts_at=plan_day_start(read, -2) + 23 * HOUR
    ).delete()

    summary = read.read("performance", **_range_query(-2))["plan_comparison"]
    assert (summary["matched_hours"], summary["compared_plan_days"]) == (22, 2)
    assert (summary["forecast_hourly_mae_mwh"], summary["plan_hourly_mae_mwh"]) == (0.91, 0.55)
    assert (summary["forecast_daily_mae_mwh"], summary["plan_daily_mae_mwh"]) == (0, 6)
    assert summary["forecast_hourly_error_sum_mwh"] == 20.0
    assert summary["plan_hourly_error_sum_mwh"] == 12.0


@pytest.mark.parametrize(("forecast_total", "plan_total"), [(22.0, 22.0), (22.10, 21.90)])
def test_range_hourly_totals_preserve_differences_hidden_by_rounded_averages(
    series_reads: SeriesReads, forecast_total: float, plan_total: float
) -> None:
    read = series_reads
    mapping = official_mapping(read, MeasurementBasis.NET_EXPORT)
    for offset in (-2, -1):
        read.meter(offset, 0, by_hour=dict.fromkeys(range(7, 18), 10))
        forecast = dict.fromkeys(range(7, 18), 11.0)
        plan = dict.fromkeys(range(7, 18), Decimal("9"))
        if offset == -1 and forecast_total != plan_total:
            forecast.update({12: 11.05, 13: 11.05})
            plan.update({12: Decimal("9.05"), 13: Decimal("9.05")})
        read.issue(offset, issued_at=_morning(offset), power_mw=0, by_hour=forecast)
        official_day(read, mapping, offset, energy=plan)

    summary = read.read("performance", **_range_query(-2))["plan_comparison"]
    assert summary["matched_hours"] == 22
    assert (summary["forecast_hourly_mae_mwh"], summary["plan_hourly_mae_mwh"]) == (1.0, 1.0)
    assert summary["forecast_hourly_error_sum_mwh"] == forecast_total
    assert summary["plan_hourly_error_sum_mwh"] == plan_total


def test_matching_hourly_values_publish_zero_error_totals(series_reads: SeriesReads) -> None:
    read = series_reads
    mapping = official_mapping(read, MeasurementBasis.NET_EXPORT)
    read.meter(-1, 0, by_hour={12: 12})
    read.issue(-1, issued_at=_morning(-1), power_mw=0, by_hour={12: 12})
    official_day(read, mapping, -1)

    summary = read.read("performance", **_range_query(-1))["plan_comparison"]
    assert summary["matched_hours"] == 11
    assert (summary["forecast_hourly_mae_mwh"], summary["plan_hourly_mae_mwh"]) == (0.0, 0.0)
    assert summary["forecast_hourly_error_sum_mwh"] == 0.0
    assert summary["plan_hourly_error_sum_mwh"] == 0.0


def test_range_hourly_totals_match_workbook_errors_on_compared_days(
    series_reads: SeriesReads,
) -> None:
    read = series_reads
    _seed_two_day_hourly_errors(read, include_late_day=True)
    query = _range_query(-3)
    response = read.client.get(
        read.path("performance/export"), query, headers={"Accept-Language": "en"}
    )
    assert response.status_code == 200
    daily, hourly, basis = load_workbook(BytesIO(response.content)).worksheets
    assert basis.title == "Forecast basis"
    daily_header, *daily_rows = daily.values
    hourly_header, *hourly_rows = hourly.values
    day_column = daily_header.index("Date")
    average_column = daily_header.index("Plant plan average hourly error (MW)")
    compared = set()
    for row in daily_rows:
        if isinstance(row[average_column], int | float):
            day = row[day_column]
            assert isinstance(day, datetime)
            compared.add(day.date())
    assert compared == {local_day(-2), local_day(-1)}
    start_column = hourly_header.index("Start")
    forecast_column = hourly_header.index("Pyracast \N{MINUS SIGN} actual (MWh)")
    plan_column = hourly_header.index("Plan \N{MINUS SIGN} actual (MWh)")
    paired = []
    for row in hourly_rows:
        if row[forecast_column] is not None and row[plan_column] is not None:
            start = row[start_column]
            assert isinstance(start, datetime)
            paired.append(
                (
                    start.date(),
                    abs(Decimal(str(row[forecast_column]))),
                    abs(Decimal(str(row[plan_column]))),
                )
            )
    forecast = sum(value for date, value, _ in paired if date in compared)
    plan = sum(value for date, _, value in paired if date in compared)
    assert (forecast, plan) == (Decimal("112.55"), Decimal("101.39"))
    assert sum(value for _, value, _ in paired) != forecast
    assert sum(value for _, _, value in paired) != plan
    summary = read.read("performance", **query)["plan_comparison"]
    assert Decimal(str(summary["forecast_hourly_error_sum_mwh"])) == forecast
    assert Decimal(str(summary["plan_hourly_error_sum_mwh"])) == plan


def test_comparison_scores_paired_hours_and_whole_day_totals(series_reads: SeriesReads) -> None:
    read = series_reads
    mapping = official_mapping(read, MeasurementBasis.NET_EXPORT)
    read.meter(-1, 0, by_hour={hour: float(a) for hour, (a, _, _) in enumerate(DECEMBER_HOURS, 7)})
    read.issue(
        -1,
        issued_at=_morning(-1),
        power_mw=0,
        by_hour={hour: float(f) for hour, (_, f, _) in enumerate(DECEMBER_HOURS, 7)},
    )
    official_day(
        read,
        mapping,
        -1,
        energy={hour: Decimal(p) for hour, (_, _, p) in enumerate(DECEMBER_HOURS, 7)},
    )

    answer = read.read("performance", plan_mode="automatic")
    [day] = answer["days"]
    assert (day["measured_energy_mwh"], day["predicted_energy_mwh"], day["error_mwh"]) == (
        168.75,
        66.48,
        -102.27,
    )
    plan = day["plan_comparison"]
    assert (plan["planned_energy_mwh"], plan["plan_error_mwh"]) == (179.69, 10.94)
    assert (plan["forecast_hourly_mae_mwh"], plan["plan_hourly_mae_mwh"]) == (9.69, 9.08)
    assert (day["interval_mae_mw"], day["matched_intervals"], plan["matched_hours"]) == (
        9.69,
        11,
        11,
    )
    summary = answer["plan_comparison"]
    assert (
        summary["forecast_closer_days"],
        summary["plan_closer_days"],
        summary["equal_days"],
    ) == (0, 1, 0)
    assert (summary["compared_hour_days"], summary["compared_plan_days"]) == (1, 1)
    assert (summary["forecast_daily_mae_mwh"], summary["plan_daily_mae_mwh"]) == (102.27, 10.94)
    outcomes = [
        (
            abs(
                Decimal(str(hour["forecast_energy_mwh"])) - Decimal(str(hour["actual_energy_mwh"]))
            ),
            abs(Decimal(str(hour["planned_energy_mwh"])) - Decimal(str(hour["actual_energy_mwh"]))),
        )
        for hour in plan["hours"]
    ]
    assert sum(forecast < plan for forecast, plan in outcomes) == 7
    assert sum(plan < forecast for forecast, plan in outcomes) == 4
    for language in ("en", "tr"):
        response = read.client.get(
            read.path("performance/export"),
            {"plan_mode": "automatic"},
            headers={"Accept-Language": language},
        )
        assert response.status_code == 200
        daily, hourly, basis = load_workbook(BytesIO(response.content)).worksheets
        assert basis.title == ("Forecast basis" if language == "en" else "Tahmin temeli")
        figures = [daily.cell(2, col).value for col in range(2, 11)]
        assert figures == [
            168.75,
            66.48,
            179.69,
            -102.27,
            10.94,
            9.69,
            9.08,
            11,
            None,
        ]
        assert daily["F2"].number_format == "#,##0.00"
        assert hourly["C2"].value == 0


def test_rounding_uses_half_away_from_zero_and_preserves_large_values() -> None:
    assert rounded_mwh(2.675) == 2.68
    assert rounded_mwh(0.605) == 0.61
    assert rounded_mwh(-2.675) == -2.68
    assert rounded_mwh(1e308) == 1e308
    assert rounded_mwh(None) is None
    zero = rounded_mwh(-0.001)
    assert zero == 0.0
    assert copysign(1, zero) == 1


@pytest.mark.parametrize(
    ("hourly", "noon", "total", "difference"),
    [("0.29", "0.005", 6.68, 5.68), ("0.01", "0.175", 0.41, -0.60)],
)
def test_complete_plan_total_rounds_only_after_adding_the_decimal_amounts(
    series_reads: SeriesReads,
    hourly: str,
    noon: str,
    total: float,
    difference: float,
) -> None:
    read = series_reads
    mapping = official_mapping(read, MeasurementBasis.NET_EXPORT)
    official_day(
        read,
        mapping,
        -1,
        energy=dict.fromkeys(range(24), Decimal(hourly)) | {12: Decimal(noon)},
    )
    read.meter(-1, 0, by_hour={12: 1})

    [day] = read.compare(-1, -1, plan_mode="automatic")
    plan = day["plan_comparison"]
    assert (plan["planned_energy_mwh"], plan["plan_error_mwh"]) == (total, difference)


def test_comparison_computes_errors_from_unrounded_values_and_rounds_once(
    series_reads: SeriesReads,
) -> None:
    read = series_reads
    read.meter(-1, 0.6054)
    read.issue(-1, issued_at=_morning(-1), power_mw=2.6756)
    answer = read.read(
        "performance", start_date=local_day(-1).isoformat(), end_date=local_day(-1).isoformat()
    )
    [day] = answer["days"]
    hour = day["hours"][4]
    assert (hour["measured_energy_mwh"], hour["predicted_energy_mwh"], hour["error_mwh"]) == (
        0.605,
        2.676,
        2.070,
    )
    assert Decimal(str(day["interval_mae_mw"])) == Decimal("2.07")
    assert answer["interval_mae_mw"] == day["interval_mae_mw"]


def test_opposite_tenth_mwh_differences_count_as_equal(series_reads: SeriesReads) -> None:
    read = series_reads
    mapping = official_mapping(read, MeasurementBasis.NET_EXPORT)
    read.meter(-1, 0, by_hour={12: 0.20})
    read.issue(-1, issued_at=_morning(-1), power_mw=0, by_hour={12: 0.30})
    official_day(read, mapping, -1, energy={12: Decimal("0.10")})

    answer = read.read("performance", plan_mode="automatic")
    [day] = answer["days"]
    plan = day["plan_comparison"]
    assert (day["error_mwh"], plan["plan_error_mwh"]) == (0.10, -0.10)
    [hour] = [row for row in day["hours"] if row["measured_energy_mwh"] == 0.20]
    [plan_hour] = [row for row in plan["hours"] if row["start"] == hour["start"]]
    assert hour["error_mwh"] == 0.10
    assert Decimal(str(plan_hour["planned_energy_mwh"])) - Decimal(
        str(plan_hour["actual_energy_mwh"])
    ) == Decimal("-0.10")
    assert plan["forecast_hourly_mae_mwh"] == plan["plan_hourly_mae_mwh"] == 0.01
    assert answer["plan_comparison"]["equal_days"] == 1


def test_whole_day_pairs_count_when_forecast_hours_have_no_energy(
    series_reads: SeriesReads,
) -> None:
    read = series_reads
    mapping = official_mapping(read, MeasurementBasis.NET_EXPORT)
    official_day(read, mapping, -1, energy={12: 4})
    read.meter(-1, 0, by_hour={12: 1})
    issue = read.issue(-1, issued_at=_morning(-1), power_mw=0, by_hour={12: 3})
    payloads = issue.payloads
    assert payloads is not None
    for interval in payloads["60"]["intervals"]:
        interval["energy_mwh"] = None
    stored_again(issue, payloads=payloads)

    answer = read.read("performance", plan_mode="automatic")
    [day] = answer["days"]
    assert day["hours"] == []
    assert day["error_mwh"] == 2
    assert day["plan_comparison"]["plan_error_mwh"] == 3
    summary = answer["plan_comparison"]
    assert summary["compared_hour_days"] == 0
    assert summary["compared_plan_days"] == 1
    assert (summary["forecast_daily_mae_mwh"], summary["plan_daily_mae_mwh"]) == (2, 3)


def test_overlapping_forecast_hours_are_absent_from_both_readers_and_excel(
    series_reads: SeriesReads,
) -> None:
    read = series_reads
    mapping = official_mapping(read, MeasurementBasis.NET_EXPORT)
    official_day(read, mapping, -1)
    read.meter(-1)
    issue = read.issue(-1, issued_at=_morning(-1))
    payloads = issue.payloads
    assert payloads is not None
    noon = plan_day_start(read, -1) + timedelta(hours=12)
    noon_row = next(
        row for row in payloads["60"]["intervals"] if datetime.fromisoformat(row["start"]) == noon
    )
    payloads["60"]["intervals"] = [
        noon_row,
        {
            **noon_row,
            "start": (noon + timedelta(minutes=30)).isoformat(),
            "end": (noon + timedelta(minutes=90)).isoformat(),
        },
    ]
    stored_again(issue, payloads=payloads)

    [day] = read.compare(-1, -1, plan_mode="automatic")
    assert day["hours"] == []
    plan = day["plan_comparison"]
    assert plan["forecast_slot_at"] is not None
    assert plan["hours"]
    assert all(hour["forecast_energy_mwh"] is None for hour in plan["hours"])
    response = read.client.get(read.path("performance/export"), {"plan_mode": "automatic"})
    assert response.status_code == 200
    _, hourly, basis = load_workbook(BytesIO(response.content)).worksheets
    assert basis.title == "Forecast basis"
    rows = list(hourly.iter_rows(min_row=2, values_only=True))
    assert len(rows) == len(plan["hours"])
    assert all(row[3] is None for row in rows)


def test_rounding_plan_figures_preserves_raw_precision_in_costs(series_reads: SeriesReads) -> None:
    company_plan(series_reads, -1, {12: 1}, priced=True)
    series_reads.issue(-1, issued_at=_morning(-1), power_mw=0)
    series_reads.meter(-1, 0, by_hour={12: 0.6055})
    [day] = series_reads.read("performance", plan_source="company")["days"]
    [hour] = day["plan_comparison"]["hours"]
    assert hour["actual_energy_mwh"] == 0.606
    assert Decimal(hour["plan_cost"]) == Decimal("3.945")
    assert Decimal(hour["pyracast_cost"]) == Decimal("2.422")


def test_plan_counts_rounded_ties_and_omits_incomplete_days(series_reads: SeriesReads) -> None:
    read = series_reads
    mapping = official_mapping(read, MeasurementBasis.NET_EXPORT)
    for offset, forecast, plan in ((-4, 1, 2), (-3, 2, 1), (-2, 1, 1), (-1, 1, 2)):
        read.meter(offset, 0)
        read.issue(
            offset,
            issued_at=_morning(offset),
            power_mw=forecast,
            by_hour={12: 1.04} if offset == -2 else None,
        )
        schedule = dict.fromkeys(range(24), Decimal(plan))
        if offset == -2:
            schedule[12] = Decimal("0.96")
        official_day(read, mapping, offset, energy=schedule)
    start = plan_day_start(read, -1)
    ProductionObservation.objects.filter(
        plant=read.plant, starts_at=start + timedelta(hours=12)
    ).delete()
    company_plan(read, -5, {12: 2})
    read.issue(-5, issued_at=_morning(-5), power_mw=1)
    read.meter(-5, 0)

    company = read.read(
        "performance",
        start_date=local_day(-5).isoformat(),
        end_date=local_day(-5).isoformat(),
        plan_source="company",
    )
    [part_day] = company["days"]
    plan = part_day["plan_comparison"]
    assert plan["matched_hours"] == plan["planned_hours"] == 1
    assert part_day["error_mwh"] is not None
    assert plan["planned_energy_mwh"] is None
    assert plan["plan_error_mwh"] is None
    part_summary = company["plan_comparison"]
    assert part_summary["compared_hour_days"] == 1
    assert (
        part_summary["forecast_closer_days"],
        part_summary["plan_closer_days"],
        part_summary["equal_days"],
    ) == (0, 0, 0)

    answer = read.read(
        "performance",
        start_date=local_day(-4).isoformat(),
        end_date=local_day(-1).isoformat(),
        plan_mode="automatic",
    )
    [missing_day] = [day for day in answer["days"] if day["date"] == local_day(-1).isoformat()]
    missing_plan = missing_day["plan_comparison"]
    assert missing_plan["measurement_basis_matches"] is True
    assert missing_plan["planned_energy_mwh"] == 48
    assert missing_day["error_mwh"] is missing_plan["plan_error_mwh"] is None
    summary = answer["plan_comparison"]
    assert (
        summary["forecast_closer_days"],
        summary["plan_closer_days"],
        summary["equal_days"],
    ) == (1, 2, 0)
    assert (summary["compared_hour_days"], summary["compared_plan_days"]) == (4, 3)
    [tie_break_day] = [day for day in answer["days"] if day["date"] == local_day(-2).isoformat()]
    assert tie_break_day["plan_comparison"]["hourly_verdict"] == {
        "closer": "plan",
        "margin_mwh": 0.01,
        "error_reduction_percent": 1,
    }


@pytest.mark.parametrize(("language", "yes"), [("en", "Yes"), ("tr", "Evet")])
def test_provisional_production_follows_effective_measurements_in_api_and_excel(
    series_reads: SeriesReads,
    language: str,
    yes: str,
) -> None:
    read = series_reads
    configuration = read.plant.current_configuration
    assert configuration is not None
    connection = meter_source(read.plant, read.system.member)
    for offset in (-4, -3, -1):
        settlement(
            connection,
            configuration,
            local_day(offset),
            source_kind="realtime_generation",
            identity={"id": 2, "eic": "40X000000000001R", "name": "Plant"},
        )
    settlement(connection, configuration, local_day(-3), hours=range(12))
    settlement(connection, configuration, local_day(-2))
    for offset in (-4, -3, -2):
        read.issue(offset)

    days = read.compare(-4, -1, plan_mode="automatic")
    assert [day["provisional_production"] for day in days] == ["all", "some", "none", "all"]
    assert all(day["measured_energy_mwh"] == 624 for day in days)
    assert days[-1]["hours"] == []
    query = {
        "plan_mode": "automatic",
        "start_date": local_day(-4).isoformat(),
        "end_date": local_day(-1).isoformat(),
    }
    response = read.client.get(
        read.path("performance/export"),
        query,
        headers={"Accept-Language": language},
    )
    assert response.status_code == 200
    daily, hourly, basis = load_workbook(BytesIO(response.content)).worksheets
    assert basis.title == ("Forecast basis" if language == "en" else "Tahmin temeli")
    daily_flags = [daily.cell(row, 7).value for row in range(2, 6)]
    assert daily_flags == [yes, yes, None, yes]
    rows = list(hourly.iter_rows(min_row=2, values_only=True))
    assert len(rows) == sum(len(day["hours"]) for day in days)
    hourly_dates = set()
    for row in rows:
        start = row[0]
        assert isinstance(start, datetime)
        day = start.date()
        hourly_dates.add(day)
        provisional = day == local_day(-4) or (day == local_day(-3) and start.hour >= 12)
        assert row[5] == (yes if provisional else None)
    assert hourly_dates == {local_day(offset) for offset in (-4, -3, -2)}


@pytest.mark.parametrize(
    ("first", "last", "expected"),
    [
        (
            -4,
            -1,
            (None, "incomplete_or_invalid_day", None, "production_not_in_yet"),
        ),
        (-3, -3, ("incomplete_or_invalid_day",)),
        (-1, -1, ("production_not_in_yet",)),
        (-12, -9, ("incomplete_or_invalid_day",) * 4),
    ],
)
def test_recent_missing_production_waits_only_after_the_last_complete_day(
    series_reads: SeriesReads, first: int, last: int, expected: tuple[str | None, ...]
) -> None:
    read = series_reads
    for offset in (-4, -2):
        read.meter(offset)
    for offset in range(-4, 0):
        read.issue(offset)

    days = read.compare(first, last)
    assert tuple(day["reason"] for day in days) == expected


def test_latest_comparison_without_production_falls_back_to_yesterday(
    series_reads: SeriesReads,
) -> None:
    [day] = series_reads.read("performance")["days"]
    assert day["date"] == local_day(-1).isoformat()
    assert day["reason"] == "production_not_in_yet"


def test_comparison_falls_back_from_15_to_60_with_identical_scores_and_no_fault(
    series_reads: SeriesReads, caplog: pytest.LogCaptureFixture
) -> None:
    from copy import deepcopy

    from pyracast.accounts.authorization import Member
    from pyracast.method_forecasts.plan_replay import verified_plan_replays
    from pyracast.plants.performance import plant_production_comparison, production_comparison

    read = series_reads
    read.meter(-1, 0, by_hour={hour: float(a) for hour, (a, _, _) in enumerate(DECEMBER_HOURS, 7)})
    issue = read.issue(
        -1,
        issued_at=_morning(-1),
        power_mw=0,
        by_hour={hour: float(f) for hour, (_, f, _) in enumerate(DECEMBER_HOURS, 7)},
    )
    assert issue.payloads is not None
    assert issue.outage_scenarios is not None
    stored_again(
        issue,
        payloads={"60": deepcopy(issue.payloads["60"])},
        outage_scenarios={"60": deepcopy(issue.outage_scenarios["60"])},
    )
    day = local_day(-1)
    caplog.clear()
    baseline = production_comparison(
        read.plant,
        verify_plan_replays=verified_plan_replays,
        start_date=day,
        end_date=day,
        resolution_minutes=60,
    )
    fallback = production_comparison(
        read.plant,
        verify_plan_replays=verified_plan_replays,
        start_date=day,
        end_date=day,
        resolution_minutes=15,
    )
    assert fallback == baseline | {"evaluated_at": fallback["evaluated_at"]}

    plant_baseline = plant_production_comparison(
        Member(read.system.member),
        read.system.tenant.pk,
        read.system.region.pk,
        read.plant.pk,
        verify_plan_replays=verified_plan_replays,
        start_date=day,
        end_date=day,
        resolution_minutes=60,
    )
    plant_fallback = plant_production_comparison(
        Member(read.system.member),
        read.system.tenant.pk,
        read.system.region.pk,
        read.plant.pk,
        verify_plan_replays=verified_plan_replays,
        start_date=day,
        end_date=day,
        resolution_minutes=15,
    )
    assert plant_fallback == plant_baseline | {"evaluated_at": plant_fallback["evaluated_at"]}
    assert not [r for r in caplog.records if "forecast_read_fault" in r.getMessage()]


def test_comparison_scores_quarter_issue_with_quarter_production_and_refuses_30(
    series_reads: SeriesReads,
) -> None:
    from copy import deepcopy

    from django.core.exceptions import ValidationError

    from pyracast.irradiance import local_day_bounds
    from pyracast.method_forecasts.plan_replay import verified_plan_replays
    from pyracast.plants.models import ProductionObservation
    from pyracast.plants.performance import production_comparison

    read = series_reads
    day = local_day(-1)
    start, _ = local_day_bounds(day, read.system.region.timezone)
    step = timedelta(minutes=15)
    configuration = read.plant.current_configuration
    assert configuration is not None
    ProductionObservation.objects.bulk_create(
        [
            ProductionObservation(
                plant=read.plant,
                configuration=configuration,
                measurement_basis=configuration.measurement_basis,
                starts_at=start + index * step,
                ends_at=start + (index + 1) * step,
                energy_mwh=1.0,
                quality="valid",
                source="meter",
                recorded_by=read.system.member,
            )
            for index in range(96)
        ]
    )
    issue = read.issue(-1, issued_at=_morning(-1), power_mw=5.0)
    assert issue.payloads is not None
    hourly = deepcopy(issue.payloads["60"])
    quarter_payload = deepcopy(hourly)
    quarter_payload["resolution_minutes"] = 15
    quarter_payload["intervals"] = [
        {
            "start": (start + index * step).isoformat(),
            "end": (start + (index + 1) * step).isoformat(),
            "mean_power_mw": 5.0,
            "energy_mwh": 1.25,
            "partial_energy_mwh": 1.25,
            "coverage_fraction": 1.0,
            "complete": True,
            "quality_flags": [],
        }
        for index in range(96)
    ]
    stored_again(
        issue,
        payloads={"15": quarter_payload, "60": hourly},
        outage_scenarios={"15": None, "60": None},
    )

    scored = production_comparison(
        read.plant,
        verify_plan_replays=verified_plan_replays,
        start_date=day,
        end_date=day,
        resolution_minutes=15,
    )
    assert scored["matched_days"] == 1
    assert scored["days"][0]["interval_mae_mw"] == 1.0
    assert scored["days"][0]["matched_intervals"] > 24

    with pytest.raises(ValidationError):
        production_comparison(
            read.plant,
            verify_plan_replays=verified_plan_replays,
            start_date=day,
            end_date=day,
            resolution_minutes=30,
        )

    from pyracast.plants.comparison_figure import comparison_figure

    retrospective = read.retrospective(-2, time(9, 50), power_mw=5.0)
    retrospective.refresh_from_db()
    fallback_figure = comparison_figure(retrospective, context="performance", resolution_minutes=15)
    assert fallback_figure.resolution_minutes == 60
    assert fallback_figure.energy_mwh is not None
    with pytest.raises(ValidationError):
        comparison_figure(retrospective, context="performance", resolution_minutes=30)


@pytest.mark.parametrize(
    ("case", "asked"),
    [
        ("normal_60_says_15", 60),
        ("normal_60_says_15", 15),
        ("normal_15_says_60", 15),
        ("scenario_60_says_15", 60),
        ("scenario_60_says_15", 15),
        ("scenario_15_says_60", 15),
    ],
)
def test_comparison_refuses_mismatched_resolution_in_normal_payload_or_frozen_scenario(
    series_reads: SeriesReads,
    case: str,
    asked: int,
    caplog: pytest.LogCaptureFixture,
) -> None:
    from copy import deepcopy

    from pyracast.forecasts.faults import DamagedStoredDataError
    from pyracast.irradiance import local_day_bounds
    from pyracast.method_forecasts.plan_replay import verified_plan_replays
    from pyracast.plants.comparison_figure import comparison_figure
    from pyracast.plants.day_reason import DayReason
    from pyracast.plants.method_outlook import past_method_issue
    from pyracast.plants.performance import production_comparison

    read = series_reads
    day = local_day(-1)
    start, _ = local_day_bounds(day, read.system.region.timezone)
    step = timedelta(minutes=15)
    read.meter(-1, 5.0)
    issue = read.issue(-1, issued_at=_morning(-1), power_mw=5.0, frozen=True)
    assert issue.payloads is not None
    assert issue.outage_scenarios is not None
    valid_60 = deepcopy(issue.payloads["60"])
    valid_scenario_60 = deepcopy(issue.outage_scenarios["60"])

    def quarter_from(base: dict[str, Any]) -> dict[str, Any]:
        quarter = deepcopy(base)
        quarter["resolution_minutes"] = 15
        quarter["intervals"] = [
            {
                "start": (start + index * step).isoformat(),
                "end": (start + (index + 1) * step).isoformat(),
                "mean_power_mw": 5.0,
                "energy_mwh": 1.25,
                "partial_energy_mwh": 1.25,
                "coverage_fraction": 1.0,
                "complete": True,
                "quality_flags": [],
            }
            for index in range(96)
        ]
        return quarter

    if case == "normal_60_says_15":
        bad_60 = deepcopy(valid_60)
        bad_60["resolution_minutes"] = 15
        stored_again(issue, payloads={"60": bad_60})
    elif case == "normal_15_says_60":
        bad_15 = quarter_from(valid_60)
        bad_15["resolution_minutes"] = 60
        stored_again(
            issue,
            payloads={"15": bad_15, "60": valid_60},
            outage_scenarios={"15": None, "60": valid_scenario_60},
        )
    elif case == "scenario_60_says_15":
        bad_scenario_60 = deepcopy(valid_scenario_60)
        bad_scenario_60["result"]["resolution_minutes"] = 15
        stored_again(issue, outage_scenarios={"60": bad_scenario_60})
    elif case == "scenario_15_says_60":
        valid_15 = quarter_from(valid_60)
        bad_scenario_15 = deepcopy(valid_scenario_60)
        bad_scenario_15["result"] = quarter_from(valid_scenario_60["result"])
        bad_scenario_15["result"]["resolution_minutes"] = 60
        stored_again(
            issue,
            payloads={"15": valid_15, "60": valid_60},
            outage_scenarios={"15": bad_scenario_15, "60": valid_scenario_60},
        )
    issue.refresh_from_db()

    caplog.clear()
    fig = comparison_figure(issue, context="performance", resolution_minutes=asked)
    if case.startswith("scenario_"):
        # Current comparison reads do not decode unused frozen outage scenarios;
        # as-issued readers still decode and reject mismatched frozen scenarios.
        assert fig.energy_mwh == pytest.approx(55.0)
        assert fig.reason is None
        assert [r for r in caplog.records if "forecast_read_fault" in r.getMessage()] == []

        compared = production_comparison(
            read.plant,
            verify_plan_replays=verified_plan_replays,
            start_date=day,
            end_date=day,
            resolution_minutes=asked,
        )
        [day_row] = compared["days"]
        assert day_row["status"] == "matched"
        assert day_row["reason"] is None
        assert day_row["predicted_energy_mwh"] == pytest.approx(55.0)
        assert day_row["hours"]

        with pytest.raises(DamagedStoredDataError) as damaged:
            past_method_issue(issue, resolution_minutes=asked)
        assert damaged.value.fault == "ValueError"
        caplog.clear()
        as_issued = read.client.get(
            read.path("forecast"),
            {
                "date": day.isoformat(),
                "resolution_minutes": str(asked),
                "as_issued": "true",
            },
        )
        assert as_issued.status_code == 400
        assert as_issued.json()["code"] == "calculation_out_of_range"
        assert [
            record.getMessage().split("record=")[-1]
            for record in caplog.records
            if "forecast_read_fault" in record.getMessage()
        ] == [f"method_issue:{issue.pk} error=ValueError"]
    else:
        assert fig.energy_mwh is None
        assert fig.reason == DayReason.INVALID_FORECAST_DATA
        assert fig.resolution_minutes is None
        assert fig.intervals == ()
        assert [
            record.getMessage().split("record=")[-1]
            for record in caplog.records
            if "forecast_read_fault" in record.getMessage()
        ] == [f"method_issue:{issue.pk} error=ValueError"]

        caplog.clear()
        compared = production_comparison(
            read.plant,
            verify_plan_replays=verified_plan_replays,
            start_date=day,
            end_date=day,
            resolution_minutes=asked,
        )
        [day_row] = compared["days"]
        assert day_row["status"] == "missing"
        assert day_row["reason"] == DayReason.INVALID_FORECAST_DATA
        assert day_row["predicted_energy_mwh"] is None
        assert day_row["resolution_minutes"] is None
        assert day_row["hours"] == ()
        assert [
            record.getMessage().split("record=")[-1]
            for record in caplog.records
            if "forecast_read_fault" in record.getMessage()
        ] == [f"method_issue:{issue.pk} error=ValueError"]


def test_comparison_day_result_reports_served_resolution_without_changing_http_output(
    series_reads: SeriesReads,
) -> None:
    from copy import deepcopy

    from pyracast.accounts.authorization import Member
    from pyracast.irradiance import local_day_bounds
    from pyracast.method_forecasts.plan_replay import verified_plan_replays
    from pyracast.plants.models import ProductionObservation
    from pyracast.plants.performance import plant_production_comparison, production_comparison

    read = series_reads
    read.meter(-3, 5.0)
    read.meter(-2, 5.0)
    fallback_issue = read.issue(-2, issued_at=_morning(-2), power_mw=5.0)
    assert fallback_issue.payloads is not None
    assert fallback_issue.outage_scenarios is not None
    stored_again(
        fallback_issue,
        payloads={"60": deepcopy(fallback_issue.payloads["60"])},
        outage_scenarios={"60": deepcopy(fallback_issue.outage_scenarios["60"])},
    )

    quarter_day = local_day(-1)
    start, _ = local_day_bounds(quarter_day, read.system.region.timezone)
    step = timedelta(minutes=15)
    configuration = read.plant.current_configuration
    assert configuration is not None
    ProductionObservation.objects.bulk_create(
        [
            ProductionObservation(
                plant=read.plant,
                configuration=configuration,
                measurement_basis=configuration.measurement_basis,
                starts_at=start + index * step,
                ends_at=start + (index + 1) * step,
                energy_mwh=1.0,
                quality="valid",
                source="meter",
                recorded_by=read.system.member,
            )
            for index in range(96)
        ]
    )
    quarter_issue = read.issue(-1, issued_at=_morning(-1), power_mw=5.0)
    assert quarter_issue.payloads is not None
    hourly = deepcopy(quarter_issue.payloads["60"])
    quarter_payload = deepcopy(hourly)
    quarter_payload["resolution_minutes"] = 15
    quarter_payload["intervals"] = [
        {
            "start": (start + index * step).isoformat(),
            "end": (start + (index + 1) * step).isoformat(),
            "mean_power_mw": 5.0,
            "energy_mwh": 1.25,
            "partial_energy_mwh": 1.25,
            "coverage_fraction": 1.0,
            "complete": True,
            "quality_flags": [],
        }
        for index in range(96)
    ]
    stored_again(
        quarter_issue,
        payloads={"15": quarter_payload, "60": hourly},
        outage_scenarios={"15": None, "60": None},
    )

    direct_15 = production_comparison(
        read.plant,
        verify_plan_replays=verified_plan_replays,
        start_date=local_day(-3),
        end_date=quarter_day,
        resolution_minutes=15,
    )
    assert [row["resolution_minutes"] for row in direct_15["days"]] == [None, 60, 15]
    assert direct_15["comparison_interval_minutes"] == 60
    assert all(row.end - row.start == HOUR for row in direct_15["days"][2]["hours"])

    scoped_15 = plant_production_comparison(
        Member(read.system.member),
        read.system.tenant.pk,
        read.system.region.pk,
        read.plant.pk,
        verify_plan_replays=verified_plan_replays,
        start_date=local_day(-3),
        end_date=quarter_day,
        resolution_minutes=15,
    )
    assert [row["resolution_minutes"] for row in scoped_15["days"]] == [None, 60, 15]
    assert scoped_15["comparison_interval_minutes"] == 60

    direct_60 = production_comparison(
        read.plant,
        verify_plan_replays=verified_plan_replays,
        start_date=local_day(-3),
        end_date=quarter_day,
        resolution_minutes=60,
    )
    assert [row["resolution_minutes"] for row in direct_60["days"]] == [None, 60, 60]

    http_days = read.compare(-3, -1)
    assert len(http_days) == 3
    assert all("resolution_minutes" not in row for row in http_days)


def test_comparison_hourly_display_uses_hourly_decimals_without_changing_scores_or_winner(
    series_reads: SeriesReads,
) -> None:
    read = series_reads
    mapping = official_mapping(read, MeasurementBasis.NET_EXPORT)
    daylight_hours = range(7, 18)
    read.meter(-1, 0, by_hour={hour: 1.234 for hour in daylight_hours})
    read.issue(
        -1,
        issued_at=_morning(-1),
        power_mw=0,
        by_hour={hour: 1.236 for hour in daylight_hours},
    )
    official_day(read, mapping, -1, energy={hour: Decimal("1.227") for hour in daylight_hours})

    answer = read.read("performance", plan_mode="automatic")
    [day] = answer["days"]
    plan = day["plan_comparison"]
    noon = (plan_day_start(read, -1) + timedelta(hours=12)).isoformat()
    [hour] = [
        row
        for row in day["hours"]
        if datetime.fromisoformat(row["start"]) == datetime.fromisoformat(noon)
    ]
    [plan_hour] = [row for row in plan["hours"] if row["start"] == hour["start"]]
    assert hour["measured_energy_mwh"] == 1.234
    assert hour["predicted_energy_mwh"] == 1.236
    assert plan_hour["actual_energy_mwh"] == 1.234
    assert plan_hour["forecast_energy_mwh"] == 1.236
    assert plan_hour["planned_energy_mwh"] == 1.227
    assert day["interval_mae_mw"] == 0.00
    assert answer["interval_mae_mw"] == 0.00
    assert plan["forecast_hourly_mae_mwh"] == 0.00
    assert plan["plan_hourly_mae_mwh"] == 0.01
    assert answer["plan_comparison"]["forecast_hourly_error_sum_mwh"] == 0.02
    assert answer["plan_comparison"]["plan_hourly_error_sum_mwh"] == 0.08
    assert answer["plan_comparison"]["plan_closer_days"] == 0
    assert answer["plan_comparison"]["forecast_closer_days"] == 1
    assert plan["hourly_verdict"] == {
        "closer": "forecast",
        "margin_mwh": 0.01,
        "error_reduction_percent": 71,
    }


def _set_interval(read: SeriesReads, minutes: int) -> None:
    from pyracast.accounts.authorization import Member
    from pyracast.plants.operations import set_plant_forecast_interval

    set_plant_forecast_interval(
        Member(read.system.member),
        read.system.tenant.pk,
        read.system.region.pk,
        read.plant.pk,
        minutes,
    )
    read.plant.refresh_from_db()


def _quarter_meter(
    read: SeriesReads,
    offset: int,
    energy_mwh: Decimal | float = Decimal("1.000000"),
    *,
    by_quarter: Mapping[int, Decimal | float] | None = None,
    skip_quarters: set[int] | None = None,
    step_minutes: int = 15,
) -> None:
    from pyracast.irradiance import local_day_bounds

    configuration = read.plant.current_configuration
    assert configuration is not None
    start, end = local_day_bounds(local_day(offset), configuration.timezone)
    step = timedelta(minutes=step_minutes)
    count = int((end - start) // step)
    rows = []
    for index in range(count):
        if skip_quarters and index in skip_quarters:
            continue
        value = by_quarter[index] if by_quarter and index in by_quarter else energy_mwh
        rows.append(
            ProductionObservation(
                plant=read.plant,
                configuration=configuration,
                measurement_basis=configuration.measurement_basis,
                code_run=configuration.code_run,
                starts_at=start + index * step,
                ends_at=start + (index + 1) * step,
                energy_mwh=Decimal(str(value)),
                quality="valid",
                source="meter",
                recorded_by=read.system.member,
            )
        )
    ProductionObservation.objects.bulk_create(rows)


def _attach_quarter_payload(
    issue: Any,
    day_start: datetime,
    *,
    quarter_energies: dict[int, float] | None = None,
    default_quarter_mwh: float = 1.25,
    quarter_count: int = 96,
) -> None:
    from copy import deepcopy

    assert issue.payloads is not None
    hourly = deepcopy(issue.payloads["60"])
    step = timedelta(minutes=15)
    quarter_payload = deepcopy(hourly)
    quarter_payload["resolution_minutes"] = 15
    quarter_payload["intervals"] = [
        {
            "start": (day_start + idx * step).isoformat(),
            "end": (day_start + (idx + 1) * step).isoformat(),
            "mean_power_mw": (
                quarter_energies[idx]
                if quarter_energies and idx in quarter_energies
                else default_quarter_mwh
            )
            * 4.0,
            "energy_mwh": (
                quarter_energies[idx]
                if quarter_energies and idx in quarter_energies
                else default_quarter_mwh
            ),
            "partial_energy_mwh": (
                quarter_energies[idx]
                if quarter_energies and idx in quarter_energies
                else default_quarter_mwh
            ),
            "coverage_fraction": 1.0,
            "complete": True,
            "quality_flags": [],
        }
        for idx in range(quarter_count)
    ]
    stored_again(
        issue,
        payloads={"15": quarter_payload, "60": hourly},
        outage_scenarios={"15": None, "60": None},
    )


def test_unrounded_scoring_avoids_display_rounding_bias_across_api_and_workbook(
    series_reads: SeriesReads,
) -> None:
    read = series_reads
    mapping = official_mapping(read, MeasurementBasis.NET_EXPORT)
    daylight_hours = range(7, 18)

    # (a) Single-day & multi-day unrounded scores, 71% share, genuine tie, and E1 sub-half-unit tie
    for offset in (-2, -1):
        read.meter(offset, 0, by_hour={h: 1.234 for h in daylight_hours})
        read.issue(
            offset,
            issued_at=_morning(offset),
            power_mw=0,
            by_hour={h: 1.236 for h in daylight_hours},
        )
        official_day(read, mapping, offset, energy={h: Decimal("1.227") for h in daylight_hours})
    # Day -3: genuine tie
    read.meter(-3, 0)
    read.issue(-3, issued_at=_morning(-3), power_mw=1.0)
    official_day(read, mapping, -3, energy=dict.fromkeys(range(24), Decimal("1.0")))
    # Day -4: sub-half-display-unit margin (0.002 vs 0.001 => raw margin 0.001 < 0.005 => E1 tie)
    read.meter(-4, 0, by_hour={h: 1.234 for h in daylight_hours})
    read.issue(-4, issued_at=_morning(-4), power_mw=0, by_hour={h: 1.236 for h in daylight_hours})
    official_day(read, mapping, -4, energy={h: Decimal("1.233") for h in daylight_hours})

    single = read.read("performance", **_range_query(-1, -1))
    [day1] = single["days"]
    plan1 = day1["plan_comparison"]
    assert day1["error_mwh"] == 0.02
    assert single["daily_mae_mwh"] == 0.02
    assert plan1["plan_error_mwh"] == -0.08
    assert day1["interval_mae_mw"] == 0.0
    assert single["interval_mae_mw"] == 0.0
    assert plan1["forecast_hourly_mae_mwh"] == 0.0
    assert plan1["plan_hourly_mae_mwh"] == 0.01
    assert single["plan_comparison"]["forecast_hourly_error_sum_mwh"] == 0.02
    assert single["plan_comparison"]["plan_hourly_error_sum_mwh"] == 0.08
    assert single["plan_comparison"]["forecast_closer_days"] == 1
    assert single["plan_comparison"]["plan_closer_days"] == 0
    assert plan1["hourly_verdict"] == {
        "closer": "forecast",
        "margin_mwh": 0.01,
        "error_reduction_percent": 71,
    }
    assert single["plan_comparison"]["hourly_total_verdict"] == {
        "closer": "forecast",
        "margin_mwh": 0.06,
        "error_reduction_percent": 71,
    }
    # numerics.forecast accumulates 11 * 1.236 as 13.596000000000002,
    # so raw daily margin is 0.054999999999998 -> 0.05.
    assert plan1["daily_verdict"] == {
        "closer": "forecast",
        "margin_mwh": 0.05,
        "error_reduction_percent": 71,
    }

    # Verify Daily comparison and Hourly comparison workbook cells match API on 1.234/1.236/1.227
    p1_wb_resp = read.client.get(
        read.path("performance/export"),
        {
            "start_date": local_day(-1).isoformat(),
            "end_date": local_day(-1).isoformat(),
            "plan_mode": "automatic",
        },
        headers={"Accept-Language": "en"},
    )
    assert p1_wb_resp.status_code == 200
    p1_book = load_workbook(BytesIO(p1_wb_resp.content))
    try:
        daily_row = next(p1_book["Daily comparison"].iter_rows(min_row=2, max_row=2))
        assert [cell.value for cell in daily_row[:10]] == [
            datetime.combine(local_day(-1), time()),
            day1["measured_energy_mwh"],
            day1["predicted_energy_mwh"],
            plan1["planned_energy_mwh"],
            day1["error_mwh"],
            plan1["plan_error_mwh"],
            plan1["forecast_hourly_mae_mwh"],
            plan1["plan_hourly_mae_mwh"],
            plan1["matched_hours"],
            None,
        ]
        assert [cell.value for cell in daily_row[1:9]] == [
            13.57,
            13.60,
            13.50,
            0.02,
            -0.08,
            0.0,
            0.01,
            11,
        ]
        for idx in range(1, 8):
            assert daily_row[idx].number_format == "#,##0.00"
        assert daily_row[8].number_format == "0"
        hourly_rows = {
            row[0].value: row for row in p1_book["Hourly comparison"].iter_rows(min_row=2)
        }
        for hour_num in daylight_hours:
            wb_row = hourly_rows[datetime.combine(local_day(-1), time(hour_num))]
            assert [cell.value for cell in wb_row[2:7]] == [1.234, 1.236, 1.227, 0.002, -0.007]
            for idx in range(2, 7):
                assert wb_row[idx].number_format == "#,##0.000"
    finally:
        p1_book.close()

    two_days = read.read("performance", **_range_query(-2, -1))
    assert two_days["plan_comparison"]["hourly_verdict"] == {
        "closer": "forecast",
        "margin_mwh": 0.01,
        "error_reduction_percent": 71,
    }
    assert two_days["plan_comparison"]["hourly_total_verdict"] == {
        "closer": "forecast",
        "margin_mwh": 0.11,
        "error_reduction_percent": 71,
    }

    four_days = read.read("performance", **_range_query(-4, -1))
    four_summary = four_days["plan_comparison"]
    assert (
        four_summary["forecast_closer_days"],
        four_summary["plan_closer_days"],
        four_summary["equal_days"],
    ) == (2, 0, 2)
    by_date = {d["date"]: d for d in four_days["days"]}
    assert by_date[local_day(-3).isoformat()]["plan_comparison"]["hourly_verdict"] == {
        "closer": "equal",
        "margin_mwh": 0.0,
        "error_reduction_percent": None,
    }
    assert by_date[local_day(-4).isoformat()]["plan_comparison"]["hourly_verdict"] == {
        "closer": "equal",
        "margin_mwh": 0.0,
        "error_reduction_percent": None,
    }

    # (b) Discriminating hourly workbook differences & reduction in deviation
    read.meter(-5, 0, by_hour={12: 0.6054, 13: 0.6054})
    read.issue(-5, issued_at=_morning(-5), power_mw=0, by_hour={12: 2.6756, 13: 2.6754})
    official_day(read, mapping, -5, energy={12: Decimal("2.6744"), 13: Decimal("2.6746")})
    d5 = local_day(-5)
    auto_resp = read.client.get(
        read.path("performance/export"),
        {"start_date": d5.isoformat(), "end_date": d5.isoformat(), "plan_mode": "automatic"},
        headers={"Accept-Language": "en"},
    )
    assert auto_resp.status_code == 200
    auto_book = load_workbook(BytesIO(auto_resp.content))
    try:
        hourly = auto_book["Hourly comparison"]
        rows_by_start = {row[0]: row for row in hourly.iter_rows(min_row=2, values_only=True)}
        h12 = rows_by_start[datetime.combine(d5, time(12))]
        h13 = rows_by_start[datetime.combine(d5, time(13))]
        assert h12[5] == 2.070
        assert h12[6] == 2.069
        assert h13[6] == 2.069
    finally:
        auto_book.close()

    live_resp = read.client.get(
        read.path("performance/export"),
        {"start_date": d5.isoformat(), "end_date": d5.isoformat(), "plan_mode": "live"},
        headers={"Accept-Language": "en"},
    )
    assert live_resp.status_code == 200
    live_book = load_workbook(BytesIO(live_resp.content))
    try:
        plan_sheet = live_book["First KGÜP"]
        plan_rows = {row[0]: row for row in plan_sheet.iter_rows(min_row=2, values_only=True)}
        assert plan_rows[datetime.combine(d5, time(12))][4] == -0.001
        assert plan_rows[datetime.combine(d5, time(13))][4] == -0.001
    finally:
        live_book.close()

    # (c) Plan daily error without pre-rounding: 23*0.01 + 0.175 = 0.405 vs 1.0 => -0.595 => -0.60
    official_day(
        read,
        mapping,
        -6,
        energy=dict.fromkeys(range(24), Decimal("0.01")) | {12: Decimal("0.175")},
    )
    read.meter(-6, 0, by_hour={12: 1.0})
    [d6] = read.compare(-6, -6, plan_mode="automatic")
    assert d6["plan_comparison"]["plan_error_mwh"] == -0.60


def test_quarter_plant_compares_at_quarters_and_preserves_hourly_fallbacks(
    series_reads: SeriesReads,
) -> None:
    read = series_reads
    _set_interval(read, 15)

    # Live quarter day (-1): actual 1.0 MWh/q, forecast 1.25 MWh/q => error 0.25 MWh/q => 1.0 MW MAE
    _quarter_meter(read, -1, Decimal("1.000000"))
    live_issue = read.issue(-1, issued_at=_morning(-1), power_mw=5.0)
    _attach_quarter_payload(live_issue, plan_day_start(read, -1), default_quarter_mwh=1.25)

    live_answer = read.read(
        "performance",
        start_date=local_day(-1).isoformat(),
        end_date=local_day(-1).isoformat(),
    )
    [live_day] = live_answer["days"]
    assert live_day["hours"]
    assert all(
        datetime.fromisoformat(row["end"]) - datetime.fromisoformat(row["start"])
        == timedelta(minutes=15)
        for row in live_day["hours"]
    )
    assert live_answer["comparison_interval_minutes"] == 15
    assert live_day["comparison_interval_minutes"] == 15
    assert live_day["interval_mae_mw"] == 1.0
    assert live_answer["interval_mae_mw"] == 1.0

    # Retrospective quarter day (-2)
    _quarter_meter(read, -2, Decimal("1.000000"))
    retro_issue = read.retrospective(-2, time(9, 50), power_mw=5.0)
    _attach_quarter_payload(retro_issue, plan_day_start(read, -2), default_quarter_mwh=1.25)
    retro_answer = read.read(
        "performance",
        start_date=local_day(-2).isoformat(),
        end_date=local_day(-2).isoformat(),
    )
    assert retro_answer["comparison_interval_minutes"] == 15
    assert retro_answer["days"][0]["interval_mae_mw"] == 1.0

    # Pre-QI "60"-only issue (-3) with quarter production => hourly fallback
    _quarter_meter(read, -3, Decimal("1.000000"))
    read.issue(-3, issued_at=_morning(-3), power_mw=5.0)
    pre_qi = read.read(
        "performance",
        start_date=local_day(-3).isoformat(),
        end_date=local_day(-3).isoformat(),
    )
    assert pre_qi["comparison_interval_minutes"] == 60
    assert all(
        datetime.fromisoformat(row["end"]) - datetime.fromisoformat(row["start"]) == HOUR
        for row in pre_qi["days"][0]["hours"]
    )

    # 30-min production (-4) with "15" issue => hourly fallback (never 30m)
    _quarter_meter(read, -4, Decimal("2.000000"), step_minutes=30)
    half_issue = read.issue(-4, issued_at=_morning(-4), power_mw=5.0)
    _attach_quarter_payload(half_issue, plan_day_start(read, -4), default_quarter_mwh=1.25)
    at_half = read.read(
        "performance",
        start_date=local_day(-4).isoformat(),
        end_date=local_day(-4).isoformat(),
    )
    assert at_half["comparison_interval_minutes"] == 60
    assert all(
        datetime.fromisoformat(row["end"]) - datetime.fromisoformat(row["start"]) == HOUR
        for row in at_half["days"][0]["hours"]
    )


def _expected_daylight_bounds(
    day: date,
    timezone: str,
    latitude: float,
    longitude: float,
    step_minutes: int,
) -> list[tuple[datetime, datetime]]:
    from pyracast.irradiance import local_day_bounds
    from pyracast.solar import daylight_window

    start, end = local_day_bounds(day, timezone)
    windows = [
        (begin.astimezone(UTC), finish.astimezone(UTC))
        for begin, finish in daylight_window(day, timezone, latitude, longitude).windows
    ]
    step = timedelta(minutes=step_minutes)
    bounds: list[tuple[datetime, datetime]] = []
    cursor = start.astimezone(UTC)
    limit = end.astimezone(UTC)
    while cursor < limit:
        nxt = cursor + step
        if any(begin < nxt and finish > cursor for begin, finish in windows):
            bounds.append((cursor, nxt))
        cursor = nxt
    return bounds


def test_mixed_range_scores_at_hours_while_all_quarter_range_scores_at_quarters(
    series_reads: SeriesReads,
) -> None:
    from pyracast.method_forecasts.plan_replay import verified_plan_replays
    from pyracast.plants.performance import production_comparison

    read = series_reads
    _set_interval(read, 15)
    config = read.plant.current_configuration
    assert config is not None

    # Day -3: hourly "60" issue & hourly meter => 1.0 MW hourly error
    read.meter(-3, 4.0)
    read.issue(-3, issued_at=_morning(-3), power_mw=5.0)

    # Day -2: quarter "15" issue & quarter meter => hourly error 3.0 MW, quarter error 4.0 MW
    # Quarter meter: [2.0, 0.0, 2.0, 0.0] = 4.0 MWh/h; Forecast: [1.75]*4 = 7.0 MWh/h
    # Quarter |dP|: [1.0, 7.0, 1.0, 7.0]; hourly |dP| = |7 - 4| = 3.0 MW
    by_q_meter = {
        q: (Decimal("2.000000") if q % 2 == 0 else Decimal("0.000000")) for q in range(96)
    }
    _quarter_meter(read, -2, by_quarter=by_q_meter)
    q_issue_2 = read.issue(-2, issued_at=_morning(-2), power_mw=7.0)
    _attach_quarter_payload(q_issue_2, plan_day_start(read, -2), default_quarter_mwh=1.75)

    expected_h1 = _expected_daylight_bounds(
        local_day(-3), config.timezone, config.latitude, config.longitude, 60
    )
    expected_h2 = _expected_daylight_bounds(
        local_day(-2), config.timezone, config.latitude, config.longitude, 60
    )
    assert expected_h1
    assert expected_h2

    # (a) Direct mixed-range check via production_comparison(..., resolution_minutes=15)
    mixed = production_comparison(
        read.plant,
        verify_plan_replays=verified_plan_replays,
        start_date=local_day(-3),
        end_date=local_day(-2),
        resolution_minutes=15,
    )
    day_m3, day_m2 = mixed["days"]
    assert [(row.start.astimezone(UTC), row.end.astimezone(UTC)) for row in day_m3["hours"]] == (
        expected_h1
    )
    assert [(row.start.astimezone(UTC), row.end.astimezone(UTC)) for row in day_m2["hours"]] == (
        expected_h2
    )
    assert mixed["comparison_interval_minutes"] == 60
    h1 = len(expected_h1)
    h2 = len(expected_h2)
    expected_mixed_mae = rounded_mwh(
        (Decimal(h1) * Decimal("1.0") + Decimal(h2) * Decimal("3.0")) / Decimal(h1 + h2),
        quantum=Decimal("0.01"),
    )
    assert mixed["matched_intervals"] == h1 + h2
    assert mixed["interval_mae_mw"] == expected_mixed_mae

    # HTTP + workbook check on mixed range
    http_mixed = read.read(
        "performance",
        start_date=local_day(-3).isoformat(),
        end_date=local_day(-2).isoformat(),
    )
    assert http_mixed["comparison_interval_minutes"] == 60
    assert http_mixed["matched_intervals"] == h1 + h2
    assert http_mixed["interval_mae_mw"] == expected_mixed_mae
    wb_resp = read.client.get(
        read.path("performance/export"),
        {"start_date": local_day(-3).isoformat(), "end_date": local_day(-2).isoformat()},
        headers={"Accept-Language": "en"},
    )
    assert wb_resp.status_code == 200
    wb = load_workbook(BytesIO(wb_resp.content))
    try:
        assert "Hourly comparison" in wb.sheetnames
    finally:
        wb.close()

    # (b)(i) Settled range rule: quarter day (-2) + missing production day (-1) => 60m
    q_issue_1 = read.issue(-1, issued_at=_morning(-1), power_mw=7.0)
    _attach_quarter_payload(q_issue_1, plan_day_start(read, -1), default_quarter_mwh=1.75)
    pending_range = read.read(
        "performance",
        start_date=local_day(-2).isoformat(),
        end_date=local_day(-1).isoformat(),
    )
    assert pending_range["comparison_interval_minutes"] == 60
    assert pending_range["days"][1]["measured_energy_mwh"] is None
    assert [
        (
            datetime.fromisoformat(row["start"]).astimezone(UTC),
            datetime.fromisoformat(row["end"]).astimezone(UTC),
        )
        for row in pending_range["days"][0]["hours"]
    ] == expected_h2

    # (b)(ii) Settled range rule: quarter day (-2) beside a day without a forecast (-4) => 60m
    _quarter_meter(read, -4, by_quarter=by_q_meter)
    no_forecast_range = read.read(
        "performance",
        start_date=local_day(-4).isoformat(),
        end_date=local_day(-2).isoformat(),
    )
    assert no_forecast_range["comparison_interval_minutes"] == 60
    no_fc_by_date = {d["date"]: d for d in no_forecast_range["days"]}
    assert no_fc_by_date[local_day(-4).isoformat()]["reason"] == "forecast_not_available"
    assert no_fc_by_date[local_day(-4).isoformat()]["hours"] == []
    assert [
        (
            datetime.fromisoformat(row["start"]).astimezone(UTC),
            datetime.fromisoformat(row["end"]).astimezone(UTC),
        )
        for row in no_fc_by_date[local_day(-2).isoformat()]["hours"]
    ] == expected_h2

    # (b)(iii) Add quarter production on Day -1 => 2-day all-quarter range => 15m
    _quarter_meter(read, -1, by_quarter=by_q_meter)
    all_q = read.read(
        "performance",
        start_date=local_day(-2).isoformat(),
        end_date=local_day(-1).isoformat(),
    )
    assert all_q["comparison_interval_minutes"] == 15
    expected_q_errors: list[Decimal] = []
    for offset, d in zip((-2, -1), all_q["days"], strict=True):
        expected_q_bounds = _expected_daylight_bounds(
            local_day(offset), config.timezone, config.latitude, config.longitude, 15
        )
        returned_bounds = [
            (
                datetime.fromisoformat(row["start"]).astimezone(UTC),
                datetime.fromisoformat(row["end"]).astimezone(UTC),
            )
            for row in d["hours"]
        ]
        assert returned_bounds == expected_q_bounds
        day_start = plan_day_start(read, offset).astimezone(UTC)
        day_errors = [
            Decimal("1.0")
            if int((start - day_start) // timedelta(minutes=15)) % 2 == 0
            else Decimal("7.0")
            for start, _ in expected_q_bounds
        ]
        assert d["matched_intervals"] == len(day_errors)
        assert d["interval_mae_mw"] == rounded_mwh(
            sum(day_errors, Decimal(0)) / Decimal(len(day_errors)),
            quantum=Decimal("0.01"),
        )
        expected_q_errors.extend(day_errors)
    assert all_q["matched_intervals"] == len(expected_q_errors)
    assert all_q["interval_mae_mw"] == rounded_mwh(
        sum(expected_q_errors, Decimal(0)) / Decimal(len(expected_q_errors)),
        quantum=Decimal("0.01"),
    )


def test_five_kw_sub_wh_quarter_forecast_agrees_with_hourly_plan_over_http_and_mixed_range(
    series_reads: SeriesReads,
) -> None:
    from pyracast.plants.capacity import Row
    from pyracast.plants.models import LicenceKind, RegimeOrigin, SellerKind
    from pyracast.plants.regime import InitialRegime, declare_initial_regime
    from tests.support.domain import NOW
    from tests.support.method_issues import HISTORY_FROM, enrol_capacity

    read = series_reads
    enrol_capacity(
        read.plant,
        read.system.admin,
        NOW,
        (Row(1, HISTORY_FROM, 0.005, 0.005),),
    )
    declare_initial_regime(
        read.system.member,
        read.plant,
        read.system.region,
        InitialRegime(
            licence_kind=LicenceKind.UNLICENSED,
            seller=SellerKind.INCUMBENT_SUPPLIER,
            feeds_consumer_at_connection_point=False,
        ),
        local_day(-10),
        origin=RegimeOrigin.WORKSPACE,
    )
    _set_interval(read, 15)
    config = read.plant.current_configuration
    assert config is not None
    mapping = official_mapping(read, MeasurementBasis.NET_EXPORT)

    # 4 quarters of 0.000251225 MWh = 0.0010049 MWh/h (unrounded fsum) vs 0.001000 MWh/h actual.
    # Raw difference is 0.0000049 MWh = 0.0049 kWh -> rounds once to 0.00 kWh (0.0 MWh),
    # whereas 1 Wh snapping (0.001005 MWh) would cross midpoint and give 0.01 kWh (0.00001 MWh).
    quarter_val = 0.000251225
    hourly_val = 0.0010049

    # Day -1: hourly meter (hourly fallback on 15-minute plant) + official First KGÜP plan
    read.meter(-1, 0.001000)
    issue_1 = read.issue(-1, issued_at=_morning(-1), power_mw=hourly_val)
    _attach_quarter_payload(issue_1, plan_day_start(read, -1), default_quarter_mwh=quarter_val)
    official_day(read, mapping, -1, energy=dict.fromkeys(range(24), Decimal("0.001000")))

    # Day -2: quarter meter + quarter forecast + official First KGÜP plan
    _quarter_meter(read, -2, Decimal("0.000250"))
    issue_2 = read.issue(-2, issued_at=_morning(-2), power_mw=hourly_val)
    _attach_quarter_payload(issue_2, plan_day_start(read, -2), default_quarter_mwh=quarter_val)
    official_day(read, mapping, -2, energy=dict.fromkeys(range(24), Decimal("0.001000")))

    expected_h1 = _expected_daylight_bounds(
        local_day(-1), config.timezone, config.latitude, config.longitude, 60
    )
    expected_h2 = _expected_daylight_bounds(
        local_day(-2), config.timezone, config.latitude, config.longitude, 60
    )

    # Single day (-1) over HTTP: hourly fallback agrees with "60" and hourly plan at 0.00 kWh
    single = read.read(
        "performance",
        start_date=local_day(-1).isoformat(),
        end_date=local_day(-1).isoformat(),
        plan_mode="automatic",
    )
    assert single["display_units"]["energy"] == "kWh"
    assert single["display_units"]["hourly_decimals"] == 2
    assert single["comparison_interval_minutes"] == 60
    [single_day] = single["days"]
    assert [
        (
            datetime.fromisoformat(r["start"]).astimezone(UTC),
            datetime.fromisoformat(r["end"]).astimezone(UTC),
        )
        for r in single_day["hours"]
    ] == expected_h1
    assert all(row["error_mwh"] == 0.0 for row in single_day["hours"])
    assert single_day["interval_mae_mw"] == 0.0
    assert all(row["forecast_error_mwh"] == 0.0 for row in single_day["plan_comparison"]["hours"])

    # Mixed range (-2 quarter + -1 hourly-fallback): settled to 60m, both days agree with plan
    mixed = read.read(
        "performance",
        start_date=local_day(-2).isoformat(),
        end_date=local_day(-1).isoformat(),
        plan_mode="automatic",
    )
    assert mixed["comparison_interval_minutes"] == 60
    assert mixed["matched_intervals"] == len(expected_h2) + len(expected_h1)
    assert mixed["interval_mae_mw"] == 0.0
    for expected_bounds, day in zip((expected_h2, expected_h1), mixed["days"], strict=True):
        assert [
            (
                datetime.fromisoformat(r["start"]).astimezone(UTC),
                datetime.fromisoformat(r["end"]).astimezone(UTC),
            )
            for r in day["hours"]
        ] == expected_bounds
        assert all(row["error_mwh"] == 0.0 for row in day["hours"])
        assert all(row["forecast_error_mwh"] == 0.0 for row in day["plan_comparison"]["hours"])
        assert day["plan_comparison"]["forecast_hourly_mae_mwh"] == 0.0


def test_berlin_quarter_plant_api_matches_independent_daylight_bounds(
    series_reads: SeriesReads,
) -> None:
    from pyracast.irradiance import local_day_bounds

    read = series_reads
    berlin_tz = "Europe/Berlin"
    berlin_lat = 52.52
    berlin_lon = 13.405
    stored_again(read.system.region, timezone=berlin_tz, latitude=berlin_lat, longitude=berlin_lon)
    config = read.plant.current_configuration
    assert config is not None
    stored_again(config, timezone=berlin_tz, latitude=berlin_lat, longitude=berlin_lon)
    read.plant.refresh_from_db()
    _set_interval(read, 15)

    day = local_day(-1)
    day_start, day_end = local_day_bounds(day, berlin_tz)
    q_count = int((day_end - day_start) // timedelta(minutes=15))
    by_q_meter = {
        q: (Decimal("1.000000") if q % 2 == 0 else Decimal("0.500000")) for q in range(q_count)
    }
    _quarter_meter(read, -1, by_quarter=by_q_meter)
    issue = read.issue(-1, issued_at=day_start - timedelta(hours=13), power_mw=5.0)
    _attach_quarter_payload(issue, day_start, default_quarter_mwh=1.25, quarter_count=q_count)

    expected_bounds = _expected_daylight_bounds(day, berlin_tz, berlin_lat, berlin_lon, 15)
    assert expected_bounds
    expected_errors = [
        Decimal("1.0")
        if int((start - day_start.astimezone(UTC)) // timedelta(minutes=15)) % 2 == 0
        else Decimal("3.0")
        for start, _ in expected_bounds
    ]
    expected_mae = rounded_mwh(
        sum(expected_errors, Decimal(0)) / Decimal(len(expected_errors)),
        quantum=Decimal("0.01"),
    )

    answer = read.read("performance", start_date=day.isoformat(), end_date=day.isoformat())
    assert answer["timezone"] == berlin_tz
    assert answer["comparison_interval_minutes"] == 15
    [berlin_day] = answer["days"]
    returned_bounds = [
        (
            datetime.fromisoformat(row["start"]).astimezone(UTC),
            datetime.fromisoformat(row["end"]).astimezone(UTC),
        )
        for row in berlin_day["hours"]
    ]
    assert returned_bounds == expected_bounds
    assert berlin_day["matched_intervals"] == len(expected_bounds)
    assert answer["matched_intervals"] == len(expected_bounds)
    assert berlin_day["interval_mae_mw"] == expected_mae
    assert answer["interval_mae_mw"] == expected_mae


def test_hourly_plant_with_quarter_production_stays_at_hours(series_reads: SeriesReads) -> None:
    read = series_reads
    assert read.plant.forecast_interval_minutes == 60
    daylight_hours = range(7, 18)

    # (a) Complete day (-1): 96 quarters (0.3085 MWh/q = 1.234 MWh/h in daylight, 0 at night)
    by_q = {
        h * 4 + q: Decimal("0.308500") if h in daylight_hours else Decimal("0.000000")
        for h in range(24)
        for q in range(4)
    }
    _quarter_meter(read, -1, by_quarter=by_q)
    issue1 = read.issue(
        -1, issued_at=_morning(-1), power_mw=0, by_hour={h: 1.236 for h in daylight_hours}
    )
    _attach_quarter_payload(
        issue1,
        plan_day_start(read, -1),
        quarter_energies={
            h * 4 + q: (0.309 if h in daylight_hours else 0.0) for h in range(24) for q in range(4)
        },
    )

    answer = read.read(
        "performance",
        start_date=local_day(-1).isoformat(),
        end_date=local_day(-1).isoformat(),
        plan_mode="automatic",
    )
    [day] = answer["days"]
    assert all(
        datetime.fromisoformat(row["end"]) - datetime.fromisoformat(row["start"]) == HOUR
        for row in day["hours"]
    )
    assert day["error_mwh"] == 0.02
    assert answer["comparison_interval_minutes"] == 60
    assert day["interval_mae_mw"] == 0.0

    export = read.client.get(
        read.path("performance/export"),
        {
            "start_date": local_day(-1).isoformat(),
            "end_date": local_day(-1).isoformat(),
            "plan_mode": "automatic",
        },
        headers={"Accept-Language": "en"},
    )
    assert export.status_code == 200
    book = load_workbook(BytesIO(export.content))
    try:
        assert "Hourly comparison" in book.sheetnames
        daily = book["Daily comparison"]
        assert "Hours compared" in next(daily.iter_rows(min_row=1, max_row=1, values_only=True))
    finally:
        book.close()

    # (b) Incomplete daylight hour (-2): 1 missing quarter in hour 12
    _quarter_meter(read, -2, by_quarter=by_q, skip_quarters={12 * 4 + 2})
    issue2 = read.issue(
        -2, issued_at=_morning(-2), power_mw=0, by_hour={h: 1.236 for h in daylight_hours}
    )
    _attach_quarter_payload(
        issue2,
        plan_day_start(read, -2),
        quarter_energies={
            h * 4 + q: (0.309 if h in daylight_hours else 0.0) for h in range(24) for q in range(4)
        },
    )
    inc = read.read(
        "performance",
        start_date=local_day(-2).isoformat(),
        end_date=local_day(-2).isoformat(),
    )
    [inc_day] = inc["days"]
    noon = plan_day_start(read, -2) + 12 * HOUR
    [noon_row] = [r for r in inc_day["hours"] if datetime.fromisoformat(r["start"]) == noon]
    assert noon_row["measured_energy_mwh"] is None
    assert noon_row["error_mwh"] is None
    assert inc_day["matched_intervals"] == 10
    assert inc_day["error_mwh"] is None
