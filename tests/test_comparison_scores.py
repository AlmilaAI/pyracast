import re
from collections.abc import Collection, Mapping
from copy import deepcopy
from dataclasses import replace as dc_replace
from datetime import UTC, date, datetime, time, timedelta
from decimal import ROUND_HALF_UP, Decimal
from io import BytesIO
from math import copysign
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from django.apps import apps
from django.core.exceptions import ValidationError
from django.db import connection
from django.test.utils import CaptureQueriesContext
from openpyxl import load_workbook

from pyracast.accounts.authorization import Member
from pyracast.local_time import local_day_bounds
from pyracast.metering.models import MarketPrice, PriceSeries
from pyracast.plants.api import OFFICIAL_PLAN_READ
from pyracast.plants.capacity import Row
from pyracast.plants.compared_hours import rounded_mwh
from pyracast.plants.comparison_figure import comparison_figure
from pyracast.plants.day_reason import DayReason
from pyracast.plants.method_outlook import past_method_issue
from pyracast.plants.models import (
    LicenceKind,
    MeasurementBasis,
    ProductionObservation,
    RegimeOrigin,
    SchemeKind,
    SellerKind,
)
from pyracast.plants.operations import set_plant_forecast_interval
from pyracast.plants.performance import plant_production_comparison, production_comparison
from pyracast.plants.plan_source import plan_submission_deadline
from pyracast.plants.production import daylight_window as daylight_of_production
from pyracast.plants.regime import InitialRegime, declare_initial_regime
from pyracast.solar import daylight_window
from pyracast.stored_data import DamagedStoredDataError
from tests.support.domain import NOW
from tests.support.invariants import stored_again
from tests.support.meter_periods import meter_source
from tests.support.method_issues import HISTORY_FROM, enrol_capacity
from tests.support.series_reads import (
    HOUR,
    SeriesReads,
    local_day,
    official_day,
    official_mapping,
    plan_day_start,
    retrospective_plan_issue,
)
from tests.support.series_reads import series_reads_fixture as series_reads_fixture
from tests.support.settlement_snapshots import settlement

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
        read.issue(-3, issued_at=_morning(-3).replace(hour=16, minute=0), power_mw=3)


def _range_query(first: int, last: int = -1) -> dict[str, str]:
    return {
        "start_date": local_day(first).isoformat(),
        "end_date": local_day(last).isoformat(),
    }


def _set_interval(read: SeriesReads, minutes: int) -> None:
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
    curtailed_quarters: Collection[int] = (),
    step_minutes: int = 15,
) -> None:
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
                quality="curtailed" if index in curtailed_quarters else "valid",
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


def _expected_daylight_bounds(
    day: date,
    timezone: str,
    latitude: float,
    longitude: float,
    step_minutes: int,
) -> list[tuple[datetime, datetime]]:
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


def test_range_hourly_totals_add_paired_errors_before_averaging(series_reads: SeriesReads) -> None:
    read = series_reads
    _seed_two_day_hourly_errors(read)

    answer = read.read("performance", **_range_query(-2))
    assert (answer["compared_intervals"], answer["compared_days"]) == (14, 2)
    assert (answer["forecast_error_average_mwh"], answer["plan_error_average_mwh"]) == (8.04, 7.24)
    assert answer["forecast_error_total_mwh"] == 112.55
    assert answer["plan_error_total_mwh"] == 101.39
    assert answer["lower_error"] == "plan"
    pairs = [hour for day in answer["days"] for hour in day["hours"] if hour["scored"]]
    for side, field in (("forecast", "forecast_energy_mwh"), ("plan", "planned_energy_mwh")):
        total = sum(
            (
                abs(Decimal(str(hour[field])) - Decimal(str(hour["actual_energy_mwh"])))
                for hour in pairs
            ),
            Decimal(0),
        )
        mean = Decimal(str(answer[f"{side}_error_average_mwh"]))
        assert Decimal(str(answer[f"{side}_error_total_mwh"])) == total
        assert mean == (total / 14).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        assert mean * 14 != total
    single = read.read("performance", **_range_query(-1))
    assert single["forecast_error_total_mwh"] == 106.55
    assert single["plan_error_total_mwh"] == 99.88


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

    answer = read.read("performance", **_range_query(-2))
    assert answer["compared_intervals"] == 22
    assert (answer["forecast_error_average_mwh"], answer["plan_error_average_mwh"]) == (1.0, 1.0)
    assert answer["forecast_error_total_mwh"] == forecast_total
    assert answer["plan_error_total_mwh"] == plan_total
    assert answer["lower_error"] == (None if forecast_total == plan_total else "plan")


def test_matching_hourly_values_publish_zero_error_totals(series_reads: SeriesReads) -> None:
    read = series_reads
    mapping = official_mapping(read, MeasurementBasis.NET_EXPORT)
    read.meter(-1, 0, by_hour={12: 12})
    read.issue(-1, issued_at=_morning(-1), power_mw=0, by_hour={12: 12})
    official_day(read, mapping, -1)

    answer = read.read("performance", **_range_query(-1))
    assert answer["compared_intervals"] == 11
    assert (answer["forecast_error_average_mwh"], answer["plan_error_average_mwh"]) == (0.0, 0.0)
    assert answer["forecast_error_total_mwh"] == 0.0
    assert answer["plan_error_total_mwh"] == 0.0
    assert answer["lower_error"] is None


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
    wb = load_workbook(BytesIO(response.content))
    try:
        assert wb.sheetnames == ["Days", "Hours", "About"]
        daily, hourly, _about = wb.worksheets
        days_rows = list(daily.iter_rows(values_only=True))
        header_idx = next(idx for idx, row in enumerate(days_rows) if row and row[0] == "Date")
        daily_header = days_rows[header_idx]
        daily_rows = [row for row in days_rows[header_idx + 1 :] if row and row[0] is not None]
        hourly_header, *hourly_rows = hourly.values
        day_column = daily_header.index("Date")
        plan_err_col = daily_header.index("KGÜP hourly error, total (MWh)")
        forecast_err_col = daily_header.index("KGÜP forecast hourly error, total (MWh)")
        compared = {
            day_cell.date()
            for row in daily_rows
            if isinstance(day_cell := row[day_column], datetime)
            and row[plan_err_col] is not None
            and row[forecast_err_col] is not None
        }
        assert compared == {local_day(-2), local_day(-1)}
        start_column = hourly_header.index("Start")
        forecast_column = hourly_header.index("Output \u2212 KGÜP forecast (MWh)")
        plan_column = hourly_header.index("Output \u2212 KGÜP (MWh)")
        paired = [
            (
                start_cell.date(),
                abs(Decimal(str(row[forecast_column]))),
                abs(Decimal(str(row[plan_column]))),
            )
            for row in hourly_rows
            if isinstance(start_cell := row[start_column], datetime)
            and row[forecast_column] is not None
            and row[plan_column] is not None
        ]
        forecast = sum((value for day_date, value, _ in paired if day_date in compared), Decimal(0))
        plan = sum((value for day_date, _, value in paired if day_date in compared), Decimal(0))
        assert (forecast, plan) == (Decimal("112.55"), Decimal("101.39"))
    finally:
        wb.close()
    answer = read.read("performance", **query)
    assert answer["compared_days"] == 2
    assert Decimal(str(answer["forecast_error_total_mwh"])) == forecast
    assert Decimal(str(answer["plan_error_total_mwh"])) == plan


def test_rounding_uses_half_away_from_zero_and_preserves_large_values() -> None:
    assert rounded_mwh(2.675) == 2.68
    assert rounded_mwh(0.605) == 0.61
    assert rounded_mwh(-2.675) == -2.68
    assert rounded_mwh(1e308) == 1e308
    assert rounded_mwh(Decimal("2e308")) is None
    assert rounded_mwh(float("inf")) is None
    assert rounded_mwh(Decimal("NaN")) is None
    assert rounded_mwh(None) is None
    zero = rounded_mwh(-0.001)
    assert zero == 0.0
    assert isinstance(zero, float)
    assert copysign(1, zero) == 1


