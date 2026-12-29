import json
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import timedelta
from typing import Any
from uuid import uuid4

import pytest
from django.contrib.auth.models import User
from django.db import connection, models
from django.http import HttpRequest
from django.test import Client
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from pyracast.accounts import support
from pyracast.accounts.authorization import Member
from pyracast.accounts.models import (
    Membership,
    OutboundMail,
    SupportClosing,
    Tenant,
    WorkspaceInvitation,
)
from pyracast.api.serializers import LocationChangeInput
from pyracast.change_requests.models import ChangeRequest
from pyracast.db import read_snapshot
from pyracast.incidents.models import OutageCandidate, PlantIncident
from pyracast.notifications.models import NotificationDelivery, ReminderRecipient, ReminderSchedule
from pyracast.plants.models import (
    FiledPlanConfirmation,
    Plant,
    PlantCapacity,
    PlantProductionPlan,
    ProductionObservation,
)
from pyracast.regions.models import Region, RegionLocationChangeRequest
from pyracast.regions.operations import submit_region
from tests.support.domain import NOW, make_system
from tests.support.filed_plans import declaration
from tests.support.plant_operations import make_plant
from tests.support.support_visits import changes as support_changes
from tests.support.support_visits import operator_in_visit, reads, support_headers
from tests.support.workspace_screens import client_for, workspace_screens

pytestmark = pytest.mark.django_db(transaction=True)


def state() -> dict[str, list[dict[str, Any]]]:
    tables: tuple[type[models.Model], ...] = (
        Membership,
        OutboundMail,
        WorkspaceInvitation,
        ChangeRequest,
        PlantIncident,
        OutageCandidate,
        NotificationDelivery,
        ReminderRecipient,
        ReminderSchedule,
        Plant,
        PlantCapacity,
        FiledPlanConfirmation,
        PlantProductionPlan,
        ProductionObservation,
        Region,
        RegionLocationChangeRequest,
    )
    return {
        model._meta.label: list(model._default_manager.order_by("pk").values()) for model in tables
    }


