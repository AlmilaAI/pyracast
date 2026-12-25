from datetime import datetime, time, timedelta
from typing import Any

import pytest
from django.contrib.auth.models import User
from django.test import Client

from pyracast.accounts.authorization import Member
from pyracast.accounts.models import Membership, WorkspaceRole
from pyracast.incidents.operations import save_incident
from pyracast.plants.api import OFFICIAL_PLAN_READ
from pyracast.plants.models import MeasurementBasis, ProductionObservation
from pyracast.plants.performance import plant_production_comparison
from tests.support.api import verified_admin
from tests.support.domain import NOW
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
        effect="plant_stopped",
        stations_out=[],
        available_dc_mw=None,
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


def test_a_visit_administrator_and_viewer_see_the_same_comparison_without_costs(
    series_reads: SeriesReads,
) -> None:
    read = series_reads
    company_plan(read, -1, {12: 18, 13: 2, 14: 0}, priced=True)
    mapping = official_mapping(read, MeasurementBasis.NET_EXPORT)
    official_day(read, mapping, -1, energy={12: 18, 13: 2, 14: 0})
    start = plan_day_start(read, -1)
    read.issue(-1, issued_at=start - 12 * HOUR, power_mw=10)
    read.issue(-1, issued_at=start - 11 * HOUR, power_mw=20)
    retrospective_plan_issue(read, -1, time(8, 50), power_mw=10)
    read.meter(-1, energy_mwh=8, by_hour={13: 0})
    ProductionObservation.objects.filter(plant=read.plant, starts_at=start + 14 * HOUR).delete()
    operator, _ = verified_admin()
    headers = visit_headers(operator, read)
    day = local_day(-1).isoformat()
    query = {"start_date": day, "end_date": day}
    path = read.path("performance")
    operator_answer = answer(operator, path, query, headers)
    administrator = answer(read.client, path, query, {})
    assert operator_answer == administrator
    for body in (administrator, operator_answer):
        assert "plan_comparison" not in body
        assert "plan_comparison" not in body["days"][0]
        assert "financial_scenario" not in str(body)
        assert "dispatch-sheet-1" not in str(body)
        assert body["plan_state"] == "paired"
        assert body["days"][0]["plan_state"] == "paired"
        assert body["plan_error_total_mwh"] is not None
        assert body["forecast_error_total_mwh"] is not None
    hours = {
        datetime.fromisoformat(hour["start"]): hour for hour in administrator["days"][0]["hours"]
    }
    assert [hours[start + idx * HOUR]["actual_energy_mwh"] for idx in (12, 13, 14)] == [
        8.0,
        0.0,
        None,
    ]
    member = User.objects.create_user(username="viewer")
    Membership.objects.create(user=member, tenant=read.system.tenant, role=WorkspaceRole.VIEWER)
    viewer_client = Client()
    viewer_client.force_login(member)
    viewer = answer(viewer_client, path, query, {})
    assert viewer == administrator
    membership = Membership.objects.get(user=read.system.member, tenant=read.system.tenant)
    Membership.objects.filter(pk=membership.pk).update(role=WorkspaceRole.VIEWER)
    after_demotion = plant_production_comparison(
        Member(read.system.member),
        read.system.tenant.pk,
        read.system.region.pk,
        read.plant.pk,
        official_plan_read=OFFICIAL_PLAN_READ,
        start_date=local_day(-1),
        end_date=local_day(-1),
    )
    assert after_demotion.days[0].plan_error_total_mwh is not None
    assert after_demotion.plan_state == "paired"
# Run once beside this change.
