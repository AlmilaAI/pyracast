from datetime import time
from io import BytesIO
from typing import Any

import pytest
from django.contrib.auth.models import User
from django.test import Client
from openpyxl import load_workbook

from pyracast.accounts.models import Membership, WorkspaceRole
from pyracast.plants.models import MeasurementBasis, ProductionObservation
from tests.support.series_reads import (
    HOUR,
    SeriesReads,
    company_plan,
    local_day,
    official_day,
    official_mapping,
    plan_day_start,
    retrospective_plan_issue,
)
from tests.support.series_reads import series_reads_fixture as series_reads_fixture

pytestmark = pytest.mark.django_db(transaction=True)
RETIRED_COST_KEYS = {"plan_cost", "pyracast_cost", "savings", "currency", "financial_scenario"}


@pytest.fixture
def priced_plan(series_reads: SeriesReads) -> SeriesReads:
    read = series_reads
    company_plan(read, -1, {12: 18, 13: 2, 14: 0}, priced=True)
    mapping = official_mapping(read, MeasurementBasis.NET_EXPORT)
    official_day(read, mapping, -1, energy={12: 18, 13: 2, 14: 0})
    start = plan_day_start(read, -1)
    read.issue(-1, issued_at=start - 12 * HOUR, power_mw=10)
    read.issue(-1, issued_at=start - 11 * HOUR, power_mw=20)
    retrospective_plan_issue(read, -1, time(8, 50), power_mw=10)
    read.meter(-1, energy_mwh=8)
    ProductionObservation.objects.filter(plant=read.plant, starts_at=start + 14 * HOUR).delete()
    return read


@pytest.fixture
def comparison_query() -> dict[str, str]:
    day = local_day(-1).isoformat()
    return {"start_date": day, "end_date": day}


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


def _workbook_sheets(
    client: Client, read: SeriesReads, query: dict[str, str]
) -> dict[str, list[tuple[Any, ...]]]:
    response = client.get(read.path("performance/export"), query, headers={"Accept-Language": "en"})
    assert response.status_code == 200, response.content
    workbook = load_workbook(BytesIO(response.content))
    return {name: list(workbook[name].values) for name in workbook.sheetnames}


def test_comparison_omits_modeled_costs_for_every_workspace_role(
    priced_plan: SeriesReads, comparison_query: dict[str, str], viewer_client: Client
) -> None:
    viewer = _comparison(viewer_client, priced_plan, comparison_query)
    administrator = _comparison(priced_plan.client, priced_plan, comparison_query)
    for answer in (viewer, administrator):
        del answer["evaluated_at"]
    assert viewer == administrator
    assert administrator["plan_state"] == "paired"
    assert administrator["forecast_error_total_mwh"] is not None
    assert administrator["plan_error_total_mwh"] is not None
    raw = str(administrator)
    for retired in RETIRED_COST_KEYS:
        assert retired not in raw
    assert "TRY" not in raw


def test_comparison_export_is_identical_across_roles_and_omits_costs(
    priced_plan: SeriesReads, comparison_query: dict[str, str], viewer_client: Client
) -> None:
    viewer = _workbook_sheets(viewer_client, priced_plan, comparison_query)
    administrator = _workbook_sheets(priced_plan.client, priced_plan, comparison_query)
    assert list(administrator) == ["Days", "Hours"]
    assert viewer == administrator
    for rows in administrator.values():
        assert all(
            "Estimated cost reduction" not in str(row)
            and "Currency" not in str(row)
            and "TRY" not in str(row)
            for row in rows
        )


def test_platform_administrator_needs_membership_for_comparison_and_export(
    priced_plan: SeriesReads,
) -> None:
    client = Client()
    client.force_login(priced_plan.system.admin)
    for endpoint in ("performance", "performance/export"):
        response = client.get(priced_plan.path(endpoint))
        assert (response.status_code, response.json()["code"]) == (403, "membership_required")
# Run once beside this change.