def test_a_visit_refuses_writes_while_editing_is_off_without_changing_customer_data(
    monkeypatch: pytest.MonkeyPatch,
    pyracast_logs: pytest.LogCaptureFixture,
) -> None:
    screens = workspace_screens(monkeypatch)
    plant = screens.plant
    client, visit = operator_in_visit(screens.tenant)
    headers = support_headers(client, visit)
    tenant_url = screens.base
    region_url = screens.region_path(plant)
    plant_url = screens.plant_path
    start = NOW - timedelta(days=1)
    finish = start + timedelta(hours=1)
    location = {"name": "New site", "latitude": 41, "longitude": 29}
    location_change = {
        "expected_revision": plant.region.revision,
        "latitude": 40.8,
        "longitude": 29.3,
        "reason": "Grid pin",
    }
    location_input = LocationChangeInput(data=location_change)
    assert location_input.is_valid(), location_input.errors
    incident = {
        "kind": "inverter",
        "title": "Downtime",
        "starts_at": start.isoformat(),
        "ends_at": finish.isoformat(),
        "effect": "plant_stopped",
    }
    observation = {"starts_at": start.isoformat(), "ends_at": finish.isoformat(), "energy": 1}
    changes = {
        "configuration_id": plant.current_configuration_id,
        "unit": "MWh",
        "changes": [observation | {"expected_revision_id": None, "action": "set"}],
    }
    reminders = {
        "enabled": False,
        "include_workspace_members": False,
        "language": "en",
        "recipients": [],
        "expected_revision": 1,
    }
    request = screens.paths()["proposal"]
    fingerprint = client_for(screens.admin).get(request).json()["review_fingerprint"]
    assert fingerprint.startswith("v1:")
    outage = plant_url + f"outages/{screens.outage.pk}/"
    candidate = plant_url + f"outage-candidates/{screens.candidate.pk}/"
    invitation = tenant_url + f"invitations/{screens.invitation.pk}/"
    actions: tuple[tuple[str, str, dict[str, Any]], ...] = (
        (
            "PUT",
            plant_url,
            {
                "name": "Changed plant",
                "dc_capacity_mw": 11,
                "expected_revision": plant.parameters_revision,
            },
        ),
        (
            "POST",
            plant_url + "capacity/",
            {
                "operation": "add",
                "revision": 1,
                "first_day": start.date().isoformat(),
                "export_limit_mw": 9,
                "dc_capacity_mw": 12,
            },
        ),
        ("POST", plant_url + "outages/", incident),
        ("PUT", outage, incident | {"expected_revision": screens.outage.revision}),
        ("POST", outage + "resolve/", {"expected_revision": 1, "ends_at": finish.isoformat()}),
        ("POST", outage + "cancel/", {"expected_revision": 1}),
        ("POST", candidate + "confirm/", incident | {"expected_revision": 1}),
        ("POST", candidate + "link/", {"expected_revision": 1, "incident_id": screens.outage.pk}),
        ("POST", candidate + "reject/", {"expected_revision": 1, "reason": "Meter confirmed"}),
        ("PUT", region_url + "reminders/", reminders),
        ("POST", region_url + "reminders/preview/", reminders),
        ("POST", tenant_url + "invitations/", {"email": "invitee@example.test"}),
        ("DELETE", invitation, {}),
        ("POST", invitation + "resend/", {}),
        ("DELETE", tenant_url + f"members/{screens.viewer.pk}/", {}),
        ("POST", request + "approve/", {"review_fingerprint": fingerprint}),
        ("POST", request + "reject/", {"reason": "Reading checked"}),
        ("POST", request + "withdraw/", {}),
        ("POST", screens.paths()["decided"] + "seen/", {}),
        ("POST", tenant_url + "change-requests/seen/", {}),
        ("POST", plant_url + "filed-plan/", declaration()),
        (
            "POST",
            plant_url + "filed-plan/retract/",
            {"target_date": "2026-11-08", "expected_revision": 1},
        ),
        ("POST", plant_url + "production/changes/", changes),
        ("POST", plant_url + "production/changes/preview/", changes),
        ("POST", plant_url + "production/imports/", {}),
        ("POST", plant_url + "production/imports/1/answers/", {"review_version": 1, "unit": "MW"}),
        ("POST", plant_url + "production/imports/1/confirm/", {"review_version": 1}),
        ("POST", plant_url + "production/imports/1/cancel/", {}),
        (
            "POST",
            plant_url + "production-plan/",
            {
                "plans": [
                    {
                        "target_date": start.date().isoformat(),
                        "decision_at": (start - timedelta(days=1)).isoformat(),
                        "measurement_basis": "net_export",
                        "source_version": "Operator plan",
                        "hours": [{"starts_at": start.isoformat(), "energy_mwh": 1}],
                    }
                ],
            },
        ),
        (
            "POST",
            plant_url + "change-requests/production/",
            changes | {"reason": "Meter reading", "idempotency_key": str(uuid4())},
        ),
        (
            "POST",
            plant_url + "change-requests/incidents/",
            {"action": "create", "values": incident, "idempotency_key": str(uuid4())},
        ),
        ("POST", region_url + "location-change-requests/", location_change),
        ("POST", region_url + f"location-change-requests/{screens.location.pk}/withdraw/", {}),
        ("DELETE", region_url, {}),
        ("POST", tenant_url + f"regions/{screens.trash.pk}/restore/", {}),
        ("POST", region_url + "resubmit/", {"expected_revision": plant.region.revision}),
        ("POST", tenant_url + "sites/location-check/", {"latitude": 41.2, "longitude": 29}),
        ("POST", tenant_url + "sites/preview/", {**location, "dc_capacity_mw": 10}),
        ("POST", tenant_url + "sites/", {**location, "dc_capacity_mw": 10}),
    )
    personal = {
        request + "withdraw/",
        screens.paths()["decided"] + "seen/",
        tenant_url + "change-requests/seen/",
        plant_url + "change-requests/production/",
        plant_url + "change-requests/incidents/",
        plant_url + "filed-plan/",
        plant_url + "filed-plan/retract/",
    }
    before = state()
    codes = []
    for method, url, data in actions:
        response = client.generic(
            method, url, json.dumps(data), content_type="application/json", headers=headers
        )
        code = "permission_denied" if url in personal else "support_read_only"
        assert (response.status_code, response.json()["code"]) == (403, code), (method, url)
        codes.append(code)
    assert state() == before
    assert not reads().objects.exists()
    assert not support_changes().objects.exists()
    refused = [
        json.loads(record.message)
        for record in pyracast_logs.records
        if '"authorization_denied"' in record.message
    ]
    assert sorted(line["reason"] for line in refused) == sorted(codes)
    assert len(refused) == len({line["view"] for line in refused}) == len(actions)


