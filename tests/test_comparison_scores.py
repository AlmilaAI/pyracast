from datetime import datetime, time, timedelta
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
    assert (day["hourly_mae_mwh"], day["matched_hours"], plan["matched_hours"]) == (9.69, 11, 11)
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
    [("0.29", "0.005", 6.68, 5.68), ("0.01", "0.175", 0.41, -0.59)],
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


def test_comparison_rounds_inputs_before_deriving_hourly_errors(series_reads: SeriesReads) -> None:
    read = series_reads
    read.meter(-1, 0.6055)
    read.issue(-1, issued_at=_morning(-1), power_mw=2.6755)
    answer = read.read(
        "performance", start_date=local_day(-1).isoformat(), end_date=local_day(-1).isoformat()
    )
    [day] = answer["days"]
    hour = day["hours"][4]
    assert (hour["measured_energy_mwh"], hour["predicted_energy_mwh"], hour["error_mwh"]) == (
        0.606,
        2.676,
        2.07,
    )
    daily_difference = Decimal(str(day["predicted_energy_mwh"])) - Decimal(
        str(day["measured_energy_mwh"])
    )
    assert Decimal(str(day["error_mwh"])) == daily_difference
    differences = [
        Decimal(str(row["predicted_energy_mwh"])) - Decimal(str(row["measured_energy_mwh"]))
        for row in day["hours"]
    ]
    assert [Decimal(str(row["error_mwh"])) for row in day["hours"]] == differences
    assert Decimal(str(day["hourly_mae_mwh"])) == Decimal("2.07")
    assert answer["hourly_mae_mwh"] == day["hourly_mae_mwh"]
    assert Decimal(str(answer["daily_mae_mwh"])) == abs(daily_difference)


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
    ) == (1, 1, 1)
    assert (summary["compared_hour_days"], summary["compared_plan_days"]) == (4, 3)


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
    assert scored["days"][0]["hourly_mae_mwh"] == 1.0
    assert scored["days"][0]["matched_hours"] > 24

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

    from pyracast.irradiance import local_day_bounds
    from pyracast.method_forecasts.plan_replay import verified_plan_replays
    from pyracast.plants.comparison_figure import comparison_figure
    from pyracast.plants.day_reason import DayReason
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
    assert day["hourly_mae_mwh"] == 0.01
    assert answer["hourly_mae_mwh"] == 0.01
    assert plan["forecast_hourly_mae_mwh"] == 0.01
    assert plan["plan_hourly_mae_mwh"] == 0.00
    assert answer["plan_comparison"]["forecast_hourly_error_sum_mwh"] == 0.11
    assert answer["plan_comparison"]["plan_hourly_error_sum_mwh"] == 0.00
    assert answer["plan_comparison"]["plan_closer_days"] == 1
    assert answer["plan_comparison"]["forecast_closer_days"] == 0
