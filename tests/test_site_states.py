from dataclasses import replace
from datetime import date, timedelta
from typing import Any

import pytest
from django.contrib.auth.models import User
from django.db.models import F
from django.test import Client

from pyracast.accounts.authorization import Member
from pyracast.accounts.models import Membership, WorkspaceRole
from pyracast.connections.models import SiteBinding
from pyracast.plants import operations
from pyracast.plants.approval import decide_review
from pyracast.plants.capacity import Values
from pyracast.plants.models import Plant, PlantCapacityRow
from pyracast.plants.operations import create_plant, revise_plant
from pyracast.plants.parameters import PlantParameters
from pyracast.regions.models import Region
from pyracast.regions.operations import submit_region
from tests.support.budgets import assert_scale_invariant
from tests.support.domain import (
    System,
    declared_start,
    make_system,
    plant_today,
    with_provider_site,
)
from tests.support.errors import raises_code
from tests.support.ob4 import SiteFree, approve_without_site
from tests.support.ob4 import site_free as site_free
from tests.support.plant_operations import make_plant, make_provider_plant
from tests.support.sites import submit_site
from tests.support.trash_operations import provider_sibling_plant, sibling

pytestmark = pytest.mark.django_db(transaction=True)


def _sites(system: System | SiteFree) -> dict[int, dict[str, Any]]:
    client = Client()
    client.force_login(system.member)
    response = client.get(f"/api/tenants/{system.tenant.pk}/sites/")
    assert response.status_code == 200, response.content
    return {row["id"]: row for row in response.json()["results"]}


def _states(system: System | SiteFree, region: Region) -> tuple[str | None, str | None]:
    row = _sites(system)[region.pk]
    return row["attention"], row["edit_blocked_reason"]


def _pending_site(system: System, latitude: float) -> Region:
    return submit_site(
        Member(system.member),
        system.tenant.pk,
        PlantParameters(production_start=plant_today(), name=f"Pending {latitude}"),
        Values(3, 3),
        latitude=latitude,
        longitude=31,
    )