def test_looking_records_each_screen_and_plant_once_without_customer_side_effects(
    monkeypatch: pytest.MonkeyPatch,
    pyracast_logs: pytest.LogCaptureFixture,
) -> None:
    screens = workspace_screens(monkeypatch)
    plant = screens.plant
    member = Client()
    member.force_login(screens.admin)
    other = Tenant.objects.create(name="Foreign workspace")
    foreign_admin = User.objects.create(username="foreign-admin")
    Membership.objects.create(tenant=other, user=foreign_admin, role="admin")
    foreign = submit_region(
        Member(foreign_admin),
        other.pk,
        name="Foreign plant",
        latitude=40,
        longitude=29,
    )
    base = screens.base
    before_customer = [member.get(path).json() for path in ("/api/tenants/", base + "members/")]
    before = state()
    client, visit = operator_in_visit(screens.tenant)
    entered = visit.user.last_login
    headers = support_headers(client, visit)
    site = screens.plant_path
    sites = base + "sites/"
    forecast = site + f"forecast/?date={timezone.localdate()}"
    comparison = site + "performance/"
    assert client.head(forecast, headers=headers).status_code == 200
    assert not reads().objects.exists()
    assert (
        client.get(
            forecast.replace(f"/regions/{plant.region_id}/", f"/regions/{foreign.pk}/"),
            headers=headers,
        ).status_code
        == 404
    )
    assert not reads().objects.exists()
    for _ in range(2):
        with CaptureQueriesContext(connection) as queries:
            response = client.get(sites, headers=headers)
        assert response.status_code == 200
        assert any("reminder" in query["sql"] for query in queries.captured_queries)
        assert [row["reminder"] for row in response.json()["results"]] == [
            row["reminder"] for row in member.get(sites).json()["results"]
        ]
        assert client.get(forecast, headers=headers).status_code == 200
        assert client.get(comparison, headers=headers).status_code == 200
    expected = {
        ("sites", None),
        ("regions/plants/forecast", plant.region_id),
        ("regions/plants/performance", plant.region_id),
    }
    assert set(reads().objects.filter(visit=visit).values_list("resource", "site_id")) == expected
    assert reads().objects.count() == 3
    lines = [
        json.loads(record.message)
        for record in pyracast_logs.records
        if '"support_read"' in record.message
    ]
    assert len(lines) == 3
    assert {(line["view"], line.get("site_id")) for line in lines} == expected
    assert all(
        line["target_id"] == visit.pk and line["tenant_id"] == screens.tenant.pk for line in lines
    )
    assert [
        member.get(path).json() for path in ("/api/tenants/", base + "members/")
    ] == before_customer
    visit.user.refresh_from_db()
    assert visit.user.last_login == entered
    assert state() == before


def test_a_read_that_cannot_be_recorded_does_not_return_the_figures(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tenant = make_system().tenant
    client, visit = operator_in_visit(tenant)
    client.raise_request_exception = False

    def unavailable(_request: object) -> None:
        raise RuntimeError("Recording unavailable")

    monkeypatch.setattr("pyracast.accounts.support.record_read", unavailable)
    response = client.get(
        f"/api/tenants/{tenant.pk}/sites/", headers=support_headers(client, visit)
    )
    assert response.status_code == 500
    assert tenant.name.encode() not in response.content
    assert b'"results"' not in response.content
    assert not reads().objects.exists()


@pytest.mark.parametrize(
    "closing",
    [
        SupportClosing.LEFT,
        SupportClosing.EXPIRED,
        SupportClosing.REVOKED,
    ],
)
def test_a_visit_ending_after_the_view_cannot_release_the_read(
    closing: SupportClosing,
    monkeypatch: pytest.MonkeyPatch,
    pyracast_logs: pytest.LogCaptureFixture,
) -> None:
    system = make_system()
    client, visit = operator_in_visit(system.tenant)
    original = support.record_read
    url = f"/api/tenants/{system.tenant.pk}/sites/"
    headers = support_headers(client, visit)

    def end_before_recording(request: HttpRequest) -> bool:
        if closing == SupportClosing.LEFT:
            support.close(visit, closing)
        elif closing == SupportClosing.EXPIRED:
            monkeypatch.setattr(timezone, "now", lambda: visit.ends_at)
        else:
            User.objects.filter(pk=visit.user_id).update(is_staff=False, is_superuser=False)
        return original(request)

    monkeypatch.setattr(support, "record_read", end_before_recording)
    for _ in range(2):
        response = client.get(url, headers=headers)
        assert (response.status_code, response.json()["code"]) == (403, "support_ended")
        assert b'"results"' not in response.content
    visit.refresh_from_db()
    assert visit.closing == closing
    assert not reads().objects.exists()
    lines = [
        json.loads(record.message)
        for record in pyracast_logs.records
        if '"authorization_denied"' in record.message
    ]
    recorded = [line for line in lines if line["view"] == "support_read"]
    assert [(line["tenant_id"], line["reason"]) for line in recorded] == [
        (system.tenant.pk, "support_ended"),
    ]


@pytest.mark.parametrize("expired", [False, True])
def test_forecast_rechecks_the_support_visit_inside_the_snapshot(
    expired: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = make_plant(monkeypatch)
    client, visit = operator_in_visit(system.tenant)

    @contextmanager
    def changed_snapshot() -> Iterator[None]:
        if expired:
            monkeypatch.setattr(timezone, "now", lambda: visit.ends_at)
        else:
            support.close(visit, SupportClosing.LEFT)
        with read_snapshot():
            yield

    monkeypatch.setattr("pyracast.plants.history.read_snapshot", changed_snapshot)
    url = (
        f"/api/tenants/{system.tenant.pk}/regions/{system.region.pk}/plants/{plant.pk}/"
        f"forecast/?date={timezone.localdate()}"
    )
    response = client.get(url, headers=support_headers(client, visit))
    assert (response.status_code, response.json()["code"]) == (403, "support_ended")
    assert not reads().objects.exists()
