from datetime import timedelta
from typing import Any

import pytest
from allauth.account.models import EmailAddress
from django.contrib.auth.models import User
from django.test import Client
from django.utils import timezone

from pyracast.accounts.authorization import Member
from pyracast.accounts.models import Membership, Tenant, WorkspaceRole
from pyracast.errors import DomainError
from pyracast.incidents.operations import finish_incident, save_incident
from pyracast.local_time import local_day_bounds
from pyracast.plants.capacity import Values
from pyracast.plants.operations import create_plant
from pyracast.plants.parameters import PlantParameters
from pyracast.regions.zones import ISTANBUL_ZONE
from tests.support.domain import established_start, make_system, plant_today
from tests.support.plant_operations import make_plant
from tests.support.provisional_measurements import DAY
from tests.support.workspaces import invitation_token

pytestmark = pytest.mark.django_db(transaction=True, databases=["default", "auth_cache"])


def signed_in(user: User) -> Client:
    client = Client()
    client.force_login(user)
    return client


def post(client: Client, path: str, data: dict[str, Any], language: str = "en") -> Any:
    return client.post(
        path, data, content_type="application/json", headers={"Accept-Language": language}
    )


def test_outage_rules_answer_their_own_codes_and_fields() -> None:
    system = make_system(approved=True)
    plant = create_plant(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        PlantParameters(production_start=established_start(), name="PV"),
        Values(1, 1),
    )
    client = signed_in(system.member)
    path = f"/api/tenants/{system.tenant.pk}/regions/{system.region.pk}/plants/{plant.pk}/outages/"
    now = timezone.now()
    outage = {
        "kind": "panels",
        "title": "Panels",
        "starts_at": (now - timedelta(hours=2)).isoformat(),
        "effect": "unknown",
    }

    future = post(client, path, {**outage, "starts_at": (now + timedelta(hours=1)).isoformat()})
    assert future.status_code == 400
    assert future.json() == {
        "code": "incident_starts_in_future",
        "message": "Choose now or an earlier time.",
        "fields": {"starts_at": "Choose now or an earlier time."},
    }
    backwards = post(client, path, {**outage, "ends_at": (now - timedelta(hours=3)).isoformat()})
    assert backwards.json()["code"] == "incident_ends_before_start"
    assert set(backwards.json()["fields"]) == {"ends_at"}
    later = post(client, path, {**outage, "ends_at": (now + timedelta(hours=1)).isoformat()})
    assert later.json()["code"] == "incident_ends_in_future"
    panels = {
        **outage,
        "effect": "reduced_capacity",
        "available_dc_mw": 2,
        "starts_at": local_day_bounds(plant_today(), ISTANBUL_ZONE)[0].isoformat(),
    }
    capacity = post(client, path, panels, language="tr")
    assert capacity.status_code == 400
    assert capacity.json() == {
        "code": "incident_capacity_exceeded",
        "message": "1 MWp panel gücünden az bir değer girin.",
        "fields": {"available_dc_mw": "1 MWp panel gücünden az bir değer girin."},
    }

    created = post(client, path, outage)
    assert created.status_code == 201
    overlap = post(client, path, outage)
    assert overlap.status_code == 400
    assert overlap.json()["code"] == "incident_overlap"
    item = f"{path}{created.json()['id']}/"
    stale = client.put(item, {**outage, "expected_revision": 5}, content_type="application/json")
    assert stale.status_code == 409
    (listed,) = client.get(path).json()["results"]
    assert (listed["id"], listed["revision"]) == (created.json()["id"], 1)
    assert stale.json() == {
        "code": "incident_revision_changed",
        "message": "The outage changed in the meantime. Check its current values and save again.",
        "current": listed,
    }
    assert post(client, item + "cancel/", {"expected_revision": 1}).status_code == 200
    closed = post(client, item + "cancel/", {"expected_revision": 2})
    assert closed.status_code == 400
    assert closed.json() == {
        "code": "incident_closed",
        "message": "This outage is no longer ongoing.",
    }


def test_location_change_refusals_answer_their_own_codes() -> None:
    system = make_system(approved=True)
    client = signed_in(system.member)
    path = f"/api/tenants/{system.tenant.pk}/regions/{system.region.pk}/location-change-requests/"
    revision = system.region.revision
    current = {"latitude": 40, "longitude": 29}
    stale = post(client, path, {**current, "latitude": 41, "expected_revision": revision + 1})
    assert stale.status_code == 409
    assert stale.json() == {
        "code": "region_revision_changed",
        "message": (
            "The plant's location changed in the meantime. "
            "Check the current location and try again."
        ),
    }
    unchanged = post(client, path, {**current, "expected_revision": revision})
    assert unchanged.status_code == 400
    assert unchanged.json()["code"] == "location_unchanged"
    assert (
        post(client, path, {**current, "latitude": 41, "expected_revision": revision}).status_code
        == 201
    )
    pending = post(client, path, {**current, "latitude": 40.2, "expected_revision": revision})
    assert pending.status_code == 409
    assert pending.json()["code"] == "location_change_already_pending"


@pytest.mark.parametrize(
    ("updates", "field"),
    [
        ({"dc_capacity_mw": 0}, "dc_capacity_mw"),
        ({"eic": "123"}, "eic"),
        ({"latitude": True}, "latitude"),
        ({"latitude": 52.52, "longitude": 13.405}, "latitude"),
        ({"mount_card": "unknown"}, "mount_card"),
    ],
)
def test_site_input_errors_name_the_rejected_field(updates: dict[str, Any], field: str) -> None:
    system = make_system()
    site = {
        "name": "New plant",
        "latitude": 41.5,
        "longitude": 33.5,
        "mount_card": "ground_fixed",
        "direction": "south",
        "dc_capacity_mw": 120,
        "permitted_power_mw": 100,
        "production_start": "2025-10-23",
        "licence_choice": "licensed",
        "seller": "self",
        "site_equipment": "none",
    }
    response = post(
        signed_in(system.member), f"/api/tenants/{system.tenant.pk}/sites/", {**site, **updates}
    )
    assert response.status_code == 400
    assert response.json()["code"] == "invalid_request"
    assert list(response.json()["fields"]) == [field]


