from collections.abc import Iterator
from datetime import timedelta
from io import BytesIO
from typing import Any
from uuid import uuid4

import pytest
from django.contrib.auth.models import User
from django.db.models import Model
from django.test import Client
from openpyxl import load_workbook

from pyracast.accounts.authorization import Member
from pyracast.accounts.models import Membership, OutboundMail, Tenant, WorkspaceInvitation
from pyracast.accounts.terms import TERMS_VERSION
from pyracast.api.permissions import ROUTE_POLICIES, TENANT, Access
from pyracast.change_requests.models import ChangeRequest
from pyracast.incidents.models import PlantIncident
from pyracast.links.models import Device, SourceAccount, SourceGrant
from pyracast.notifications.models import NotificationDelivery, ReminderSchedule
from pyracast.plants.capacity import Values
from pyracast.plants.operations import create_plant
from pyracast.plants.parameters import PlantParameters
from pyracast.regions.operations import submit_region
from pyracast.xlsx import XLSX_MIME
from tests.support.approvals import approve_region
from tests.support.domain import NOW, plant_today
from tests.support.method_email import issue
from tests.support.method_issues import enroll
from tests.support.support_visits import editing_on, operator_in_visit, reads, support_headers
from tests.support.workspace_screens import (
    ADDRESS,
    VIEWER_ADDRESS,
    WorkspaceScreens,
    client_for,
    workspace_screens,
)

pytestmark = pytest.mark.django_db(transaction=True)


@pytest.fixture
def screens(monkeypatch: pytest.MonkeyPatch) -> WorkspaceScreens:
    return workspace_screens(monkeypatch)


def workbook(content: bytes) -> list[tuple[str, list[tuple[Any, ...]]]]:
    return [
        (sheet.title, list(sheet.iter_rows(values_only=True)))
        for sheet in load_workbook(BytesIO(content)).worksheets
    ]


def answer(client: Client, path: str, headers: dict[str, str] | None = None) -> Any:
    response = client.get(path, headers=headers)
    assert response.status_code == 200, (path, response.status_code, response.json().get("code"))
    if response["Content-Type"].startswith("text/csv"):
        return b"".join(response).decode("utf-8-sig")
    if response["Content-Type"] == XLSX_MIME:
        return workbook(response.getvalue())
    return response.json()


def rows(value: Any) -> Iterator[dict[str, Any]]:
    if isinstance(value, dict):
        yield value
        for child in value.values():
            yield from rows(child)
    elif isinstance(value, list):
        for child in value:
            yield from rows(child)


def tenant_read_routes() -> set[str]:
    return {
        route
        for route, methods in ROUTE_POLICIES.items()
        if route.startswith(TENANT)
        and "GET" in methods
        and methods["GET"].access != Access.DIRECT_ADMIN
    }


