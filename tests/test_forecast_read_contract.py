import json
from pathlib import Path

import pytest
from django.contrib.auth.models import User
from django.test import Client

from pyracast.accounts.models import Membership, Tenant, WorkspaceRole
from pyracast.regions.models import Region
from tests.support.openapi import validate
from tests.support.series_reads import SeriesReads, local_day
from tests.support.series_reads import series_reads_fixture as series_reads_fixture

pytestmark = pytest.mark.django_db(transaction=True)


def test_viewer_reads_the_same_customer_figures_as_the_workspace_admin(
    series_reads: SeriesReads,
) -> None:
    read = series_reads
    read.issue(-1)
    read.issue(1)
    read.meter(-1)
    viewer = User.objects.create_user("viewer")
    Membership.objects.create(tenant=read.system.tenant, user=viewer, role=WorkspaceRole.VIEWER)
    client = Client()
    client.force_login(viewer)
    for endpoint, query in (
        ("forecast", {"date": local_day(1).isoformat()}),
        ("days", {}),
        (
            "performance",
            {"start_date": local_day(-1).isoformat(), "end_date": local_day(-1).isoformat()},
        ),
    ):
        admin_answer = read.client.get(read.path(endpoint), query)
        viewer_answer = client.get(read.path(endpoint), query)
        assert admin_answer.status_code == viewer_answer.status_code == 200
        if endpoint == "performance":
            viewer_figures = viewer_answer.json()
            admin_figures = admin_answer.json()
            assert validate("PerformanceOutput", viewer_figures) == []
            assert viewer_figures["plan_comparison"].pop("financial_scenario") is None
            assert admin_figures["plan_comparison"].pop("financial_scenario") is not None
            assert viewer_figures == admin_figures
        else:
            assert viewer_answer.content == admin_answer.content


@pytest.mark.parametrize("endpoint", ["forecast", "days", "performance"])
def test_forecast_reads_scope_locations_and_plants_to_the_tenant(
    series_reads: SeriesReads,
    endpoint: str,
) -> None:
    read = series_reads
    tenant = Tenant.objects.create(name="Other")
    foreign = Region.objects.create(
        tenant=tenant, name="Foreign", latitude=0, longitude=0, timezone="UTC"
    )
    unknown = read.path(endpoint).replace(f"/plants/{read.plant.pk}/", "/plants/99999999/")
    foreign_path = read.path(endpoint).replace(
        f"/regions/{read.system.region.pk}/", f"/regions/{foreign.pk}/"
    )
    for path in (unknown, foreign_path):
        response = read.client.get(path, {"date": local_day(1).isoformat()})
        assert response.status_code == 404
        assert response.json()["code"] == "not_found"


@pytest.mark.parametrize("query", [{}, {"date": ""}, {"date": "2026-11-10", "as_of": "2026-11-10"}])
def test_forecast_refuses_unknown_keys_and_empty_dates(
    series_reads: SeriesReads,
    query: dict[str, str],
) -> None:
    answer = series_reads.client.get(series_reads.path("forecast"), query)
    assert answer.status_code == 400
    assert answer.json()["code"] == "invalid_request"


@pytest.mark.parametrize("offset", [-1, 0, 1, 2])
@pytest.mark.parametrize("resolution", [15, 60])
def test_each_forecast_state_matches_its_schema(
    series_reads: SeriesReads, offset: int, resolution: int
) -> None:
    if offset != 2:
        series_reads.issue(offset, frozen=offset == -1)
    if offset == 0:
        series_reads.outage()

    assert validate("PlantForecastOutput", series_reads.forecast(offset, resolution)) == []


def test_the_performance_read_sends_exactly_its_documented_envelope(
    series_reads: SeriesReads,
) -> None:
    for offset in (-2, -1):
        series_reads.issue(offset)
        series_reads.meter(offset)
    answer = series_reads.read(
        "performance", start_date=local_day(-2).isoformat(), end_date=local_day(-1).isoformat()
    )
    schemas = json.loads(
        (Path(__file__).resolve().parents[1] / "web" / "openapi.json").read_text(encoding="utf-8")
    )["components"]["schemas"]
    output, day_output = schemas["PerformanceOutput"], schemas["PerformanceDay"]

    assert answer.keys() == output["properties"].keys() == set(output["required"])
    assert answer["matched_days"] == len(answer["days"]) == 2
    retired = {"relative_error", "daily_energy_difference_ratio", "daily_bias_mwh"}
    assert retired.isdisjoint(answer)
    assert retired.isdisjoint(output["properties"])
    assert {
        "comparison_interval_minutes",
        "interval_mae_mw",
        "matched_intervals",
    } <= day_output["properties"].keys()
    for day in answer["days"]:
        assert set(day_output["required"]) <= day.keys() <= day_output["properties"].keys()


def test_comparison_schema_exposes_interval_scores_and_server_verdicts() -> None:
    schemas = json.loads(
        (Path(__file__).resolve().parents[1] / "web" / "openapi.json").read_text(encoding="utf-8")
    )["components"]["schemas"]
    output = schemas["PerformanceOutput"]["properties"]
    day_output = schemas["PerformanceDay"]["properties"]
    plan_hour = schemas["PlanComparisonHourOutput"]["properties"]
    plan_day = schemas["PlanComparisonDayOutput"]["properties"]
    plan_summary = schemas["PlanComparisonOutput"]["properties"]

    assert {"comparison_interval_minutes", "interval_mae_mw", "matched_intervals"} <= output.keys()
    assert {
        "comparison_interval_minutes",
        "interval_mae_mw",
        "matched_intervals",
    } <= day_output.keys()
    assert {"plan_error_mwh", "forecast_error_mwh", "closer"} <= plan_hour.keys()
    assert {"hourly_verdict", "daily_verdict"} <= plan_day.keys()
    assert {"hourly_verdict", "hourly_total_verdict", "daily_verdict"} <= plan_summary.keys()
    assert "ComparisonCloserEnum" in schemas
    assert "ComparisonVerdictOutput" in schemas
