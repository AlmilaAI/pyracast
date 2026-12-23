import json
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from math import isfinite
from typing import Any, NoReturn
from zoneinfo import ZoneInfo

import pytest
from django.contrib.auth.models import User
from django.core.exceptions import ValidationError
from django.db import connection
from django.test import Client
from django.test.utils import CaptureQueriesContext

from pyracast.accounts.models import Membership, Tenant
from pyracast.method_forecasts.plan_replay import verified_plan_replays
from pyracast.plants.api import OFFICIAL_PLAN_READ
from pyracast.plants.models import MeasurementBasis, Plant
from pyracast.plants.performance import production_comparison
from pyracast.regions.models import Region
from tests.support.domain import NOW, System
from tests.support.plant_operations import make_plant
from tests.support.series_reads import (
    SeriesReads,
    local_day,
    official_day,
    official_mapping,
)
from tests.support.series_reads import series_reads_fixture as series_reads_fixture

pytestmark = pytest.mark.django_db(transaction=True)
FIRST = date(2026, 11, 3)


def _path(system: System, plant: Plant) -> str:
    return (
        f"/api/tenants/{system.tenant.pk}/regions/{system.region.pk}/plants/{plant.pk}/performance/"
    )


def test_the_comparison_keeps_its_access_rules_and_date_range(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = make_plant(monkeypatch)
    client, path = Client(), _path(system, plant)
    day = (NOW.date() - timedelta(days=1)).isoformat()

    anonymous = client.get(path)
    assert anonymous.status_code == 401
    outsider = User.objects.create_user("outsider")
    Membership.objects.create(user=outsider, tenant=Tenant.objects.create(name="Other"))
    client.force_login(outsider)
    denied = client.get(path)
    assert denied.status_code == 403
    client.force_login(system.member)
    default = client.get(path).json()
    assert (default["start_date"], default["end_date"], default["requested_days"]) == (day, day, 1)
    refused = client.get(
        path, {"start_date": (FIRST - timedelta(days=366)).isoformat(), "end_date": day}
    )
    assert refused.status_code == 400
    assert set(refused.json()["fields"]) == {"start_date"}
    for query in (
        {"start_date": "bad"},
        {"data_source": ""},
        {"data_source": ["unknown", "satellite"]},
        {"data_source": "estimated_actuals"},
        {"comparison": "archived_forecast"},
        {"plan_mode": "mixed"},
        {"issuance_cutoff": "06:00"},
        {"daylight_only": "true"},
        {"start_date": day},
    ):
        response = client.get(path, query)
        assert (response.status_code, response.json()["code"]) == (400, "invalid_request")
    Region.objects.filter(pk=plant.region_id).update(deleted_at=NOW)
    deleted = client.get(path)
    assert deleted.status_code == 404
    for first, last in (
        (FIRST, FIRST - timedelta(days=1)),
        (NOW.date(), NOW.date()),
    ):
        with pytest.raises(ValidationError):
            production_comparison(plant, start_date=first, end_date=last)


def test_default_comparison_uses_yesterday_in_the_plant_timezone(
    series_reads: SeriesReads, monkeypatch: pytest.MonkeyPatch
) -> None:
    late_in_utc = NOW.replace(hour=22)
    monkeypatch.setattr("pyracast.plants.performance.timezone.now", lambda: late_in_utc)

    answer = series_reads.read("performance")
    plant_yesterday = local_day(0).isoformat()
    assert (answer["start_date"], answer["end_date"]) == (plant_yesterday, plant_yesterday)


@pytest.mark.parametrize(
    ("newer", "expected"),
    [
        ("no_meter", -3),
        ("no_forecast", -3),
        ("partial", -3),
        ("damaged", -3),
        ("zero", -2),
        ("different_time", -3),
    ],
)
def test_undated_comparison_returns_the_latest_day_scored_at_the_requested_time(
    series_reads: SeriesReads, newer: str, expected: int
) -> None:
    read = series_reads
    zone = ZoneInfo(read.system.binding.timezone)
    old_slot = datetime.combine(local_day(-4), time(8, 50), zone)
    new_slot = datetime.combine(local_day(-3), time(9, 50), zone)
    read.issue(-3, issued_at=old_slot)
    read.meter(-3)
    if newer != "no_forecast":
        read.issue(-2, issued_at=new_slot, partial=newer == "partial", damage=newer == "damaged")
    if newer != "no_meter":
        read.meter(-2, energy_mwh=0 if newer == "zero" else 20)
    query = {"forecast_time": "08:50"} if newer == "different_time" else {}

    with CaptureQueriesContext(connection) as undated_queries:
        response = read.client.get(read.path("performance"), query)
    day = local_day(expected).isoformat()
    assert response.status_code == 200, response.content
    answer = response.json()
    assert (answer["start_date"], answer["end_date"]) == (day, day)
    assert (answer["requested_days"], answer["compared_days"]) == (1, 1)
    assert answer["forecast_times"] == ["08:50" if expected == -3 else "09:50"]
    dated = read.read("performance", start_date=day, end_date=day, **query)
    assert answer == dated
    with CaptureQueriesContext(connection) as week_queries:
        read.read(
            "performance",
            start_date=local_day(-7).isoformat(),
            end_date=local_day(-1).isoformat(),
            **query,
        )
    assert len(undated_queries) <= len(week_queries)


def test_undated_comparison_counts_the_plan_only_for_the_scored_day(
    series_reads: SeriesReads,
) -> None:
    read = series_reads
    zone = ZoneInfo(read.system.binding.timezone)
    read.issue(-3, issued_at=datetime.combine(local_day(-4), time(9, 50), zone), power_mw=12)
    read.meter(-3, energy_mwh=10)
    mapping = official_mapping(read, MeasurementBasis.NET_EXPORT)
    official_day(read, mapping, -3, energy={h: Decimal("14") for h in range(7, 18)})
    official_day(read, mapping, -2, energy={h: Decimal("18") for h in range(7, 18)})
    day = local_day(-3).isoformat()

    answer = read.read("performance")
    dated = read.read("performance", start_date=day, end_date=day)

    assert [entry["date"] for entry in answer["days"]] == [day]
    assert answer["days"][0]["reason"] is None
    assert answer["days"][0]["plan_state"] == "paired"
    assert answer["plan_state"] == "paired"
    assert answer["compared_days"] == 1
    assert answer["compared_intervals"] == 11
    assert answer == dated


def test_undated_comparison_falls_back_to_yesterday_when_only_an_older_day_matches(
    series_reads: SeriesReads,
) -> None:
    read = series_reads
    read.issue(-8)
    read.meter(-8)
    older = read.compare(-8, -8)
    assert older[0]["reason"] is None
    answer = read.read("performance")
    yesterday = local_day(-1).isoformat()
    assert (answer["start_date"], answer["end_date"]) == (yesterday, yesterday)
    assert (answer["requested_days"], answer["compared_days"]) == (1, 0)


def test_undated_comparison_validates_forecast_time_on_the_fallback_day(
    series_reads: SeriesReads,
) -> None:
    read = series_reads
    day = local_day(-1).isoformat()
    zone = ZoneInfo(read.system.binding.timezone)
    read.issue(-2, issued_at=datetime.combine(local_day(-3), time(8, 50), zone))
    read.meter(-1)
    query = {"forecast_time": "08:50"}

    undated = read.client.get(read.path("performance"), query)
    dated = read.client.get(read.path("performance"), query | {"start_date": day, "end_date": day})

    assert undated.status_code == dated.status_code == 400
    assert undated.json() == dated.json()
    assert set(undated.json()["fields"]) == {"forecast_time"}


@pytest.mark.parametrize(
    ("first", "last", "count"),
    [
        ("2020-01-01", "2020-01-02", 2),
        ("2023-03-01", "2024-02-29", 366),
        ("2023-03-01", "2024-03-01", None),
        ("2024-02-29", "2025-02-28", 366),
        ("2024-02-29", "2025-03-01", None),
        ("2025-01-01", "2025-12-31", 365),
        ("2025-01-01", "2026-01-01", None),
    ],
)
def test_comparison_validates_a_calendar_year_of_inclusive_past_dates(
    series_reads: SeriesReads, first: str, last: str, count: int | None
) -> None:
    response = series_reads.client.get(
        series_reads.path("performance"), {"start_date": first, "end_date": last}
    )
    if count is None:
        assert response.status_code == 400
        assert set(response.json()["fields"]) == {"start_date"}
    else:
        assert response.status_code == 200
        result = response.json()
        assert (result["start_date"], result["end_date"], result["requested_days"]) == (
            first,
            last,
            count,
        )


@pytest.mark.parametrize("days", [10, 365])
def test_comparison_has_a_fixed_query_budget(series_reads: SeriesReads, days: int) -> None:
    read = series_reads
    for offset in range(-10, 0):
        read.meter(offset)
        if offset < -5:
            read.retrospective(offset, time(8, 40))
        else:
            read.issue(offset)
    with CaptureQueriesContext(connection) as queries:
        answer = production_comparison(
            read.plant,
            official_plan_read=OFFICIAL_PLAN_READ,
            start_date=local_day(-days),
            end_date=local_day(-1),
        )
    statements = [query["sql"] for query in queries]
    assert not any("plants_publishedseries" in sql for sql in statements)
    assert (
        sum(
            'FROM "plants_methodissue"' in sql and '"plants_plantproductionplan"' not in sql
            for sql in statements
        )
        == 3
    )
    span_lookups = [sql for sql in statements if 'FROM "metering_schedulestate"' in sql]
    assert len(span_lookups) == 1
    assert not any('FROM "metering_officialschedulemapping"' in sql for sql in statements)
    assert not any('FROM "metering_officialschedulehour"' in sql for sql in statements)
    assert len(queries) - len(span_lookups) <= 8
    assert answer.requested_days == days
    assert answer.compared_days == 10


def test_comparison_includes_zero_measured_production(series_reads: SeriesReads) -> None:
    read = series_reads
    read.issue(-1)
    read.meter(-1, energy_mwh=0)
    answer = production_comparison(
        read.plant,
        start_date=local_day(-1),
        end_date=local_day(-1),
    )
    [day] = answer.days
    assert day.reason is None
    assert day.compared_intervals > 0
    assert all(hour.actual_energy_mwh == Decimal(0) for hour in day.hours)
    expected_total = sum(
        (hour.forecast_energy_mwh for hour in day.hours if hour.forecast_energy_mwh is not None),
        Decimal(0),
    )
    assert day.forecast_error_total_mwh == expected_total
    assert answer.forecast_error_total_mwh == expected_total


@pytest.mark.parametrize("measured", [0, 20])
def test_comparison_includes_zero_forecast(series_reads: SeriesReads, measured: float) -> None:
    read = series_reads
    read.issue(-1, power_mw=0)
    read.meter(-1, energy_mwh=0, by_hour={12: measured})

    answer = read.read("performance")

    assert answer["compared_days"] == 1
    assert all(hour["forecast_energy_mwh"] == 0 for hour in answer["days"][0]["hours"])
    assert answer["forecast_error_total_mwh"] == measured


def test_comparison_daily_error_is_zero_for_equal_positive_energy(
    series_reads: SeriesReads,
) -> None:
    read = series_reads
    read.issue(-1, power_mw=4)
    read.meter(-1, energy_mwh=4)

    answer = read.read("performance")

    assert answer["compared_days"] == 1
    assert answer["forecast_error_total_mwh"] == 0
    assert answer["forecast_error_average_mwh"] == 0


def test_comparison_skips_a_negative_stored_forecast_total(series_reads: SeriesReads) -> None:
    read = series_reads

    def corrupt_total(result: dict[str, Any]) -> None:
        result["daylight"]["energy_mwh"] = -1

    read.retrospective(-1, time(8, 40), edit_hourly_result=corrupt_total)
    read.meter(-1, energy_mwh=10)

    answer = read.read("performance")

    assert answer["compared_days"] == 0
    assert answer["days"][0]["reason"] == "invalid_forecast_data"
    assert answer["days"][0]["forecast_error_total_mwh"] is None
    assert answer["forecast_error_total_mwh"] is None


def test_daily_accuracy_uses_only_matched_days_with_signed_errors(
    series_reads: SeriesReads,
) -> None:
    read = series_reads
    read.issue(-4, power_mw=20)
    read.issue(-3, power_mw=4)
    read.issue(-1, power_mw=4)
    for offset, energy in ((-3, 10), (-2, 1000), (-1, 100)):
        read.meter(offset, energy_mwh=0, by_hour={12: energy})

    answer = read.read(
        "performance", start_date=local_day(-4).isoformat(), end_date=local_day(-1).isoformat()
    )

    incomplete, first, unmatched, last = answer["days"]
    assert incomplete["reason"] == "incomplete_or_invalid_day"
    assert any(hour["forecast_energy_mwh"] for hour in incomplete["hours"])
    assert unmatched["reason"] == "forecast_not_available"
    assert first["reason"] is None
    assert last["reason"] is None
    assert answer["compared_days"] == 2
    assert answer["forecast_error_total_mwh"] == pytest.approx(
        first["forecast_error_total_mwh"] + last["forecast_error_total_mwh"]
    )
    assert answer["forecast_error_average_mwh"] == pytest.approx(
        round(
            (first["forecast_error_total_mwh"] + last["forecast_error_total_mwh"])
            / answer["compared_intervals"],
            2,
        )
    )


def test_daily_accuracy_stays_finite_for_two_large_forecast_days(series_reads: SeriesReads) -> None:
    from tests.support.invariants import stored_again

    def _forbid_non_finite(token: str) -> NoReturn:
        raise ValueError(f"Non-finite JSON constant: {token}")

    read = series_reads
    for offset in (-2, -1):
        issue = read.issue(offset, power_mw=0)
        assert issue.payloads is not None
        issue.payloads["60"]["intervals"][12]["energy_mwh"] = 1e308
        issue.payloads["60"]["daylight"]["energy_mwh"] = 1e308
        issue.payloads["60"]["energy_mwh"] = 1e308
        stored_again(issue)
        read.meter(offset, energy_mwh=0)
    read.client.raise_request_exception = False

    response = read.client.get(
        read.path("performance"),
        {"start_date": local_day(-2).isoformat(), "end_date": local_day(-1).isoformat()},
    )

    assert response.status_code == 200, response.content[:200]
    answer = json.loads(response.content, parse_constant=_forbid_non_finite)
    assert answer["compared_days"] == 2
    assert [day["forecast_error_total_mwh"] for day in answer["days"]] == [1e308, 1e308]
    assert all(isfinite(day["forecast_error_average_mwh"]) for day in answer["days"])
    assert answer["forecast_error_total_mwh"] is None
    assert isfinite(answer["forecast_error_average_mwh"])
    expected_avg = 1e308 / answer["days"][0]["compared_intervals"]
    assert answer["forecast_error_average_mwh"] == pytest.approx(expected_avg)


def test_comparison_keeps_a_measured_total_that_rounds_to_zero(
    series_reads: SeriesReads,
) -> None:
    read = series_reads
    read.issue(-1, power_mw=4)
    read.meter(-1, energy_mwh=0, by_hour={12: 1e-307})
    read.client.raise_request_exception = False

    response = read.client.get(read.path("performance"))

    assert response.status_code == 200, response.content[:200]
    answer = response.json()
    assert answer["compared_days"] == 1
    [day] = answer["days"]
    assert all(hour["actual_energy_mwh"] == 0 for hour in day["hours"])
    expected = sum(hour["forecast_energy_mwh"] for hour in day["hours"])
    assert answer["forecast_error_total_mwh"] == pytest.approx(expected)


def test_plan_replay_requires_the_pinned_target_weather(series_reads: SeriesReads) -> None:
    from tests.support.invariants import stored_again
    from tests.support.series_reads import retrospective_plan_issue

    row = retrospective_plan_issue(series_reads, -1, time(8, 40))
    ids = {row.pk}
    replays = verified_plan_replays(row.plant_id, ids)
    assert replays == {row.pk: True}
    stored_again(row, inputs={**row.inputs, "weather_ids": []})
    replays = verified_plan_replays(row.plant_id, ids)
    assert replays == {}


def test_plan_replay_refuses_an_unqualified_recorded_zone(series_reads: SeriesReads) -> None:
    from tests.support.invariants import stored_again
    from tests.support.series_reads import retrospective_plan_issue

    row = retrospective_plan_issue(series_reads, -1, time(8, 40))
    replays = verified_plan_replays(row.plant_id, {row.pk})
    assert replays == {row.pk: True}
    row.inputs["site"]["timezone"] = "UTC"
    stored_again(row)
    replays = verified_plan_replays(row.plant_id, {row.pk})
    assert replays == {}


@pytest.mark.parametrize("defect", ["future_cycle", "wrong_hash", "missing_manifest"])
def test_plan_replay_requires_retained_weather_with_a_cycle_before_the_decision(
    series_reads: SeriesReads, defect: str
) -> None:
    from pyracast.forecast_method.contract import Member
    from tests.support.invariants import stored_again
    from tests.support.series_reads import retrospective_plan_issue

    read = series_reads
    if defect == "missing_manifest":
        row = read.retrospective(-1, time(8, 0), power_mw=3)
    else:
        row = retrospective_plan_issue(read, -1, time(8, 0), power_mw=3)
        assert verified_plan_replays(row.plant_id, {row.pk}) == {row.pk: True}
        run = row.inputs["target_runs"][Member.ICON_GLOBAL.value]
        if defect == "future_cycle":
            run["initialised_at"] = (row.slot_at + timedelta(days=1)).isoformat()
        else:
            run["sha256"] = "e" * 64
        stored_again(row)

    assert verified_plan_replays(row.plant_id, {row.pk}) == {}


def test_removed_plan_mode_and_plan_source_query_params_are_rejected(
    series_reads: SeriesReads,
) -> None:
    read = series_reads
    day = local_day(-1).isoformat()
    for endpoint, query in (
        ("performance", {"start_date": day, "end_date": day, "plan_mode": "automatic"}),
        ("performance", {"start_date": day, "end_date": day, "plan_mode": "live"}),
        ("performance", {"start_date": day, "end_date": day, "plan_source": "company"}),
        ("performance/export", {"start_date": day, "end_date": day, "plan_mode": "automatic"}),
        ("performance/export", {"start_date": day, "end_date": day, "plan_source": "first_kgup"}),
    ):
        response = read.client.get(read.path(endpoint), query)
        assert response.status_code == 400, (endpoint, query, response.status_code)
    read.meter(-1, 20.0)
    read.issue(-1, power_mw=21.0)
    answer = read.read("performance", start_date=day, end_date=day)
    for retired in (
        "daily_mae_mwh",
        "interval_mae_mw",
        "plan_comparison",
        "matched_days",
        "matched_intervals",
    ):
        assert retired not in answer
    for retired_day in (
        "status",
        "predicted_energy_mwh",
        "measured_energy_mwh",
        "error_mwh",
        "issue",
        "forecast_basis",
        "plan_comparison",
    ):
        assert retired_day not in answer["days"][0]