@pytest.mark.parametrize("promote_author", [False, True])
def test_a_visit_reads_every_tenant_route_as_the_administrator_whether_editing_or_not(
    screens: WorkspaceScreens,
    monkeypatch: pytest.MonkeyPatch,
    settings: Any,
    promote_author: bool,
) -> None:
    settings.PYRACAST_PLANT_LINKS = True
    account = SourceAccount.objects.create(
        maker="fusionsolar", host="example.test", username="reader", secret=b"sealed"
    )
    grant = SourceGrant.objects.create(account=account, plant=screens.plant, external_id="NE=1")
    Device.objects.create(
        grant=grant,
        external_id="1",
        serial="INV-01",
        point="inverter",
        first_seen=NOW,
        last_seen=NOW,
    )
    facts = enroll(screens.system, screens.plant, monkeypatch, at=NOW)
    issue(facts, plant_today(), NOW - timedelta(hours=1), 10)
    route_reads = screens.route_reads()
    assert set(route_reads) == tenant_read_routes()
    mine = screens.paths()["mine"]
    hidden = screens.paths()["hidden_email"]
    ReminderSchedule.objects.filter(region_id=screens.second.region_id).update(
        stopped_recipients=[ADDRESS]
    )
    user = screens.admin
    if promote_author:
        Membership.objects.filter(tenant=screens.tenant, user=user).update(role="viewer")
        Membership.objects.filter(tenant=screens.tenant, user=screens.viewer).update(role="admin")
        user = screens.viewer
    admin = client_for(user)
    visitor, visit = operator_in_visit(screens.tenant)
    personal: dict[str, Any] = (
        {"unread": False, "can_withdraw": False, "pending_request_id": None}
        if promote_author
        else {}
    )
    for editing in (False, True):
        if editing:
            editing_on(visitor, visit)
        headers = support_headers(visitor, visit)
        changed: set[str] = set()
        for path in (path for paths in route_reads.values() for path in paths):
            expected = answer(admin, path)
            actual = answer(visitor, path, headers)
            if path == mine:
                assert expected["count"] == (2 if promote_author else 0)
                assert actual == {"count": 0, "next": None, "previous": None, "results": []}
                continue
            for row in rows(expected):
                for key in personal.keys() & row.keys():
                    if row[key] != personal[key]:
                        changed.add(key)
                        row[key] = personal[key]
            assert actual == expected, (editing, path)
            if path == hidden:
                assert actual["addresses"]["stopped"] == [ADDRESS]
        assert changed == set(personal)
        terms = screens.paths()["terms"]
        version = {"version": str(TERMS_VERSION)}
        assert answer(visitor, "/api/tenants/", headers)["results"][0]["terms_to_accept"] is None
        assert answer(admin, "/api/tenants/")["results"][0]["terms_to_accept"] == (
            None if editing else str(TERMS_VERSION)
        )
        for path, body in (
            (terms, version),
            (hidden + "resume/", {"address": ADDRESS}),
        ):
            assert (
                visitor.post(
                    path, body, content_type="application/json", headers=headers
                ).status_code
                == 403
            )
        if not editing:
            assert admin.post(terms, version, content_type="application/json").status_code == 204


def test_a_visit_reads_forecast_email_addresses_settings_and_recorded_placements(
    screens: WorkspaceScreens,
) -> None:
    paths = screens.paths()
    visitor, visit = operator_in_visit(screens.tenant)
    headers = support_headers(visitor, visit)
    settings = answer(visitor, paths["email"], headers)
    assert settings["hide_recipients"] is False
    assert settings["send_time"] == "09:00"
    assert settings["language"] == "tr"
    assert settings["state"] == "sending"
    assert [(row["address"], row["placement"]) for row in settings["addresses"]["added"]] == [
        (ADDRESS, "cc"),
    ]
    assert [
        (row["address"], row["kind"], row["role"], row["placement"])
        for row in settings["addresses"]["members"]
    ] == [(VIEWER_ADDRESS, "member", "bcc", "bcc")]
    (delivery,) = settings["deliveries"]
    assert delivery["recipients"] == [ADDRESS]
    assert delivery["recipient_roles"] == [{"address": ADDRESS, "role": "to"}]
    assert answer(visitor, paths["hidden_email"], headers)["hide_recipients"] is True
    viewer_settings = answer(client_for(screens.viewer), paths["email"])
    assert viewer_settings["addresses"] is None
    assert viewer_settings["deliveries"][0]["recipients"] is None
    assert viewer_settings["deliveries"][0]["recipient_roles"] is None
    summary = next(
        row["reminder"]
        for row in answer(visitor, paths["sites"], headers)["results"]
        if row["id"] == screens.plant.region_id
    )
    assert summary == {
        "state": "sending",
        "last_delivery": {
            "scheduled_for": delivery["scheduled_for"],
            "status": "sent",
            "last_error": "",
        },
    }


def customer_rows() -> dict[str, list[dict[str, Any]]]:
    tables: tuple[type[Model], ...] = (
        ChangeRequest,
        PlantIncident,
        ReminderSchedule,
        Membership,
        WorkspaceInvitation,
        OutboundMail,
        NotificationDelivery,
    )
    return {
        table._meta.label: list(table._default_manager.order_by("pk").values()) for table in tables
    }