def test_a_row_adds_up_while_averages_come_from_unrounded_values(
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
    assert (hour["actual_energy_mwh"], hour["forecast_energy_mwh"], hour["forecast_error_mwh"]) == (
        0.605,
        2.676,
        -2.071,
    )
    assert Decimal(str(day["forecast_error_average_mwh"])) == Decimal("2.07")
    assert answer["forecast_error_average_mwh"] == day["forecast_error_average_mwh"]
    export = read.client.get(
        read.path("performance/export"),
        _range_query(-1, -1),
        headers={"Accept-Language": "en"},
    )
    wb = load_workbook(BytesIO(export.content))
    try:
        assert wb["Hours"]["F6"].value == -2.071
    finally:
        wb.close()


def test_the_closer_side_of_a_row_follows_its_shown_differences(series_reads: SeriesReads) -> None:
    read = series_reads
    mapping = official_mapping(read, MeasurementBasis.NET_EXPORT)
    noon, afternoon = 12, 13
    read.meter(-1, 0, by_hour={noon: 1.0004, afternoon: 1.0004})
    read.issue(-1, issued_at=_morning(-1), power_mw=0, by_hour={noon: 1.0026, afternoon: 1.0026})
    official_day(read, mapping, -1, energy={noon: Decimal("0.9970"), afternoon: Decimal("0.9980")})
    [day] = read.read("performance", **_range_query(-1, -1))["days"]
    shown = [
        (hour["forecast_error_mwh"], hour["plan_error_mwh"], hour["lower_error"])
        for hour in day["hours"]
        if hour["actual_energy_mwh"]
    ]
    assert shown == [(-0.003, 0.003, None), (-0.003, 0.002, "plan")]
    # 0.0022 + 0.0022 against 0.0034 + 0.0024
    assert (day["forecast_error_total_mwh"], day["plan_error_total_mwh"]) == (0.0, 0.01)


def test_opposite_tenth_mwh_differences_count_as_equal(series_reads: SeriesReads) -> None:
    read = series_reads
    mapping = official_mapping(read, MeasurementBasis.NET_EXPORT)
    read.meter(-1, 0, by_hour={12: 0.20})
    read.issue(-1, issued_at=_morning(-1), power_mw=0, by_hour={12: 0.30})
    official_day(read, mapping, -1, energy={12: Decimal("0.10")})

    answer = read.read("performance")
    [day] = answer["days"]
    [hour] = [row for row in day["hours"] if row["actual_energy_mwh"] == 0.20]
    assert hour["forecast_error_mwh"] == -0.10
    assert hour["plan_error_mwh"] == 0.10
    assert hour["lower_error"] is None
    assert day["forecast_error_total_mwh"] == day["plan_error_total_mwh"] == 0.10
    assert day["forecast_error_average_mwh"] == day["plan_error_average_mwh"] == 0.01
    assert day["lower_error"] is None
    assert answer["lower_error"] is None


def test_paired_period_keeps_the_other_days_own_evidence_in_excel(
    series_reads: SeriesReads,
) -> None:
    read = series_reads
    configuration = read.plant.current_configuration
    assert configuration is not None
    conn = meter_source(read.plant, read.system.member)
    mapping = official_mapping(read, MeasurementBasis.NET_EXPORT)
    for offset in (-2, -1):
        settlement(
            conn,
            configuration,
            local_day(offset),
            source_kind="realtime_generation",
            identity={"id": 2, "eic": "40X000000000001R", "name": "Plant"},
        )
        retrospective_plan_issue(read, offset, time(8, 50), power_mw=5)
    settlement(conn, configuration, local_day(-1), hours=range(12))
    official_day(read, mapping, -2, energy=dict.fromkeys(range(24), 7))
    query = _range_query(-2)
    answer = read.read("performance", **query)
    paired, single = answer["days"]
    assert paired["plan_state"] == "paired"
    assert single["plan_error_total_mwh"] is None
    assert answer["compared_days"] == 1
    assert answer["evidence"] == paired["evidence"]
    assert paired["evidence"]["provisional"] == "all"
    assert single["evidence"]["provisional"] == "some"
    assert (
        paired["evidence"]["calculated_afterwards_days"]
        == single["evidence"]["calculated_afterwards_days"]
        == 1
    )
    for language, yes, partial, afterwards in (
        ("en", "Yes", "Partly provisional", "Model forecast"),
        ("tr", "Evet", "K\u0131smen geçici üretim", "Model tahmini"),
    ):
        response = read.client.get(
            read.path("performance/export"), query, headers={"Accept-Language": language}
        )
        assert response.status_code == 200
        book = load_workbook(BytesIO(response.content))
        try:
            first, second = list(book.worksheets[0].values)[1:]
            assert first[-2] == yes
            assert second[-2] == partial
            assert first[1] == second[1] == afterwards
        finally:
            book.close()


@pytest.mark.parametrize(("language", "yes"), [("en", "Yes"), ("tr", "Evet")])
def test_provisional_production_follows_effective_measurements_in_api_and_excel(
    series_reads: SeriesReads,
    language: str,
    yes: str,
) -> None:
    read = series_reads
    configuration = read.plant.current_configuration
    assert configuration is not None
    conn = meter_source(read.plant, read.system.member)
    for offset in (-4, -3, -1):
        settlement(
            conn,
            configuration,
            local_day(offset),
            source_kind="realtime_generation",
            identity={"id": 2, "eic": "40X000000000001R", "name": "Plant"},
        )
    settlement(conn, configuration, local_day(-3), hours=range(12))
    settlement(conn, configuration, local_day(-2))
    for offset in (-4, -3, -2):
        read.issue(offset)

    answer = read.read("performance", **_range_query(-4, -1))
    days = answer["days"]
    assert [day["provisional_production"] for day in days] == ["all", "some", "none", "all"]
    assert answer["all_provisional"] is False
    assert all(row["forecast_energy_mwh"] is None for row in days[-1]["hours"])
    response = read.client.get(
        read.path("performance/export"),
        _range_query(-4, -1),
        headers={"Accept-Language": language},
    )
    assert response.status_code == 200
    wb = load_workbook(BytesIO(response.content))
    try:
        daily, hourly, _about = wb.worksheets
        days_rows = list(daily.iter_rows(values_only=True))
        header_idx = next(
            idx for idx, row in enumerate(days_rows) if row and row[0] in ("Date", "Tarih")
        )
        day_headers = days_rows[header_idx]
        prov_col = day_headers.index("Provisional" if language == "en" else "Geçici")
        daily_flags = [
            row[prov_col] for row in days_rows[header_idx + 1 :] if row and row[0] is not None
        ]
        assert daily_flags == [
            yes,
            "Partly provisional" if language == "en" else "K\u0131smen geçici üretim",
            None,
            yes,
        ]
        assert answer["evidence"]["provisional"] == "some"
        assert days[-1]["evidence"]["provisional"] == "none"
        hour_headers = [str(c.value or "") for c in hourly[1]]
        h_prov_col = hour_headers.index("Provisional" if language == "en" else "Geçici")
        rows = list(hourly.iter_rows(min_row=2, values_only=True))
        assert len(rows) == sum(len(day["hours"]) for day in days)
        for row in rows:
            start = row[1]
            assert isinstance(start, datetime)
            day_d = start.date()
            provisional = day_d in {local_day(-4), local_day(-1)} or (
                day_d == local_day(-3) and start.hour >= 12
            )
            assert row[h_prov_col] == (yes if provisional else None)
    finally:
        wb.close()


@pytest.mark.parametrize(
    ("first", "last", "expected"),
    [
        (-4, -1, (None, "incomplete_or_invalid_day", None, "production_not_in_yet")),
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
    scope = (read.system.tenant.pk, read.system.region.pk, read.plant.pk)
    member = Member(read.system.member)
    baseline = production_comparison(read.plant, start_date=day, end_date=day)
    plant_baseline = plant_production_comparison(member, *scope, start_date=day, end_date=day)

    _set_interval(read, 15)
    fallback = production_comparison(read.plant, start_date=day, end_date=day)
    plant_fallback = plant_production_comparison(member, *scope, start_date=day, end_date=day)
    assert fallback == dc_replace(baseline, evaluated_at=fallback.evaluated_at)
    assert plant_fallback == dc_replace(plant_baseline, evaluated_at=plant_fallback.evaluated_at)
    assert not [r for r in caplog.records if "forecast_read_fault" in r.getMessage()]


def test_comparison_scores_quarter_issue_with_quarter_production_and_refuses_30(
    series_reads: SeriesReads,
) -> None:
    read = series_reads
    _set_interval(read, 15)
    day = local_day(-1)
    start, _ = local_day_bounds(day, read.system.region.timezone)
    _quarter_meter(read, -1, Decimal("1.000000"))
    issue = read.issue(-1, issued_at=_morning(-1), power_mw=5.0)
    _attach_quarter_payload(issue, start, default_quarter_mwh=1.25)

    scored = production_comparison(read.plant, start_date=day, end_date=day)
    assert scored.compared_days == 1
    assert scored.comparison_interval_minutes == 15
    # 0.25 MWh per quarter (NOT x4 MW!)
    assert scored.days[0].forecast_error_average_mwh == Decimal("0.25")
    assert scored.days[0].compared_intervals > 24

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
    read = series_reads
    _set_interval(read, asked)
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
        assert fig.energy_mwh == pytest.approx(55.0)
        assert fig.reason is None
        assert [r for r in caplog.records if "forecast_read_fault" in r.getMessage()] == []

        compared = production_comparison(read.plant, start_date=day, end_date=day)
        [day_row] = compared.days
        assert day_row.reason is None
        assert day_row.compared_intervals > 0

        with pytest.raises(DamagedStoredDataError) as damaged:
            past_method_issue(issue, resolution_minutes=asked)
        assert damaged.value.fault == "ValueError"
        caplog.clear()
        as_issued = read.client.get(
            read.path("forecast"),
            {"date": day.isoformat(), "resolution_minutes": str(asked), "as_issued": "true"},
        )
        assert as_issued.status_code == 400
        assert as_issued.json()["code"] == "invalid_request"
    else:
        assert fig.energy_mwh is None
        assert fig.reason == DayReason.INVALID_FORECAST_DATA
        assert fig.resolution_minutes is None
        assert fig.intervals == ()

        caplog.clear()
        compared = production_comparison(read.plant, start_date=day, end_date=day)
        [day_row] = compared.days
        assert day_row.reason == DayReason.INVALID_FORECAST_DATA
        assert day_row.compared_intervals == 0


@pytest.mark.parametrize("grid", [False, True])
def test_one_curtailed_quarter_leaves_out_its_whole_hour_at_either_resolution(
    series_reads: SeriesReads,
    grid: bool,
) -> None:
    from pyracast.incidents.operations import save_incident

    read = series_reads
    noon = plan_day_start(read, -1) + 12 * HOUR
    _quarter_meter(read, -1, by_quarter={49: 0.1}, curtailed_quarters=set() if grid else {49})
    if grid:
        save_incident(
            Member(read.system.member),
            read.system.tenant.pk,
            read.system.region.pk,
            read.plant.pk,
            kind="grid",
            title="",
            notes="",
            starts_at=noon + timedelta(minutes=20),
            ends_at=noon + timedelta(minutes=25),
            effect="grid_limit",
            stations_out=[],
            available_dc_mw=None,
            grid_limit_mw=25,
        )
    issue = read.issue(-1, issued_at=_morning(-1), power_mw=5.0)
    _attach_quarter_payload(issue, plan_day_start(read, -1), default_quarter_mwh=1.25)

    for minutes, intervals, error in ((15, 4, 0.25), (60, 1, 1.0)):
        _set_interval(read, minutes)
        result = production_comparison(read.plant, start_date=local_day(-1), end_date=local_day(-1))
        assert result.comparison_interval_minutes == minutes
        [day] = result.days
        left_out = [row for row in day.hours if row.curtailed]
        if grid:
            assert not left_out
            assert sum(row.outage for row in day.hours) == 1
            assert day.compared_intervals == len(day.hours)
            continue
        assert [row.scored for row in left_out] == [False] * intervals
        assert (left_out[0].start, left_out[-1].end) == (noon, noon + HOUR)
        assert day.compared_intervals == len(day.hours) - intervals
        assert day.forecast_error_average_mwh == Decimal(str(error))


def test_a_quarter_plant_marks_the_hour_that_earned_nothing_once(series_reads: SeriesReads) -> None:
    read = series_reads
    declare_initial_regime(
        read.system.member,
        read.plant,
        read.system.region,
        InitialRegime(LicenceKind.LICENSED, SellerKind.SELF, scheme=SchemeKind.MARKET),
        local_day(-10),
        origin=RegimeOrigin.WORKSPACE,
    )
    _set_interval(read, 15)
    _quarter_meter(read, -1)
    issue = read.issue(-1, issued_at=_morning(-1), power_mw=5.0)
    start = plan_day_start(read, -1)
    _attach_quarter_payload(issue, start)
    MarketPrice.objects.bulk_create(
        MarketPrice(
            series=PriceSeries.DAY_AHEAD,
            starts_at=start + hour * HOUR,
            publication=1,
            price=0 if hour == 12 else Decimal("0.01"),
            first_seen_at=NOW,
        )
        for hour in range(24)
    )

    shown = read.forecast(-1, 15)
    answer = read.read("performance", **_range_query(-1))

    assert shown["result"]["resolution_minutes"] == 15
    # A licensed plant files its plan by the hour, so its days are compared by the hour.
    assert answer["comparison_interval_minutes"] == 60
    compared = [row["start"] for row in answer["days"][0]["hours"] if row.get("zero_price")]
    for marked in (shown["zero_price_hours"], compared):
        assert [datetime.fromisoformat(moment) for moment in marked] == [start + 12 * HOUR]


def test_a_second_read_of_the_same_days_works_out_no_sunrise_again(
    series_reads: SeriesReads,
) -> None:
    read = series_reads
    for offset in (-2, -1):
        read.meter(offset)
        read.issue(offset)
    first = read.compare(-2, -1)
    worked_out = daylight_of_production.cache_info().misses

    assert read.compare(-2, -1) == first
    assert daylight_of_production.cache_info().misses == worked_out


def test_quarter_plant_compares_at_quarters_without_x4_and_preserves_hourly_fallbacks(
    series_reads: SeriesReads,
) -> None:
    read = series_reads
    _set_interval(read, 15)

    # Live quarter day (-1): actual 1.0 MWh/q, forecast 1.25 MWh/q => 0.25 MWh/q (NOT 1.0 MW!)
    _quarter_meter(read, -1, Decimal("1.000000"))
    live_issue = read.issue(-1, issued_at=_morning(-1), power_mw=5.0)
    _attach_quarter_payload(live_issue, plan_day_start(read, -1), default_quarter_mwh=1.25)

    live_answer = read.read("performance", **_range_query(-1, -1))
    [live_day] = live_answer["days"]
    assert live_answer["comparison_interval_minutes"] == 15
    assert live_day["forecast_error_average_mwh"] == 0.25
    assert live_answer["forecast_error_average_mwh"] == 0.25
    assert all(
        datetime.fromisoformat(row["end"]) - datetime.fromisoformat(row["start"])
        == timedelta(minutes=15)
        for row in live_day["hours"]
    )

    # Retrospective quarter day (-2)
    _quarter_meter(read, -2, Decimal("1.000000"))
    retro_issue = read.retrospective(-2, time(9, 50), power_mw=5.0)
    _attach_quarter_payload(retro_issue, plan_day_start(read, -2), default_quarter_mwh=1.25)
    retro_answer = read.read("performance", **_range_query(-2, -2))
    assert retro_answer["comparison_interval_minutes"] == 15
    assert retro_answer["days"][0]["forecast_error_average_mwh"] == 0.25

    # Pre-QI "60"-only issue (-3) with quarter production => hourly fallback
    _quarter_meter(read, -3, Decimal("1.000000"))
    read.issue(-3, issued_at=_morning(-3), power_mw=5.0)
    pre_qi = read.read("performance", **_range_query(-3, -3))
    assert pre_qi["comparison_interval_minutes"] == 60
    assert all(
        datetime.fromisoformat(row["end"]) - datetime.fromisoformat(row["start"]) == HOUR
        for row in pre_qi["days"][0]["hours"]
    )

    # 30-min production (-4) with "15" issue => hourly fallback (never 30m)
    _quarter_meter(read, -4, Decimal("2.000000"), step_minutes=30)
    half_issue = read.issue(-4, issued_at=_morning(-4), power_mw=5.0)
    _attach_quarter_payload(half_issue, plan_day_start(read, -4), default_quarter_mwh=1.25)
    at_half = read.read("performance", **_range_query(-4, -4))
    assert at_half["comparison_interval_minutes"] == 60
    assert all(
        datetime.fromisoformat(row["end"]) - datetime.fromisoformat(row["start"]) == HOUR
        for row in at_half["days"][0]["hours"]
    )


def test_mixed_range_scores_at_hours_while_all_quarter_and_default_behind_pending_stay_15m(
    series_reads: SeriesReads,
) -> None:
    read = series_reads
    _set_interval(read, 15)
    config = read.plant.current_configuration
    assert config is not None

    # Day -3: hourly "60" issue & hourly meter => 1.0 MWh/h error
    read.meter(-3, 4.0)
    read.issue(-3, issued_at=_morning(-3), power_mw=5.0)

    # Day -2: quarter "15" issue & meter [2, 0, 2, 0] = 4 MWh/h vs [1.75]*4 = 7 MWh/h
    # Quarter |err|: [0.25, 1.75, 0.25, 1.75] (avg 1.0 MWh/q); hourly |err| = |7 - 4| = 3.0 MWh/h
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

    # Explicit mixed range (-3 hourly + -2 quarter) displays at 60m across API & workbook
    mixed = production_comparison(read.plant, start_date=local_day(-3), end_date=local_day(-2))
    day_m3, day_m2 = mixed.days
    assert [(row.start.astimezone(UTC), row.end.astimezone(UTC)) for row in day_m3.hours] == (
        expected_h1
    )
    assert [(row.start.astimezone(UTC), row.end.astimezone(UTC)) for row in day_m2.hours] == (
        expected_h2
    )
    assert mixed.comparison_interval_minutes == 60
    h1, h2 = len(expected_h1), len(expected_h2)
    assert mixed.compared_intervals == h1 + h2
    expected_avg = rounded_mwh(
        (Decimal(h1) * Decimal("1") + Decimal(h2) * Decimal("3")) / Decimal(h1 + h2),
        quantum=Decimal("0.01"),
    )
    http_mixed = read.read("performance", **_range_query(-3, -2))
    assert http_mixed["comparison_interval_minutes"] == 60
    assert http_mixed["compared_intervals"] == h1 + h2
    assert http_mixed["forecast_error_average_mwh"] == expected_avg
    for expected_bounds, day_json in zip(
        (expected_h1, expected_h2), http_mixed["days"], strict=True
    ):
        assert [
            (
                datetime.fromisoformat(row["start"]).astimezone(UTC),
                datetime.fromisoformat(row["end"]).astimezone(UTC),
            )
            for row in day_json["hours"]
        ] == expected_bounds
    wb_resp = read.client.get(
        read.path("performance/export"),
        _range_query(-3, -2),
        headers={"Accept-Language": "en"},
    )
    assert wb_resp.status_code == 200
    wb = load_workbook(BytesIO(wb_resp.content))
    try:
        assert wb.sheetnames == ["Days", "Hours", "About"]
    finally:
        wb.close()

    # Yesterday (-1) is pending production_not_in_yet while D-2 is 15m ->
    # default range returns D-2 at 15m, while explicit (-2..-1) falls back to 60m.
    expected_q2 = _expected_daylight_bounds(
        local_day(-2), config.timezone, config.latitude, config.longitude, 15
    )
    q2_start = plan_day_start(read, -2)
    q2_errs = [
        Decimal("0.25") if int((qs - q2_start).total_seconds() // 900) % 2 == 0 else Decimal("1.75")
        for qs, _ in expected_q2
    ]
    expected_q2_avg = rounded_mwh(
        sum(q2_errs, Decimal(0)) / Decimal(len(q2_errs)), quantum=Decimal("0.01")
    )
    q_issue_1 = read.issue(-1, issued_at=_morning(-1), power_mw=7.0)
    _attach_quarter_payload(q_issue_1, plan_day_start(read, -1), default_quarter_mwh=1.75)
    default_range = read.read("performance")
    assert default_range["start_date"] == default_range["end_date"] == local_day(-2).isoformat()
    assert default_range["comparison_interval_minutes"] == 15
    assert default_range["compared_intervals"] == len(expected_q2)
    assert default_range["forecast_error_average_mwh"] == expected_q2_avg
    assert [
        (
            datetime.fromisoformat(row["start"]).astimezone(UTC),
            datetime.fromisoformat(row["end"]).astimezone(UTC),
        )
        for row in default_range["days"][0]["hours"]
    ] == expected_q2

    pending_range = read.read("performance", **_range_query(-2, -1))
    assert pending_range["comparison_interval_minutes"] == 60
    assert pending_range["days"][1]["reason"] == "production_not_in_yet"
    assert [
        (
            datetime.fromisoformat(row["start"]).astimezone(UTC),
            datetime.fromisoformat(row["end"]).astimezone(UTC),
        )
        for row in pending_range["days"][0]["hours"]
    ] == expected_h2

    # Quarter day (-2) beside a day without a forecast (-4) falls back to 60m with exact UTC bounds.
    _quarter_meter(read, -4, by_quarter=by_q_meter)
    no_forecast_range = read.read("performance", **_range_query(-4, -2))
    assert no_forecast_range["comparison_interval_minutes"] == 60
    no_fc_by_date = {d["date"]: d for d in no_forecast_range["days"]}
    assert no_fc_by_date[local_day(-4).isoformat()]["reason"] == "forecast_not_available"
    assert no_fc_by_date[local_day(-4).isoformat()]["compared_intervals"] == 0
    assert [
        (
            datetime.fromisoformat(row["start"]).astimezone(UTC),
            datetime.fromisoformat(row["end"]).astimezone(UTC),
        )
        for row in no_fc_by_date[local_day(-2).isoformat()]["hours"]
    ] == expected_h2

    # Adding quarter production on -1 makes (-2..-1) an all-quarter 15m range (exact bounds & avg)
    _quarter_meter(read, -1, by_quarter=by_q_meter)
    expected_q1 = _expected_daylight_bounds(
        local_day(-1), config.timezone, config.latitude, config.longitude, 15
    )
    q1_start = plan_day_start(read, -1)
    q1_errs = [
        Decimal("0.25") if int((qs - q1_start).total_seconds() // 900) % 2 == 0 else Decimal("1.75")
        for qs, _ in expected_q1
    ]
    expected_all_q_avg = rounded_mwh(
        sum([*q2_errs, *q1_errs], Decimal(0)) / Decimal(len(q2_errs) + len(q1_errs)),
        quantum=Decimal("0.01"),
    )
    all_q = read.read("performance", **_range_query(-2, -1))
    assert all_q["comparison_interval_minutes"] == 15
    assert all_q["compared_intervals"] == len(expected_q2) + len(expected_q1)
    assert all_q["forecast_error_average_mwh"] == expected_all_q_avg
    for expected_q_bounds, day_json in zip((expected_q2, expected_q1), all_q["days"], strict=True):
        assert [
            (
                datetime.fromisoformat(row["start"]).astimezone(UTC),
                datetime.fromisoformat(row["end"]).astimezone(UTC),
            )
            for row in day_json["hours"]
        ] == expected_q_bounds
        assert day_json["compared_intervals"] == len(expected_q_bounds)


def test_five_kw_sub_wh_quarter_forecast_agrees_with_hourly_plan_over_http(
    series_reads: SeriesReads,
) -> None:
    read = series_reads
    enrol_capacity(read.plant, read.system.admin, NOW, (Row(1, HISTORY_FROM, 0.005, 0.005),))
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
    mapping = official_mapping(read, MeasurementBasis.NET_EXPORT)
    quarter_val = 0.000251225
    hourly_val = 0.0010049
    read.meter(-1, 0.001000)
    issue_1 = read.issue(-1, issued_at=_morning(-1), power_mw=hourly_val)
    _attach_quarter_payload(issue_1, plan_day_start(read, -1), default_quarter_mwh=quarter_val)
    official_day(read, mapping, -1, energy=dict.fromkeys(range(24), Decimal("0.001000")))

    single = read.read("performance", **_range_query(-1, -1))
    assert single["display_units"]["energy"] == "kWh"
    assert single["display_units"]["hourly_decimals"] == 2
    assert (single["forecast_error_share"], single["plan_error_share"]) == (0.005, 0)
    assert single["comparison_interval_minutes"] == 60
    assert single["plan_state"] == "paired"
    assert all(row["forecast_error_mwh"] == 0.0 for row in single["days"][0]["hours"])


def test_berlin_dst_23h_and_25h_days_score_exact_utc_keys(series_reads: SeriesReads) -> None:
    # Spring-forward (23h) and autumn-fallback (25h) in Europe/Berlin score exact UTC keys.
    read = series_reads
    berlin_tz = "Europe/Berlin"
    berlin_lat = 52.52
    berlin_lon = 13.405
    stored_again(read.system.region, timezone=berlin_tz, latitude=berlin_lat, longitude=berlin_lon)
    config = read.plant.current_configuration
    assert config is not None
    stored_again(config, timezone=berlin_tz, latitude=berlin_lat, longitude=berlin_lon)
    read.plant.refresh_from_db()

    today = local_day(0)
    for dst_day, expected_day_hours in ((date(2026, 3, 29), 23), (date(2026, 10, 25), 25)):
        offset = (dst_day - today).days
        day_start, day_end = local_day_bounds(dst_day, berlin_tz)
        hour_count = int((day_end - day_start) // HOUR)
        assert hour_count == expected_day_hours
        ProductionObservation.objects.bulk_create(
            ProductionObservation(
                plant=read.plant,
                configuration=config,
                measurement_basis=config.measurement_basis,
                code_run=config.code_run,
                starts_at=day_start + idx * HOUR,
                ends_at=day_start + (idx + 1) * HOUR,
                energy_mwh=Decimal("4.000000"),
                quality="valid",
                source="meter",
                recorded_by=read.system.member,
            )
            for idx in range(hour_count)
        )
        read.issue(offset, issued_at=day_start - 13 * HOUR, power_mw=6.0)
        expected_bounds = _expected_daylight_bounds(dst_day, berlin_tz, berlin_lat, berlin_lon, 60)
        answer = read.read(
            "performance", start_date=dst_day.isoformat(), end_date=dst_day.isoformat()
        )
        [dst_out] = answer["days"]
        returned_bounds = [
            (
                datetime.fromisoformat(r["start"]).astimezone(UTC),
                datetime.fromisoformat(r["end"]).astimezone(UTC),
            )
            for r in dst_out["hours"]
        ]
        assert returned_bounds == expected_bounds
        assert len(set(returned_bounds)) == len(expected_bounds)
        assert dst_out["compared_intervals"] == len(expected_bounds)
        assert dst_out["forecast_error_average_mwh"] == 2.0


def test_berlin_quarter_plant_api_matches_independent_daylight_bounds(
    series_reads: SeriesReads,
) -> None:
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

    today = local_day(0)
    for target_day in (local_day(-1), date(2026, 3, 29), date(2026, 10, 25)):
        offset = (target_day - today).days
        day_start, day_end = local_day_bounds(target_day, berlin_tz)
        q_count = int((day_end - day_start) // timedelta(minutes=15))
        by_q_meter = {
            q: (Decimal("1.000000") if q % 2 == 0 else Decimal("0.500000")) for q in range(q_count)
        }
        _quarter_meter(read, offset, by_quarter=by_q_meter)
        issue = read.issue(offset, issued_at=day_start - timedelta(hours=13), power_mw=5.0)
        _attach_quarter_payload(issue, day_start, default_quarter_mwh=1.25, quarter_count=q_count)

        expected_bounds = _expected_daylight_bounds(
            target_day, berlin_tz, berlin_lat, berlin_lon, 15
        )
        assert expected_bounds
        expected_errors = [
            Decimal("0.25")
            if int((start - day_start.astimezone(UTC)) // timedelta(minutes=15)) % 2 == 0
            else Decimal("0.75")
            for start, _ in expected_bounds
        ]
        expected_total = rounded_mwh(sum(expected_errors, Decimal(0)), quantum=Decimal("0.01"))
        expected_avg = rounded_mwh(
            sum(expected_errors, Decimal(0)) / Decimal(len(expected_errors)),
            quantum=Decimal("0.01"),
        )

        answer = read.read(
            "performance", start_date=target_day.isoformat(), end_date=target_day.isoformat()
        )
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
        assert len(set(returned_bounds)) == len(expected_bounds)
        assert berlin_day["compared_intervals"] == len(expected_bounds)
        assert answer["compared_intervals"] == len(expected_bounds)
        assert berlin_day["forecast_error_total_mwh"] == expected_total
        assert answer["forecast_error_total_mwh"] == expected_total
        assert berlin_day["forecast_error_average_mwh"] == expected_avg
        assert answer["forecast_error_average_mwh"] == expected_avg


def test_hourly_plant_with_quarter_production_stays_at_hours(series_reads: SeriesReads) -> None:
    read = series_reads
    assert read.plant.forecast_interval_minutes == 60
    daylight_hours = range(7, 18)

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

    answer = read.read("performance", **_range_query(-1, -1))
    [day] = answer["days"]
    assert all(
        datetime.fromisoformat(row["end"]) - datetime.fromisoformat(row["start"]) == HOUR
        for row in day["hours"]
    )
    assert day["forecast_error_total_mwh"] == 0.02
    assert answer["comparison_interval_minutes"] == 60
    assert day["forecast_error_average_mwh"] == 0.0

    # Incomplete daylight hour (-2): 1 missing quarter in hour 12 -> 10 compared hours, reason=None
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
    inc = read.read("performance", **_range_query(-2, -2))
    [inc_day] = inc["days"]
    noon = plan_day_start(read, -2) + 12 * HOUR
    [noon_row] = [r for r in inc_day["hours"] if datetime.fromisoformat(r["start"]) == noon]
    assert noon_row["actual_energy_mwh"] is None
    assert noon_row["forecast_error_mwh"] is None
    assert noon_row["scored"] is False
    assert inc_day["compared_intervals"] == 10
    assert inc_day["reason"] is None


def test_a_perfect_day_total_does_not_hide_large_hourly_misses(
    series_reads: SeriesReads,
) -> None:
    read = series_reads
    zone = ZoneInfo(read.system.region.timezone)
    day = local_day(-1)
    daylight = dict.fromkeys(range(7, 18), 20.0)
    read.meter(-1, 0.0, by_hour=daylight)
    # Older, and closer hour by hour: +1 on 10:00 and 11:00 -> hourly L1 = 2.
    slot_older = datetime.combine(local_day(-2), time(8, 50), zone)
    read.issue(-1, issued_at=slot_older, power_mw=0.0, by_hour=daylight | {10: 21.0, 11: 21.0})
    # The one that stood: +5 on 10:00, -5 on 11:00 -> day total error 0, hourly L1 = 10.
    slot_standing = datetime.combine(local_day(-2), time(9, 50), zone)
    standing = read.issue(
        -1, issued_at=slot_standing, power_mw=0.0, by_hour=daylight | {10: 25.0, 11: 15.0}
    )

    [compared] = read.compare(-1, -1)
    assert datetime.fromisoformat(compared["forecast_slot_at"]) == slot_standing
    assert compared["forecast_error_total_mwh"] == pytest.approx(10.0)
    shown = read.forecast(-1)
    assert shown["selection"]["forecast_id"] == standing.pk
    assert day == date.fromisoformat(compared["date"])


def test_an_incomplete_forecast_is_not_compared_and_nothing_falls_back_across_1530(
    series_reads: SeriesReads,
) -> None:
    read = series_reads
    zone = ZoneInfo(read.system.region.timezone)
    daylight = dict.fromkeys(range(7, 18), 20.0)

    # (a) The standing forecast lacks a compared hour: the day says so and takes no older one.
    read.meter(-1, 0.0, by_hour=daylight)
    slot_b = datetime.combine(local_day(-2), time(8, 50), zone)
    read.issue(-1, issued_at=slot_b, power_mw=0.0, by_hour=dict.fromkeys(range(7, 18), 23.0))
    slot_a = datetime.combine(local_day(-2), time(9, 50), zone)
    read.issue(-1, issued_at=slot_a, power_mw=0.0, by_hour=daylight, missing_hour_energy=10)
    [incomplete] = read.compare(-1, -1)
    assert incomplete["forecast_slot_at"] is None
    assert incomplete["reason"] == "invalid_forecast_data"
    assert incomplete["compared_intervals"] == 0
    assert all(hour["forecast_energy_mwh"] is None for hour in incomplete["hours"])

    # (b) Of two forecasts within 1 Wh of each other the newest stands.
    daylight_small = dict.fromkeys(range(7, 18), 0.4)
    read.meter(-3, 0.0, by_hour=daylight_small)
    slot_older = datetime.combine(local_day(-4), time(8, 50), zone)
    read.issue(-3, issued_at=slot_older, power_mw=0.0, by_hour=daylight_small | {10: 0.5, 11: 0.3})
    slot_newer = datetime.combine(local_day(-4), time(9, 50), zone)
    read.issue(
        -3,
        issued_at=slot_newer,
        power_mw=0.0,
        by_hour=daylight_small | {10: 0.3, 11: 0.3 + 1e-9},
    )
    [tied] = read.compare(-3, -3)
    assert datetime.fromisoformat(tied["forecast_slot_at"]) == slot_newer

    # (c) Past plan day with only a post-15:30 forecast (or 14:50 published at 15:34):
    # no fallback across 15:30 on Comparison, Forecast online or saved days.
    declare_initial_regime(
        read.system.member,
        read.plant,
        read.system.region,
        InitialRegime(licence_kind=LicenceKind.LICENSED, seller=SellerKind.SELF),
        local_day(-10),
        origin=RegimeOrigin.WORKSPACE,
    )
    read.meter(-4, 0.0, by_hour=daylight)
    read.issue(
        -4,
        issued_at=datetime.combine(local_day(-5), time(17, 50), zone),
        power_mw=0.0,
        by_hour=daylight,
    )
    read.meter(-5, 0.0, by_hour=daylight)
    read.issue(
        -5,
        slot_at=datetime.combine(local_day(-6), time(14, 50), zone),
        issued_at=datetime.combine(local_day(-6), time(15, 34), zone),
        power_mw=0.0,
        by_hour=daylight,
    )
    for offset in (-4, -5):
        [day_out] = read.compare(offset, offset)
        assert day_out["forecast_slot_at"] is None
        assert day_out["reason"] == "forecast_not_available"
        online = read.forecast(offset)
        assert online["result"] is None
        assert online["retrospective"] is None
        assert online["unavailable_reason"] == "forecast_unavailable"
        saved = {d["date"]: d for d in read.read("days")["forecast"]}[local_day(offset).isoformat()]
        assert saved["freshness"] == "missing"
        assert saved["unavailable_reason"] == "forecast_unavailable"
        assert saved["issue"] is None


def test_unlicensed_quarter_plant_uses_kwh_without_x4_and_default_day_keeps_missing_hour(
    series_reads: SeriesReads,
) -> None:
    read = series_reads
    _set_interval(read, 15)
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
    # (a) Every daylight quarter misses by 0.001 MWh (1 kWh); no x4 (4 kW) anywhere.
    _quarter_meter(read, -2, Decimal("0.010000"))
    issue_m2 = read.issue(-2, issued_at=_morning(-2), power_mw=0.044)
    _attach_quarter_payload(issue_m2, plan_day_start(read, -2), default_quarter_mwh=0.011)

    ans_m2 = read.read("performance", **_range_query(-2, -2))
    assert ans_m2["display_units"]["energy"] == "kWh"
    assert ans_m2["comparison_interval_minutes"] == 15
    assert ans_m2["forecast_error_average_mwh"] == pytest.approx(0.001)

    export = read.client.get(
        read.path("performance/export"),
        _range_query(-2, -2),
        headers={"Accept-Language": "en"},
    )
    assert export.status_code == 200
    wb = load_workbook(BytesIO(export.content))
    try:
        assert wb.sheetnames == ["Days", "15 minutes", "About"]
        all_cells = [
            cell
            for sheet in wb.worksheets
            for row in sheet.iter_rows(values_only=True)
            for cell in row
        ]
        assert not any(isinstance(cell, str) and re.search(r"\bkW\b", cell) for cell in all_cells)
        assert not any(cell == 4 or cell == 4.0 for cell in all_cells)
    finally:
        wb.close()

    # (b) Default range (start_date is None): yesterday has 1 missing hour (total_mwh is None)
    # while D-2 is complete -> default range still selects yesterday.
    _quarter_meter(
        read, -1, Decimal("0.010000"), skip_quarters={12 * 4, 12 * 4 + 1, 12 * 4 + 2, 12 * 4 + 3}
    )
    issue_m1 = read.issue(-1, issued_at=_morning(-1), power_mw=0.044)
    _attach_quarter_payload(issue_m1, plan_day_start(read, -1), default_quarter_mwh=0.011)
    default = read.read("performance")
    assert default["end_date"] == local_day(-1).isoformat()
    assert default["days"][0]["date"] == local_day(-1).isoformat()
    assert default["days"][0]["reason"] is None
    assert default["compared_intervals"] == 38


def test_shown_value_tie_rule_marks_neither_side_on_equal_displayed_values(
    series_reads: SeriesReads,
) -> None:
    read = series_reads
    mapping = official_mapping(read, MeasurementBasis.NET_EXPORT)
    # (a) Per-hour tie at hourly_quantum = 0.001: 10.0004 vs 9.9996 both display as 10.000.
    read.meter(-1, 0.0)
    read.issue(-1, issued_at=_morning(-1), power_mw=0.0, by_hour={12: 10.0004})
    official_day(read, mapping, -1, energy={12: Decimal("9.9996")})
    ans_a = read.read("performance", **_range_query(-1, -1))
    noon_a = plan_day_start(read, -1) + 12 * HOUR
    [hour_a] = [
        h for h in ans_a["days"][0]["hours"] if datetime.fromisoformat(h["start"]) == noon_a
    ]
    assert hour_a["lower_error"] is None

    # (b)(i) Card tie at summary_quantum = 0.01 on 1 scored hour: 10.004 vs 9.996 -> 10.00 / 10.00.
    read.meter(-2, 0.0)
    start_m2 = plan_day_start(read, -2)
    ProductionObservation.objects.filter(
        plant=read.plant, starts_at__gte=start_m2, starts_at__lt=start_m2 + 24 * HOUR
    ).exclude(starts_at=start_m2 + 12 * HOUR).delete()
    read.issue(-2, issued_at=_morning(-2), power_mw=0.0, by_hour={12: 10.004})
    official_day(read, mapping, -2, energy={12: Decimal("9.996")})
    ans_bi = read.read("performance", **_range_query(-2, -2))
    assert ans_bi["days"][0]["lower_error"] is None
    assert ans_bi["lower_error"] is None

    # (b)(ii) Card tie at summary_quantum = 0.01 on 2 scored hours: 10.002 vs 9.998 per hour
    # -> total 20.004 (20.00) vs 19.996 (20.00), avg 10.00 vs 10.00.
    read.meter(-3, 0.0)
    start_m3 = plan_day_start(read, -3)
    ProductionObservation.objects.filter(
        plant=read.plant, starts_at__gte=start_m3, starts_at__lt=start_m3 + 24 * HOUR
    ).exclude(starts_at__in=[start_m3 + 12 * HOUR, start_m3 + 13 * HOUR]).delete()
    read.issue(-3, issued_at=_morning(-3), power_mw=0.0, by_hour={12: 10.002, 13: 10.002})
    official_day(read, mapping, -3, energy={12: Decimal("9.998"), 13: Decimal("9.998")})
    ans_bii = read.read("performance", **_range_query(-3, -3))
    assert ans_bii["days"][0]["lower_error"] is None
    assert ans_bii["lower_error"] is None

    # (b)(iii) Two-column tie-break: 2 scored hours, total rounds to 0.01 for both (0.009 vs 0.011),
    # average rounds to 0.00 vs 0.01 -> forecast wins!
    read.meter(-4, 0.0)
    start_m4 = plan_day_start(read, -4)
    ProductionObservation.objects.filter(
        plant=read.plant, starts_at__gte=start_m4, starts_at__lt=start_m4 + 24 * HOUR
    ).exclude(starts_at__in=[start_m4 + 12 * HOUR, start_m4 + 13 * HOUR]).delete()
    read.issue(-4, issued_at=_morning(-4), power_mw=0.0, by_hour={12: 0.0045, 13: 0.0045})
    official_day(read, mapping, -4, energy={12: Decimal("0.0055"), 13: Decimal("0.0055")})
    ans_biii = read.read("performance", **_range_query(-4, -4))
    assert ans_biii["forecast_error_total_mwh"] == ans_biii["plan_error_total_mwh"] == 0.01
    assert ans_biii["forecast_error_average_mwh"] == 0.0
    assert ans_biii["plan_error_average_mwh"] == 0.01
    assert ans_biii["lower_error"] == "forecast"
    assert ans_biii["evidence"]["per_interval"]
    assert ans_biii["evidence"]["gap_mwh"] == 0.01
    assert ans_bii["evidence"]["gap_mwh"] == 0


def test_licensed_plan_comparison_queries_stay_constant_between_7_and_30_days(
    series_reads: SeriesReads,
) -> None:
    # Bounded SQL queries on 7d vs 30d range with official KGÜP link and forecast versions.
    version_model = apps.get_model("plants", "MethodIssueVersion")
    read = series_reads
    declare_initial_regime(
        read.system.member,
        read.plant,
        read.system.region,
        InitialRegime(licence_kind=LicenceKind.LICENSED, seller=SellerKind.SELF),
        local_day(-35),
        origin=RegimeOrigin.WORKSPACE,
    )
    mapping = official_mapping(read, MeasurementBasis.NET_EXPORT)
    for offset in range(-30, 0):
        day = local_day(offset)
        deadline = plan_submission_deadline(day)
        read.meter(offset, 20.0)
        official_day(read, mapping, offset, energy={h: Decimal("22") for h in range(7, 18)})
        issue = read.issue(offset, issued_at=deadline - timedelta(hours=5), power_mw=21.0)
        version_model.objects.create(
            issue=issue,
            plant=read.plant,
            capacity=issue.capacity,
            version_number=1,
            call_fingerprint=f"{abs(offset):064x}",
            day_fingerprint=f"{abs(offset) + 64:064x}",
            incident_revision_ids=[],
            reason="outage_record",
            calculated_at=deadline - timedelta(hours=1),
            committed_at=deadline - timedelta(minutes=30),
            inputs=issue.inputs,
            diagnostics=issue.diagnostics,
            payloads=issue.payloads,
            steps=issue.steps,
            stages=issue.stages,
        )

    with CaptureQueriesContext(connection) as q7:
        res7 = production_comparison(
            read.plant,
            official_plan_read=OFFICIAL_PLAN_READ,
            start_date=local_day(-7),
            end_date=local_day(-1),
        )
    with CaptureQueriesContext(connection) as q30:
        res30 = production_comparison(
            read.plant,
            official_plan_read=OFFICIAL_PLAN_READ,
            start_date=local_day(-30),
            end_date=local_day(-1),
        )
    assert res7.compared_days == 7
    assert res30.compared_days == 30
    assert len(q30) == len(q7), f"Queries grew from {len(q7)} (7d) to {len(q30)} (30d)"


def test_comparison_edge_branches_and_fault_guards(series_reads: SeriesReads) -> None:
    from pyracast.epias import TIMEZONE as MARKET_ZONE
    from pyracast.incidents.operations import save_incident
    from pyracast.plants.comparison_figure import Figure, parse_figure_intervals
    from pyracast.plants.performance import _day_has_usable_actual
    from pyracast.plants.production import NativeProductionDay

    read = series_reads
    day_m1 = local_day(-1)
    start_m1 = plan_day_start(read, -1)

    # Usable actual with no daylight windows returns False.
    assert _day_has_usable_actual(NativeProductionDay(day_m1, (), None, False, ())) is False

    # parse_figure_intervals skips wrong-step items and rejects negative or overlapping intervals.
    mixed_fig = Figure(
        energy_mwh=None,
        resolution_minutes=60,
        intervals=(
            {
                "start": start_m1.isoformat(),
                "end": (start_m1 + timedelta(minutes=30)).isoformat(),
                "energy_mwh": 1.0,
            },
            {
                "start": (start_m1 + HOUR).isoformat(),
                "end": (start_m1 + 2 * HOUR).isoformat(),
                "energy_mwh": 2.0,
            },
        ),
    )
    assert len(parse_figure_intervals(read.plant.pk, day_m1, mixed_fig, target_minutes=60)) == 1
    neg_fig = Figure(
        energy_mwh=None,
        resolution_minutes=60,
        intervals=(
            {
                "start": start_m1.isoformat(),
                "end": (start_m1 + HOUR).isoformat(),
                "energy_mwh": -1.0,
            },
        ),
    )
    assert parse_figure_intervals(read.plant.pk, day_m1, neg_fig, target_minutes=60) == {}
    overlap_fig = Figure(
        energy_mwh=None,
        resolution_minutes=60,
        intervals=(
            {
                "start": start_m1.isoformat(),
                "end": (start_m1 + HOUR).isoformat(),
                "energy_mwh": 1.0,
            },
            {
                "start": (start_m1 + timedelta(minutes=30)).isoformat(),
                "end": (start_m1 + timedelta(minutes=90)).isoformat(),
                "energy_mwh": 1.0,
            },
        ),
    )
    assert parse_figure_intervals(read.plant.pk, day_m1, overlap_fig, target_minutes=60) == {}

    # Outage on D-10 while querying D-1 exercises empty overlay_records on performance & days.
    outage_start = plan_day_start(read, -10) + 10 * HOUR
    save_incident(
        Member(read.system.member),
        read.system.tenant.pk,
        read.system.region.pk,
        read.plant.pk,
        kind="grid",
        title="Outage",
        notes="",
        starts_at=outage_start,
        ends_at=outage_start + 2 * HOUR,
        effect="plant_stopped",
        stations_out=[],
        available_dc_mw=None,
    )
    official_mapping(read, MeasurementBasis.NET_EXPORT)
    read.meter(-1, 10.0)
    # Delayed forecast: slot_at < 15:30 on D-1, issued_at >= 15:30 -> excluded from pre-15:30 pool.
    delayed_slot = datetime.combine(local_day(-2), time(13, 50), MARKET_ZONE)
    delayed_issued = datetime.combine(local_day(-2), time(15, 40), MARKET_ZONE)
    read.issue(-1, slot_at=delayed_slot, issued_at=delayed_issued, power_mw=9.0)
    delayed = read.read("performance", **_range_query(-1, -1))
    assert delayed["days"][0]["reason"] == "forecast_not_available"
    assert read.read("days")["forecast"]

    # A forecast that stood with empty intervals -> invalid_forecast_data.
    read.meter(-2, 10.0)
    corrupt_slot = datetime.combine(local_day(-3), time(9, 50), MARKET_ZONE)
    corrupt = read.issue(-2, slot_at=corrupt_slot, issued_at=corrupt_slot, power_mw=9.0)
    assert corrupt.payloads is not None
    bad_payloads = deepcopy(corrupt.payloads)
    bad_payloads["60"]["intervals"] = []
    stored_again(corrupt, payloads=bad_payloads)
    unreadable = read.read("performance", **_range_query(-2, -2))
    assert unreadable["days"][0]["reason"] == "invalid_forecast_data"


def test_error_share_uses_scored_totals_handles_zero_outages_and_quarters(
    series_reads: SeriesReads,
) -> None:
    from pyracast.incidents.operations import save_incident

    read = series_reads
    # Day -2: actual 10 MWh/h, forecast 12 MWh/h across 11 daylight hours -> 22/110 = 0.200
    # Day -1: actual 50 MWh/h, forecast 51 MWh/h with a stopped hour -> 60/550
    # Range: 82/660 -> 0.124 (not average of daily shares)
    read.meter(-2, 10.0)
    read.issue(-2, issued_at=_morning(-2), power_mw=12.0)
    read.meter(-1, 50.0)
    read.issue(-1, issued_at=_morning(-1), power_mw=51.0)
    outage_start = plan_day_start(read, -1) + 12 * HOUR
    save_incident(
        Member(read.system.member),
        read.system.tenant.pk,
        read.system.region.pk,
        read.plant.pk,
        kind="grid",
        title="Noon stop",
        notes="",
        starts_at=outage_start,
        ends_at=outage_start + HOUR,
        effect="plant_stopped",
        stations_out=[],
        available_dc_mw=None,
    )
    # Day -3: zero measured production across all scored hours -> share is None.
    read.meter(-3, 0.0)
    read.issue(-3, issued_at=_morning(-3), power_mw=3.0)

    ranged = read.read("performance", **_range_query(-2, -1))
    assert ranged["plan_state"] == "none"
    assert ranged["forecast_error_share"] == pytest.approx(0.124)
    day_m2, day_m1 = ranged["days"]
    assert day_m2["forecast_error_share"] == pytest.approx(0.2)
    assert day_m1["compared_intervals"] == 11
    assert day_m1["forecast_error_share"] == pytest.approx(0.109)

    zero_day = read.read("performance", **_range_query(-3, -3))
    assert zero_day["plan_state"] == "none"
    assert zero_day["forecast_error_average_mwh"] == pytest.approx(3.0)
    assert zero_day["forecast_error_share"] is None
    assert zero_day["days"][0]["forecast_error_share"] is None

    # 15-minute plant: actual 1.0 MWh/q, forecast 1.0315 MWh/q -> 0.0315 rounds half-up to 0.032.
    _set_interval(read, 15)
    _quarter_meter(read, -4, Decimal("1.000000"))
    q_issue = read.issue(-4, issued_at=_morning(-4), power_mw=4.126)
    _attach_quarter_payload(q_issue, plan_day_start(read, -4), default_quarter_mwh=1.0315)
    quarter = read.read("performance", **_range_query(-4, -4))
    assert quarter["comparison_interval_minutes"] == 15
    assert quarter["forecast_error_share"] == pytest.approx(0.032)
    assert quarter["days"][0]["forecast_error_share"] == pytest.approx(0.032)


def test_shares_use_joint_hours_and_each_month_chooses_its_own_days(
    series_reads: SeriesReads,
) -> None:
    from pyracast.metering.models import OfficialScheduleHour

    read = series_reads
    mapping = official_mapping(read, MeasurementBasis.NET_EXPORT)
    read.meter(-1, 0, by_hour={11: 2, 12: 8, 13: 30})
    read.issue(-1, issued_at=_morning(-1), power_mw=0, by_hour={11: 4, 12: 6})
    official_day(read, mapping, -1, energy={11: 1, 12: 9})
    start = plan_day_start(read, -1)
    OfficialScheduleHour.objects.filter(snapshot__mapping=mapping).exclude(
        interval_start__in=[start + h * HOUR for h in (11, 12)]
    ).delete()
    read.meter(-9, 20)
    read.issue(-9, issued_at=_morning(-9), power_mw=21)
    read.meter(-10, 8)
    official_day(read, mapping, -10, energy=dict.fromkeys(range(24), 6))
    answer = read.read("performance", **_range_query(-10))
    october, november = answer["months"]
    for row in (answer, november, answer["days"][-1]):
        assert (row["forecast_error_share"], row["plan_error_share"]) == (0.4, 0.2)
        assert row["compared_intervals"] == 2
    assert (october["start_date"], october["end_date"]) == ("2026-10-30", "2026-10-31")
    assert (october["compared_days"], october["requested_days"]) == (1, 2)
    assert (october["forecast_error_share"], october["plan_error_share"]) == (0.05, None)
    assert answer["days"][0]["plan_error_share"] == 0.25
    assert answer["compared_days"] == 1


def test_hidden_daily_production_counts_towards_the_period(series_reads: SeriesReads) -> None:
    read = series_reads
    mapping = official_mapping(read, MeasurementBasis.NET_EXPORT)
    for offset, actual in ((-3, 0.459), (-2, 0.46), (-1, 1)):
        read.meter(offset, actual)
        read.issue(offset, issued_at=_morning(offset), power_mw=3)
        official_day(read, mapping, offset, energy=dict.fromkeys(range(24), 1))
    answer = read.read("performance", **_range_query(-3))
    low, edge, high = answer["days"]
    for row in (low, edge):
        assert row["forecast_error_share"] is row["plan_error_share"] is None
    assert (high["forecast_error_share"], high["plan_error_share"]) == (2, 0)
    assert (answer["forecast_error_share"], answer["plan_error_share"]) == (3.69, 0.563)


def test_confirmed_stop_keeps_error_and_coverage_without_diluting_exposure(
    series_reads: SeriesReads,
) -> None:
    from pyracast.incidents.operations import save_incident

    read = series_reads
    enrol_capacity(read.plant, read.system.admin, NOW, (Row(1, HISTORY_FROM, 10, 10),))
    mapping = official_mapping(read, MeasurementBasis.NET_EXPORT)
    official_day(read, mapping, -1, energy={7: 1, 15: Decimal("0.7"), 16: Decimal("0.7")})
    read.meter(-1, 0, by_hour={15: 0.7, 16: 0.7})
    read.issue(-1, issued_at=_morning(-1), power_mw=0.77)
    start = plan_day_start(read, -1)
    ProductionObservation.objects.filter(plant=read.plant, starts_at=start + 17 * HOUR).delete()
    save_incident(
        Member(read.system.member),
        read.system.tenant.pk,
        read.system.region.pk,
        read.plant.pk,
        kind="grid",
        title="",
        notes="",
        starts_at=start + 7 * HOUR,
        ends_at=start + 15 * HOUR,
        effect="plant_stopped",
        stations_out=[],
        available_dc_mw=None,
    )
    answer = read.read("performance", **_range_query(-1))
    assert answer["compared_intervals"] == 10
    assert answer["forecast_error_total_mwh"] == 0.14
    assert (answer["forecast_error_share"], answer["plan_error_share"]) == (0.1, 0.714)
    result = production_comparison(
        read.plant,
        official_plan_read=OFFICIAL_PLAN_READ,
        start_date=local_day(-1),
        end_date=local_day(-1),
    )
    assert result.days[0].exposure_mwh == Decimal("0.10")
    assert result.compared_production_mwh == Decimal("1.40")


def test_plan_only_months_cross_new_year_and_use_dated_capacity(series_reads: SeriesReads) -> None:
    read = series_reads
    first, last = date(2025, 12, 31), date(2026, 1, 1)
    offsets = [(day - local_day(0)).days for day in (first, last)]
    enrol_capacity(
        read.plant,
        read.system.admin,
        NOW,
        (
            Row(1, last, 2, 10, inverter_capacity_mw=8),
            Row(2, date(2026, 1, 2), 2, 20),
        ),
    )
    mapping = official_mapping(read, MeasurementBasis.NET_EXPORT, first_offset=offsets[0])
    for offset, actual in zip(offsets, (0.04, 0.06), strict=True):
        read.meter(offset, actual)
        official_day(read, mapping, offset, energy=dict.fromkeys(range(24), Decimal("0.08")))
    answer = read.read("performance", **_range_query(*offsets))
    december, january = answer["months"]
    assert december["start_date"] == december["end_date"] == first.isoformat()
    assert january["start_date"] == january["end_date"] == last.isoformat()
    assert december["plan_error_share"] is None
    assert january["plan_error_share"] == 0.333
    assert answer["forecast_error_share"] is None
    assert answer["plan_error_share"] == 0.6
    assert answer["compared_days"] == 2


def test_no_capacity_uses_half_a_summary_step_only(series_reads: SeriesReads) -> None:
    read = series_reads
    mapping = official_mapping(read, MeasurementBasis.NET_EXPORT)
    for offset, actual in ((-2, 0.005), (-1, 0.006)):
        read.meter(offset, 0, by_hour={12: actual})
        official_day(read, mapping, offset, energy={12: 0})
    enrol_capacity(read.plant, read.system.admin, NOW, ())
    first, second = read.compare(-2, -1)
    assert first["plan_error_share"] is None
    assert second["plan_error_share"] == 1