def test_plant_forecast_outside_its_range_is_coded(monkeypatch: pytest.MonkeyPatch) -> None:
    from tests.support.plant_operations import make_plant

    system, plant = make_plant(monkeypatch)
    response = signed_in(system.member).get(
        f"/api/tenants/{system.tenant.pk}/regions/{system.region.pk}/plants/{plant.pk}/forecast/?date=2000-01-01",
        headers={"Accept-Language": "tr"},
    )
    assert response.status_code == 400
    assert response.json() == {
        "code": "date_out_of_range",
        "message": "Seçilen veri bu tarih için yok. Başka bir tarih seçin.",
    }


def test_stale_production_correction_is_a_coded_conflict(monkeypatch: pytest.MonkeyPatch) -> None:
    system, plant = make_plant(monkeypatch)
    start, _ = local_day_bounds(DAY, system.region.timezone)
    path = (
        f"/api/tenants/{system.tenant.pk}/regions/{system.region.pk}/plants/{plant.pk}/"
        "production/changes/"
    )

    def payload(energy: float) -> dict[str, object]:
        return {
            "configuration_id": plant.current_configuration_id,
            "unit": "MWh",
            "changes": [
                {
                    "starts_at": start.isoformat(),
                    "ends_at": (start + timedelta(hours=1)).isoformat(),
                    "expected_revision_id": None,
                    "action": "set",
                    "energy": energy,
                }
            ],
        }

    client = signed_in(system.member)
    assert post(client, path, payload(2)).status_code == 200
    stale = post(client, path, payload(3))
    assert stale.status_code == 409
    assert stale.json() == {
        "code": "production_revision_changed",
        "message": (
            "These production values changed in the meantime. "
            "Check the current values and save again."
        ),
    }


def test_workspace_refusals_answer_their_own_codes() -> None:
    tenant = Tenant.objects.create(name="Solar workspace")
    admin = User.objects.create_user(username="admin", email="admin@example.com")
    Membership.objects.create(tenant=tenant, user=admin, role=WorkspaceRole.ADMIN)
    client = signed_in(admin)

    removal = client.delete(f"/api/tenants/{tenant.pk}/members/{admin.pk}/")
    assert removal.status_code == 400
    assert removal.json() == {
        "code": "workspace_admin_not_removable",
        "message": "The workspace administrator cannot be removed.",
    }
    existing = post(client, f"/api/tenants/{tenant.pk}/invitations/", {"email": admin.email})
    assert existing.status_code == 400
    assert existing.json()["code"] == "invitation_member_exists"
    invitations = f"/api/tenants/{tenant.pk}/invitations/"
    assert post(client, invitations, {"email": "new@example.com"}).status_code == 201
    token = invitation_token()
    repeated = post(client, invitations, {"email": "new@example.com"})
    assert repeated.status_code == 429
    assert repeated["Retry-After"] == "60"
    assert repeated.json() == {
        "code": "invitation_rate_limited",
        "message": "Too many invitations were sent. Try again later.",
        "retry_after": 60,
    }

    invitee = User.objects.create_user(username="new", email="new@example.com")
    EmailAddress.objects.create(user=invitee, email=invitee.email, verified=False)
    unverified = post(signed_in(invitee), "/api/invitations/accept/", {"token": token})
    assert unverified.status_code == 403
    assert unverified.json()["code"] == "invitation_email_unverified"
    unknown = post(signed_in(invitee), "/api/invitations/accept/", {"token": "unknown"})
    assert unknown.status_code == 400
    assert unknown.json() == {
        "code": "invitation_unavailable",
        "message": (
            "This invitation is no longer valid. Ask the workspace administrator for a new one."
        ),
    }


def test_outage_operations_key_each_invalid_value_by_field() -> None:
    system = make_system(approved=True)
    plant = create_plant(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        PlantParameters(production_start=established_start(), name="PV"),
        Values(1, 1),
    )
    scope = (Member(system.member), system.tenant.pk, system.region.pk, plant.pk)
    start = timezone.now() - timedelta(hours=2)
    values: dict[str, Any] = {
        "kind": "other",
        "title": "Loss",
        "notes": "",
        "starts_at": start,
        "ends_at": None,
        "effect": "unknown",
        "stations_out": [],
        "available_dc_mw": None,
    }
    for invalid, field in (
        ({"starts_at": start.replace(tzinfo=None)}, "starts_at"),
        ({"ends_at": (start + timedelta(hours=1)).replace(tzinfo=None)}, "ends_at"),
        ({"notes": "x" * 2001}, "notes"),
        ({"available_dc_mw": -1}, "available_dc_mw"),
    ):
        with pytest.raises(DomainError) as refused:
            save_incident(*scope, **(values | invalid))
        assert (refused.value.code, refused.value.field) == ("invalid_request", field)
    incident = save_incident(*scope, **values)
    with pytest.raises(DomainError) as unfinished:
        finish_incident(*scope, incident_id=incident.pk, expected_revision=1)
    assert (unfinished.value.code, unfinished.value.field) == ("invalid_request", "ends_at")
# Run once beside this change.