def test_opening_change_requests_during_a_visit_does_not_mark_outcomes_seen(
    screens: WorkspaceScreens,
) -> None:
    viewer = client_for(screens.viewer)
    admin = client_for(screens.admin)
    visitor, visit = operator_in_visit(screens.tenant)
    headers = support_headers(visitor, visit)
    paths = screens.paths()
    customer_paths = (
        "/api/tenants/",
        paths["pending"],
        paths["history"],
        paths["mine"],
        paths["decided"],
    )
    before_answers = [answer(member, path) for member in (viewer, admin) for path in customer_paths]
    assert before_answers[0]["results"][0]["unread_outcome_count"] == 1
    assert before_answers[4]["unread"] is True
    before_rows = customer_rows()
    for name in ("pending", "history", "decided"):
        assert answer(visitor, paths[name], headers) is not None
    screens.decided.refresh_from_db()
    assert screens.decided.outcome_seen_at is None
    assert [
        answer(member, path) for member in (viewer, admin) for path in customer_paths
    ] == before_answers
    assert customer_rows() == before_rows
    assert list(reads().objects.filter(visit=visit).values_list("resource", "site_id")) == [
        ("change-requests", None),
    ]


def test_a_visit_cannot_read_another_workspaces_objects(screens: WorkspaceScreens) -> None:
    visitor, visit = operator_in_visit(screens.tenant)
    headers = support_headers(visitor, visit)
    foreign = Tenant.objects.create(name="Foreign workspace")
    other = User.objects.create_user(username="foreign-workspace-admin")
    membership = Membership.objects.create(tenant=foreign, user=other, role="admin")
    region = submit_region(
        Member(other),
        foreign.pk,
        name="Foreign site",
        latitude=40,
        longitude=29,
    )
    plant = create_plant(
        Member(other),
        foreign.pk,
        region.pk,
        PlantParameters(name="Foreign plant", production_start=plant_today()),
        Values(10, 10),
    )
    approve_region(visit.user, region.pk, NOW, verified_market_code=False)
    plant.refresh_from_db()
    assert plant.current_configuration_id is not None
    proposal = ChangeRequest.objects.create(
        plant=plant,
        configuration_id=plant.current_configuration_id,
        kind="production",
        proposed_by=other,
        proposer_membership_id=membership.pk,
        reason="Foreign request",
        idempotency_key=uuid4(),
        payload_sha256="f" * 64,
    )
    invitation = WorkspaceInvitation.objects.create(
        tenant=foreign,
        created_by=other,
        email="foreign-invitation@example.test",
        expires_at=screens.invitation.expires_at,
    )
    trash = submit_region(
        Member(other),
        foreign.pk,
        name="Foreign bin site",
        latitude=41,
        longitude=29,
    )
    trash.deleted_at = NOW
    trash.save(update_fields=["deleted_at"])

    suffixes = (
        "forecast/?date=2026-11-09",
        "performance/",
        "production/",
        "production-source/",
        "outages/",
        "outage-candidates/",
    )
    plant_path = f"regions/{region.pk}/plants/{plant.pk}/"
    relative_paths = [
        *(plant_path + suffix for suffix in suffixes),
        f"regions/{region.pk}/reminders/",
        f"regions/{region.pk}/location-change-requests/",
        f"change-requests/{proposal.pk}/",
    ]
    for path in relative_paths:
        response = visitor.get(screens.base + path, headers=headers)
        assert (response.status_code, response.json()["code"]) == (404, "not_found"), path
    assert not reads().objects.filter(visit=visit).exists()
    for path, key, foreign_id in (
        ("members/", "members", other.pk),
        ("invitations/", "invitations", invitation.pk),
        ("trash/regions/", "results", trash.pk),
    ):
        assert foreign_id not in {
            row["id"] for row in answer(visitor, screens.base + path, headers)[key]
        }
    response = visitor.get(f"/api/tenants/{foreign.pk}/members/", headers=headers)
    assert (response.status_code, response.json()["code"]) == (403, "support_ended")
    visit.refresh_from_db()
    assert visit.closed_at is None
