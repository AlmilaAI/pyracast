from datetime import time, timedelta
from decimal import Decimal
from io import BytesIO
from typing import Any

import pytest
from django.contrib.auth.models import User
from django.test import Client
from openpyxl import load_workbook

from pyracast.accounts.models import Membership, WorkspaceRole
from pyracast.plants.models import ProductionObservation
from tests.support.series_reads import (
    HOUR,
    SeriesReads,
    company_plan,
    local_day,
    plan_day_start,
    retrospective_plan_issue,
)
from tests.support.series_reads import series_reads_fixture as series_reads_fixture

pytestmark = pytest.mark.django_db(transaction=True)
COST_FIELDS = {"plan_cost", "pyracast_cost", "savings", "currency"}


@pytest.fixture
def priced_plan(series_reads: SeriesReads) -> SeriesReads:
    read = series_reads
    plan = company_plan(read, -1, {12: 18, 13: 2, 14: 0}, priced=True)
    read.issue(-1, issued_at=plan.decision_at, power_mw=10)
    read.issue(-1, issued_at=plan.decision_at + timedelta(minutes=1), power_mw=20)
    retrospective_plan_issue(read, -1, time(8, 50), power_mw=10)
    read.meter(-1, energy_mwh=8)
    ProductionObservation.objects.filter(
        plant=read.plant, starts_at=plan_day_start(read, -1) + 14 * HOUR
    ).delete()
    return read


@pytest.fixture(params=[("live", "company"), ("live", None), ("historical", "company")])
def plan_query(request: pytest.FixtureRequest) -> dict[str, str]:
    mode, source = request.param
    day = local_day(-1).isoformat()
    return {
        "plan_mode": mode,
        "start_date": day,
        "end_date": day,
        **({"plan_source": source} if source else {}),
    }


@pytest.fixture
def viewer_client(priced_plan: SeriesReads) -> Client:
    user = User.objects.create_user("viewer")
    Membership.objects.create(
        user=user, tenant=priced_plan.system.tenant, role=WorkspaceRole.VIEWER
    )
    client = Client()
    client.force_login(user)
    return client


def _comparison(client: Client, read: SeriesReads, query: dict[str, str]) -> dict[str, Any]:
    response = client.get(read.path("performance"), query)
    assert response.status_code == 200, response.content
    body: dict[str, Any] = response.json()
    return body


def _plan_rows(client: Client, read: SeriesReads, query: dict[str, str]) -> list[tuple[Any, ...]]:
    response = client.get(read.path("performance/export"), query, headers={"Accept-Language": "en"})
    assert response.status_code == 200, response.content
    workbook = load_workbook(BytesIO(response.content))
    sheet = "Plan simulation" if query["plan_mode"] == "historical" else "Submitted plan"
    return list(workbook[sheet].values)


def test_workspace_administrator_sees_modeled_plan_costs(
    priced_plan: SeriesReads, plan_query: dict[str, str]
) -> None:
    answer = _comparison(priced_plan.client, priced_plan, plan_query)
    hours = answer["days"][0]["plan_comparison"]["hours"]
    assert [
        Decimal(hour["savings"]) if hour["savings"] is not None else None for hour in hours
    ] == [
        Decimal(80),
        Decimal(4),
        None,
    ]
    scenario = answer["plan_comparison"]["financial_scenario"]
    assert (scenario["status"], scenario["currency"], Decimal(scenario["savings"])) == (
        "available",
        "TRY",
        Decimal(84),
    )
    header, first, *_ = _plan_rows(priced_plan.client, priced_plan, plan_query)
    assert header[-2:] == ("Estimated cost reduction", "Currency")
    assert first[-2:] == (80, "TRY")


def test_viewer_sees_plan_energy_and_errors_without_modeled_costs(
    priced_plan: SeriesReads, plan_query: dict[str, str], viewer_client: Client
) -> None:
    viewer = _comparison(viewer_client, priced_plan, plan_query)
    administrator = _comparison(priced_plan.client, priced_plan, plan_query)
    for answer in (viewer, administrator):
        del answer["evaluated_at"]
    viewer_hours = viewer["days"][0]["plan_comparison"]["hours"]
    assert [{key: hour[key] for key in COST_FIELDS} for hour in viewer_hours] == [
        dict.fromkeys(COST_FIELDS)
    ] * 3
    assert viewer["plan_comparison"]["financial_scenario"] is None
    assert viewer["plan_comparison"]["forecast_hourly_error_sum_mwh"] == 4.0
    assert viewer["plan_comparison"]["plan_hourly_error_sum_mwh"] == 16.0
    for answer in (viewer, administrator):
        del answer["plan_comparison"]["financial_scenario"]
        for hour in answer["days"][0]["plan_comparison"]["hours"]:
            for key in COST_FIELDS:
                del hour[key]
    assert viewer == administrator


def test_viewer_plan_export_omits_modeled_costs(
    priced_plan: SeriesReads, plan_query: dict[str, str], viewer_client: Client
) -> None:
    viewer = _plan_rows(viewer_client, priced_plan, plan_query)
    administrator = _plan_rows(priced_plan.client, priced_plan, plan_query)
    assert "Estimated cost reduction" not in viewer[0]
    assert "Currency" not in viewer[0]
    assert all(80 not in row and "TRY" not in row for row in viewer)
    assert viewer == [row[:-2] for row in administrator]


def test_platform_administrator_needs_membership_for_comparison_and_export(
    priced_plan: SeriesReads,
) -> None:
    client = Client()
    client.force_login(priced_plan.system.admin)
    for endpoint in ("performance", "performance/export"):
        response = client.get(priced_plan.path(endpoint), {"plan_source": "company"})
        assert (response.status_code, response.json()["code"]) == (403, "membership_required")
