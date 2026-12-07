from datetime import time, timedelta
from decimal import Decimal
from typing import Any

import pytest
from django.contrib.auth.models import User
from django.test import Client

from pyracast.accounts.authorization import Member
from pyracast.accounts.models import Membership, WorkspaceRole
from pyracast.incidents.operations import save_incident
from pyracast.method_forecasts.plan_replay import verified_plan_replays
from pyracast.plants.models import ProductionObservation
from pyracast.plants.performance import plant_production_comparison
from tests.support.api import verified_admin
from tests.support.domain import NOW
from tests.support.series_reads import (
    HOUR,
    SeriesReads,
    company_plan,
    local_day,
    plan_day_start,
    retrospective_plan_issue,
)
from tests.support.series_reads import series_reads_fixture as series_reads_fixture
from tests.support.support_visits import open_path

pytestmark = pytest.mark.django_db(transaction=True)


def visit_headers(client: Client, read: SeriesReads) -> dict[str, str]:
    client.post(open_path(read.system.tenant), {"reason": "Compare figures"})
    session = client.get("/api/session/").json()
    visit = session.get("support") or {}
    return {
        "X-Session-Tag": session["session_tag"],
        "X-Support-Visit": str(visit.get("visit_id", 1)),
    }


def answer(
    client: Client, path: str, query: dict[str, str], headers: dict[str, str]
) -> dict[str, Any]:
    response = client.get(path, query, headers=headers)
    assert response.status_code == 200, response.content
    body: dict[str, Any] = response.json()
    body.pop("evaluated_at", None)
    return body


def test_a_visit_sees_the_workspace_administrators_forecast(series_reads: SeriesReads) -> None:
    read = series_reads
    plan = company_plan(read, -1, {12: 18}, priced=True)
    read.issue(-1, issued_at=plan.decision_at, power_mw=10)
    read.issue(-1, issued_at=plan.decision_at + timedelta(minutes=1), power_mw=20)
    retrospective_plan_issue(read, -1, time(8, 50), power_mw=10)
    read.issue(0, power_mw=15)
    read.issue(1, power_mw=12)
    save_incident(
        Member(read.system.member),
        read.system.tenant.pk,
        read.system.region.pk,
        read.plant.pk,
        kind="inverter",
        title="Maintenance",
        notes="Private service notes",
        starts_at=NOW - HOUR,
        ends_at=None,
        available_dc_mw=5,
        available_inverter_mw=None,
        available_export_mw=None,
    )
    operator, _ = verified_admin()
    headers = visit_headers(operator, read)
    for offset in (-1, 0, 1, 2):
        query = {"date": local_day(offset).isoformat()}
        path = read.path("forecast")
        visit = answer(operator, path, query, headers)
        assert visit == answer(read.client, path, query, {})
        if offset == 1:
            incidents = visit["outage_scenario"]["incidents"]
            assert incidents
            assert all({"title", "notes"}.isdisjoint(incident) for incident in incidents)


def test_a_visit_sees_administrator_comparison_costs_and_a_viewer_does_not(
    series_reads: SeriesReads,
) -> None:
    read = series_reads
    plan = company_plan(read, -1, {12: 18, 13: 2, 14: 0}, priced=True)
    read.issue(-1, issued_at=plan.decision_at, power_mw=10)
    read.issue(-1, issued_at=plan.decision_at + timedelta(minutes=1), power_mw=20)
    retrospective_plan_issue(read, -1, time(8, 50), power_mw=10)
    read.meter(-1, energy_mwh=8, by_hour={13: 0})
    start = plan_day_start(read, -1)
    ProductionObservation.objects.filter(plant=read.plant, starts_at=start + 14 * HOUR).delete()
    operator, _ = verified_admin()
    headers = visit_headers(operator, read)
    day = local_day(-1).isoformat()
    query = {"start_date": day, "end_date": day, "plan_source": "company", "plan_mode": "live"}
    path = read.path("performance")
    operator_answer = answer(operator, path, query, headers)
    administrator = answer(read.client, path, query, {})
    assert operator_answer == administrator
    for body in (administrator, operator_answer):
        comparison = body["days"][0]["plan_comparison"]
        assert "source_version" not in comparison
        assert "dispatch-sheet-1" not in str(body)
        assert {"forecast_hourly_error_sum_mwh", "plan_hourly_error_sum_mwh"} <= body[
            "plan_comparison"
        ].keys()
    hours = administrator["days"][0]["plan_comparison"]["hours"]
    assert [hour["actual_energy_mwh"] for hour in hours] == [8, 0, None]
    financial = administrator["plan_comparison"]["financial_scenario"]
    assert financial["status"] == "available"
    assert Decimal(financial["savings"]).is_finite()
    member = User.objects.create_user(username="viewer")
    Membership.objects.create(user=member, tenant=read.system.tenant, role=WorkspaceRole.VIEWER)
    viewer_client = Client()
    viewer_client.force_login(member)
    viewer = answer(viewer_client, path, query, {})
    assert "source_version" not in viewer["days"][0]["plan_comparison"]
    assert "dispatch-sheet-1" not in str(viewer)
    assert viewer["plan_comparison"]["financial_scenario"] is None
    for hour in viewer["days"][0]["plan_comparison"]["hours"]:
        assert all(
            hour[key] is None for key in ("plan_cost", "pyracast_cost", "savings", "currency")
        )
    membership = Membership.objects.get(user=read.system.member, tenant=read.system.tenant)
    Membership.objects.filter(pk=membership.pk).update(role=WorkspaceRole.VIEWER)
    after_demotion = plant_production_comparison(
        Member(read.system.member),
        read.system.tenant.pk,
        read.system.region.pk,
        read.plant.pk,
        start_date=local_day(-1),
        end_date=local_day(-1),
        plan_source="company",
        plan_mode="live",
        verify_plan_replays=verified_plan_replays,
    )
    assert after_demotion["plan_comparison"]["financial_scenario"] is None