def test_an_approved_plant_with_a_current_connection_needs_no_attention(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, _ = make_plant(monkeypatch)
    assert _states(system, system.region) == (None, None)


def test_an_approved_plant_without_a_provider_site_has_no_edit_block(site_free: SiteFree) -> None:
    assert approve_without_site(site_free).status_code == 302
    assert _states(site_free, site_free.region) == (None, None)


def test_an_approved_plant_remains_editable_with_a_disabled_account(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = make_plant(monkeypatch)
    system = with_provider_site(system)
    system.account.enabled = False
    system.account.save(update_fields=("enabled",))
    revised = revise_plant(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        PlantParameters(
            production_start=declared_start(plant) - timedelta(days=1),
            name="Plant",
        ),
    )
    assert revised.current_configuration_id != plant.current_configuration_id
    assert _states(system, system.region) == (None, None)


@pytest.mark.parametrize(
    ("language", "message"),
    [
        ("en", "Choose 1 January 2000 or a later day."),
        ("tr", "1 Ocak 2000 veya daha sonraki bir gün seçin."),
    ],
)
def test_a_production_start_before_2000_is_refused_on_its_field_in_the_settings(
    monkeypatch: pytest.MonkeyPatch, language: str, message: str
) -> None:
    system, plant = make_plant(monkeypatch)
    client = Client()
    client.force_login(system.member)

    def save(day: str) -> Any:
        return client.put(
            f"/api/tenants/{system.tenant.pk}/regions/{system.region.pk}/plants/{plant.pk}/",
            {
                "name": "Plant",
                "expected_revision": plant.parameters_revision,
                "production_start": day,
            },
            content_type="application/json",
            headers={"accept-language": language},
        )

    refused = save("1999-12-31")
    assert refused.status_code == 400, refused.content
    assert refused.json()["fields"] == {"production_start": message}
    assert save("2000-01-01").status_code == 200


def test_a_start_stored_before_2000_does_not_block_other_settings(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = make_plant(monkeypatch)
    scope = (Member(system.member), system.tenant.pk, system.region.pk, plant.pk)
    stored = PlantParameters(production_start=date(226, 3, 8), name="Plant")
    with monkeypatch.context() as before_the_bound:
        before_the_bound.setattr(operations, "check_production_start", lambda *_: None)
        revise_plant(*scope, stored)

    renamed = revise_plant(*scope, replace(stored, name="Renamed"))

    assert renamed.name == "Renamed"


def test_a_suspended_plant_is_marked_and_its_technical_details_are_refused_with_the_reason(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = make_plant(monkeypatch)
    decide_review(system.admin, system.region.pk, "suspend", reason="Paused by support.")
    client = Client()
    client.force_login(system.member)
    response = client.put(
        f"/api/tenants/{system.tenant.pk}/regions/{system.region.pk}/plants/{plant.pk}/",
        {
            "name": "Plant",
            "expected_revision": plant.parameters_revision,
            "production_start": declared_start(plant),
        },
        content_type="application/json",
    )
    assert response.status_code == 400, response.content
    assert response.json()["code"] == "plant_edit_blocked"
    assert "suspended" in response.json()["message"]
    assert Plant.objects.get(pk=plant.pk).current_configuration_id == plant.current_configuration_id
    assert _states(system, system.region) == ("suspended", "suspended")


def test_a_rejected_plant_needs_attention_and_stays_editable() -> None:
    system = make_system()
    region = _pending_site(system, 37)
    decide_review(system.admin, region.pk, "reject", reason="Wrong capacity.")
    assert _states(system, region) == ("review_rejected", None)


def test_a_pending_plant_needs_no_attention() -> None:
    system = make_system()
    region = _pending_site(system, 37)
    assert _states(system, region) == (None, None)


def test_a_location_without_a_plant_needs_its_setup_completed() -> None:
    system = make_system()
    assert _states(system, system.region) == ("setup_incomplete", None)


def test_a_suspended_location_without_a_plant_refuses_setup_and_writes_no_plant() -> None:
    system = make_system(approved=True)
    decide_review(system.admin, system.region.pk, "suspend", reason="Paused by support.")
    with raises_code("plant_edit_blocked"):
        create_plant(
            Member(system.member),
            system.tenant.pk,
            system.region.pk,
            PlantParameters(production_start=plant_today(), name="Site"),
            Values(5, 5),
        )
    assert not Plant.objects.filter(region=system.region).exists()
    assert _states(system, system.region) == ("suspended", "suspended")


def test_a_rejected_location_without_a_plant_records_the_setup_for_its_resubmission() -> None:
    system = make_system()
    decide_review(system.admin, system.region.pk, "reject", reason="Add the plant.")
    plant = create_plant(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        PlantParameters(production_start=plant_today(), name="Site"),
        Values(5, 5),
    )
    assert PlantCapacityRow.objects.get(capacity__plant=plant).dc_capacity_mw == 5


@pytest.mark.django_db(transaction=True, databases=["default", "auth_cache"])
def test_the_site_list_reads_a_fixed_number_of_statements_at_one_and_ten_times_the_plants(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, _ = make_provider_plant(monkeypatch)
    added = 0

    def seed(count: int) -> None:
        nonlocal added
        for _ in range(count):
            added += 1
            broken = provider_sibling_plant(system)
            SiteBinding.objects.filter(region=broken.region).update(
                validated_credential_revision=F("validated_credential_revision") + 1
            )
            suspended = sibling(system)
            create_plant(
                Member(system.member),
                system.tenant.pk,
                suspended.pk,
                PlantParameters(production_start=plant_today(), name=f"Suspended {added}"),
                Values(2, 2),
            )
            decide_review(system.admin, suspended.pk, "suspend", reason="Paused.")
            rejected = _pending_site(system, 39.9 + added / 100)
            decide_review(system.admin, rejected.pk, "reject", reason="Wrong.")
            submit_region(
                Member(system.member),
                system.tenant.pk,
                name=f"Location {added}",
                latitude=39.8 + added / 100,
                longitude=32.8,
            )

    client = Client()
    client.force_login(system.member)
    url = f"/api/tenants/{system.tenant.pk}/sites/"
    assert_scale_invariant(seed, lambda: client.get(url), small=1, large=10)
    rows = client.get(url).json()["results"]
    assert len(rows) == 41
    attention = [row["attention"] for row in rows]
    assert attention.count(None) == 11
    assert attention.count("suspended") == 10
    assert attention.count("review_rejected") == 10
    assert attention.count("setup_incomplete") == 10


def test_a_location_already_in_the_portfolio_names_the_plant_that_holds_it() -> None:
    system = make_system()
    region = _pending_site(system, 37)
    client = Client()
    client.force_login(system.member)
    response = client.post(
        f"/api/tenants/{system.tenant.pk}/sites/",
        {
            "name": "Second",
            "latitude": 37,
            "longitude": 31,
            "mount_card": "ground_fixed",
            "direction": "south",
            "dc_capacity_mw": 4,
            "permitted_power_mw": 4,
            "production_start": "2025-10-23",
            "licence_choice": "licensed",
            "seller": "self",
            "site_equipment": "none",
        },
        content_type="application/json",
    )
    assert response.status_code == 400, response.content
    assert response.json()["code"] == "location_already_exists"
    assert response.json()["region_id"] == region.pk


def _region_in(system: System, state: str, *, with_plant: bool) -> Region:
    if with_plant:
        create_plant(
            Member(system.member),
            system.tenant.pk,
            system.region.pk,
            PlantParameters(production_start=plant_today(), name="Plant"),
            Values(5, 5),
        )
    if state == "connection_stopped":
        account = with_provider_site(system).account
        account.credential_revision += 1
        account.save(update_fields=("credential_revision",))
    elif state in {"suspended", "rejected"}:
        decision = "suspend" if state == "suspended" else "reject"
        decide_review(system.admin, system.region.pk, decision, reason="Decided.")
    return system.region


@pytest.mark.parametrize(
    ("state", "with_plant", "expected"),
    [
        ("pending", True, (None, None)),
        ("pending", False, ("setup_incomplete", None)),
        ("approved", True, (None, None)),
        ("approved", False, ("setup_incomplete", None)),
        ("connection_stopped", True, (None, None)),
        ("connection_stopped", False, ("setup_incomplete", None)),
        ("suspended", True, ("suspended", "suspended")),
        ("suspended", False, ("suspended", "suspended")),
        ("rejected", True, ("review_rejected", None)),
        ("rejected", False, ("setup_incomplete", None)),
    ],
)
def test_attention_follows_suspension_setup_and_review_status(
    state: str, with_plant: bool, expected: tuple[str | None, str | None]
) -> None:
    system = make_system(approved=state in {"approved", "connection_stopped", "suspended"})
    region = _region_in(system, state, with_plant=with_plant)
    assert _states(system, region) == expected


def test_a_save_that_is_both_blocked_and_stale_is_refused_for_the_block(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = make_plant(monkeypatch)
    decide_review(system.admin, system.region.pk, "suspend", reason="Paused by support.")
    with raises_code("plant_edit_blocked"):
        revise_plant(
            Member(system.member),
            system.tenant.pk,
            system.region.pk,
            plant.pk,
            PlantParameters(
                production_start=declared_start(plant) - timedelta(days=1),
                name="Plant",
            ),
            expected_revision=plant.parameters_revision + 1,
        )


@pytest.mark.parametrize(
    ("role", "status", "code"),
    [
        (WorkspaceRole.VIEWER, 403, "workspace_admin_required"),
        (None, 403, "membership_required"),
    ],
)
def test_a_viewer_or_an_outsider_writing_to_a_blocked_plant_learns_only_the_refused_access(
    monkeypatch: pytest.MonkeyPatch, role: WorkspaceRole | None, status: int, code: str
) -> None:
    system, plant = make_plant(monkeypatch)
    decide_review(system.admin, system.region.pk, "suspend", reason="Paused by support.")
    user = User.objects.create(username="writer")
    if role is not None:
        Membership.objects.create(user=user, tenant=system.tenant, role=role)
    client = Client()
    client.force_login(user)
    response = client.put(
        f"/api/tenants/{system.tenant.pk}/regions/{system.region.pk}/plants/{plant.pk}/",
        {
            "name": "Plant",
            "expected_revision": plant.parameters_revision,
            "production_start": declared_start(plant),
        },
        content_type="application/json",
    )
    assert (response.status_code, response.json()["code"]) == (status, code)
    assert "suspended" not in response.json()["message"]
    assert Plant.objects.get(pk=plant.pk).parameters_revision == plant.parameters_revision
