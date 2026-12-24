from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from threading import Barrier
from typing import Any

import pytest
from django.contrib.auth.models import User
from django.core.exceptions import ValidationError
from django.db import IntegrityError, close_old_connections, connection, transaction
from django.test import Client
from django.utils import timezone
from rest_framework.serializers import ListSerializer

from pyracast.accounts.authorization import Member
from pyracast.accounts.models import Membership, Tenant, WorkspaceRole
from pyracast.forecasts.models import CollectionJob
from pyracast.forecasts.validation import validate_binding
from pyracast.plants.capacity import Values
from pyracast.plants.models import Plant, PlantConfiguration, PlantSubmission
from pyracast.plants.operations import create_plant, revise_plant
from pyracast.plants.parameters import PlantParameters
from pyracast.plants.sites import site_queryset, sites
from pyracast.regions.models import Region, RegionLocationChangeRequest
from pyracast.regions.operations import (
    configure_binding,
    request_location_change,
    submit_region,
)
from pyracast.trash import purge_expired, restore_region, trash_region
from tests.support.approvals import approve_region
from tests.support.domain import (
    NOW,
    FakeAdapter,
    System,
    declared_start,
    make_system,
    plant_today,
    with_provider_site,
)
from tests.support.errors import raises_code
from tests.support.sites import submit_site

pytestmark = pytest.mark.django_db(transaction=True)


def site_values(**updates: Any) -> dict[str, Any]:
    return {
        "name": "New plant",
        "latitude": 41.1234561,
        "longitude": 30.1234561,
        "mount_card": "ground_fixed",
        "direction": "south",
        "dc_capacity_mw": 120,
        "permitted_power_mw": 100,
        "production_start": plant_today(),
        "licence_choice": "licensed",
        "seller": "self",
        "site_equipment": "none",
        **updates,
    }


def submitted(actor: User, tenant_id: int, **updates: Any) -> Region:
    values: dict[str, Any] = {
        "name": "New plant",
        "latitude": 41.1234561,
        "longitude": 30.1234561,
        "dc_capacity_mw": 120,
        "inverter_capacity_mw": None,
        "export_limit_mw": 100,
        "measurement_basis": "net_export",
        "mounting_type": "fixed",
        "production_start": plant_today(),
        **updates,
    }
    location = {name: values.pop(name) for name in ("latitude", "longitude")}
    capacity = Values(
        values.pop("export_limit_mw"),
        values.pop("dc_capacity_mw"),
        values.pop("capacities_from", None),
        mounting_type=values.pop("mounting_type", "fixed"),
        inverter_capacity_mw=values.pop("inverter_capacity_mw", None),
    )
    return submit_site(Member(actor), tenant_id, PlantParameters(**values), capacity, **location)


def pending_plant(system: System) -> Plant:
    return create_plant(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        PlantParameters(production_start=plant_today(), name="Pending"),
        Values(120, 120),
    )


def test_combined_site_api_saves_technical_submission_before_provider_approval() -> None:
    system = make_system()
    client = Client()
    client.force_login(system.member)
    base = f"/api/tenants/{system.tenant.pk}/sites/"
    response = client.post(base, site_values(), content_type="application/json")
    assert response.status_code == 201, response.content
    site = response.json()
    assert site["status"] == "pending"
    assert site["latitude"] == 41.123456
    assert site["plant"]["current_configuration"] is None
    assert site["plant"]["capacity"]["rows"][0]["dc_capacity_mw"] == 120
    assert site["plant"]["capacity"]["rows"][0]["inverter_capacity_mw"] is None
    assert site["plant"]["capacity"]["rows"][0]["export_limit_mw"] == 100
    assert PlantConfiguration.objects.count() == CollectionJob.objects.count() == 0
    rows = client.get(base).json()["results"]
    assert rows[0]["plant"] is None
    assert rows[1] == site
    plant_url = (
        f"/api/tenants/{system.tenant.pk}/regions/{site['id']}/plants/{site['plant']['id']}/"
    )
    updated = client.put(
        plant_url,
        {
            "name": "Updated",
            "expected_revision": 1,
            "production_start": plant_today(),
        },
        content_type="application/json",
    )
    assert updated.status_code == 200
    assert updated.json()["current_configuration"] is None
    assert updated.json()["name"] == "Updated"
    changed = client.post(
        f"{plant_url}capacity/",
        {
            "operation": "correct",
            "revision": 1,
            "entry": 1,
            "first_day": site["plant"]["capacity"]["rows"][0]["first_day"],
            "dc_capacity_mw": 130,
            "export_limit_mw": 100,
            "inverter_station_count": None,
        },
        content_type="application/json",
    )
    assert changed.status_code == 200, changed.content
    assert changed.json()["current_configuration"] is None
    assert changed.json()["capacity"]["rows"][0]["dc_capacity_mw"] == 130
    assert PlantSubmission.objects.count() == 1


def test_site_declaration_records_capacity_from_the_plant_local_day(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system = make_system()
    monkeypatch.setattr(timezone, "now", lambda: datetime(2026, 12, 9, 22, tzinfo=UTC))
    client = Client()
    client.force_login(system.member)
    response = client.post(
        f"/api/tenants/{system.tenant.pk}/sites/",
        site_values(dc_capacity_mw=50, permitted_power_mw=40),
        content_type="application/json",
    )
    assert response.status_code == 201, response.content
    plant = response.json()["plant"]
    assert plant["capacity"] == {
        "revision": 1,
        "rows": [
            {
                "entry": 1,
                "first_day": "2026-12-10",
                "dc_capacity_mw": 50,
                "export_limit_mw": 40,
                "inverter_capacity_mw": None,
                "inverter_station_count": None,
                "state": "current",
                "arrays": [
                    {
                        "position": 1,
                        "dc_share": "1.000000",
                        "placement": "ground",
                        "mount": "fixed",
                        "tilt": 32.0,
                        "azimuth": 180.0,
                        "axis_azimuth": None,
                        "gcr": None,
                        "max_angle": None,
                        "backtrack": None,
                        "other_description": "",
                        "bifacial": None,
                        "bifaciality": None,
                        "gamma_pdc": -0.0035,
                        "thermal_class": "freestanding",
                        "field_sources": {
                            "gamma_pdc": "assumed",
                            "thermal_class": "assumed",
                            "tilt": "assumed",
                        },
                    }
                ],
                "stations": [],
                "storage": {
                    "present": False,
                    "power_mw": None,
                    "energy_mwh": None,
                    "coupling": None,
                    "charges_from_grid": None,
                    "in_licence": None,
                    "in_market_unit": None,
                },
                "other_generation": {
                    "present": False,
                    "kind": "",
                    "power_mw": None,
                    "in_licence": None,
                    "in_market_unit": None,
                },
                "field_sources": {},
            }
        ],
    }
    from django.apps import apps

    assert (
        apps.get_model("plants", "PlantCapacity")._default_manager.get(plant_id=plant["id"]).origin
        == "workspace"
    )


@pytest.mark.parametrize(
    ("field", "value", "message"),
    [
        ("production_start", "2026-12-11", "Choose today or an earlier day."),
        ("production_start", "0226-03-08", "Choose 1 January 2000 or a later day."),
        ("permitted_power_mw", 0, "Enter a value above 0."),
    ],
)
def test_site_declarations_require_a_current_capacity_pair(
    monkeypatch: pytest.MonkeyPatch, field: str, value: object, message: str
) -> None:
    system = make_system()
    monkeypatch.setattr(timezone, "now", lambda: datetime(2026, 12, 10, 5, 40, tzinfo=UTC))
    client = Client()
    client.force_login(system.member)
    values = site_values()
    values[field] = value
    response = client.post(
        f"/api/tenants/{system.tenant.pk}/sites/",
        values,
        content_type="application/json",
    )
    assert response.status_code == 400, response.content
    assert response.json()["fields"] == {field: message}


def test_site_api_rejects_invalid_values_and_cross_tenant_access_atomically() -> None:
    system = make_system()
    client = Client()
    client.force_login(system.member)
    base = f"/api/tenants/{system.tenant.pk}/sites/"
    for updates in ({"dc_capacity_mw": 0}, {"mount_card": "unknown"}, {"secret": "unaccepted"}):
        response = client.post(base, site_values(**updates), content_type="application/json")
        assert response.status_code == 400
    assert Region.objects.count() == 1
    assert not Plant.objects.exists()
    other = Tenant.objects.create(name="Other")
    assert client.get(f"/api/tenants/{other.pk}/sites/").status_code == 403
    assert (
        client.post(
            f"/api/tenants/{other.pk}/sites/", site_values(), content_type="application/json"
        ).status_code
        == 403
    )
    assert Region.objects.count() == 1


def test_site_list_prepares_plants_without_per_row_queries(django_assert_num_queries: Any) -> None:
    system = make_system()
    for index in range(4):
        submitted(system.member, system.tenant.pk, latitude=39.9 + index / 100)
    from pyracast.method_forecasts.readiness import with_readiness
    from pyracast.plants.site_api import SiteOutput

    with django_assert_num_queries(2):
        page = sites(
            list(site_queryset(system.tenant.pk)),
            with_readiness(Plant.objects.all(), timezone.now()),
        )
        rows = ListSerializer(page, child=SiteOutput()).data
    assert len(rows) == 5


def test_approval_materializes_submission_once_and_preserves_customer_declaration() -> None:
    system = with_provider_site(make_system())
    plant = pending_plant(system)
    submission = PlantSubmission.objects.get(plant=plant)
    revise_plant(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        PlantParameters(
            production_start=declared_start(plant),
            name="Declared",
            measurement_basis="ac_generation",
        ),
    )
    validate_binding(system.admin, system.binding.pk, FakeAdapter(), NOW)
    job = approve_region(
        system.admin, system.region.pk, system.binding.pk, NOW, verified_market_code=False
    ).job
    repeated_job = approve_region(
        system.admin, system.region.pk, system.binding.pk, NOW, verified_market_code=False
    ).job
    assert job is not None
    assert repeated_job is not None
    assert repeated_job.pk == job.pk
    plant.refresh_from_db()
    assert plant.current_configuration is not None
    assert plant.current_configuration.measurement_basis == "ac_generation"
    assert plant.current_configuration.binding_id == system.binding.pk
    assert PlantConfiguration.objects.count() == 1
    submission.refresh_from_db()
    assert submission.measurement_basis == "ac_generation"
    revise_plant(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        PlantParameters(
            production_start=declared_start(plant),
            name="Later",
            measurement_basis="net_export",
        ),
    )
    submission.refresh_from_db()
    assert submission.measurement_basis == "ac_generation"
    assert PlantConfiguration.objects.count() == 2


def test_invalid_approval_keeps_submission_and_creates_no_configuration() -> None:
    system = with_provider_site(make_system())
    plant = pending_plant(system)
    with pytest.raises(ValidationError, match="Validate the current setup"):
        approve_region(
            system.admin, system.region.pk, system.binding.pk, NOW, verified_market_code=False
        )
    plant.refresh_from_db()
    assert plant.current_configuration_id is None
    assert not PlantConfiguration.objects.exists()
    assert not CollectionJob.objects.exists()


def test_reapproval_rebinds_current_technical_parameters_without_rewriting_history() -> None:
    system = with_provider_site(make_system())
    plant = pending_plant(system)
    validate_binding(system.admin, system.binding.pk, FakeAdapter(), NOW)
    approve_region(
        system.admin, system.region.pk, system.binding.pk, NOW, verified_market_code=False
    )
    plant = revise_plant(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        PlantParameters(
            production_start=declared_start(plant),
            name="Revised",
            measurement_basis="ac_generation",
        ),
    )
    previous = plant.current_configuration
    assert previous is not None
    replacement = configure_binding(
        system.admin,
        system.region.pk,
        provider_account_id=system.account.pk,
        site_id="replacement",
        capacity_kw=2,
        capacity_semantics_verified=True,
    )
    validate_binding(system.admin, replacement.pk, FakeAdapter(), NOW)
    approve_region(system.admin, system.region.pk, replacement.pk, NOW, verified_market_code=False)
    plant.refresh_from_db()
    previous.refresh_from_db()
    assert plant.current_configuration is not None
    assert plant.current_configuration.revision == 3
    assert plant.current_configuration.binding_id == replacement.pk
    assert plant.current_configuration.measurement_basis == "ac_generation"
    assert previous.binding_id == system.binding.pk
    assert PlantSubmission.objects.get(plant=plant).measurement_basis == "net_export"
    system.region.refresh_from_db()
    system.region.status = "suspended"
    system.region.save(update_fields=("status",))
    approve_region(system.admin, system.region.pk, replacement.pk, NOW, verified_market_code=False)
    assert PlantConfiguration.objects.count() == 3


def test_approval_rejects_missing_technical_declaration_atomically() -> None:
    system = with_provider_site(make_system())
    Plant.objects.create(region=system.region, name="Incomplete legacy plant")
    validate_binding(system.admin, system.binding.pk, FakeAdapter(), NOW)
    with raises_code("plant_submission_required"):
        approve_region(
            system.admin, system.region.pk, system.binding.pk, NOW, verified_market_code=False
        )
    system.region.refresh_from_db()
    assert system.region.status == "pending"
    assert system.region.approved_binding_id is None
    assert not PlantConfiguration.objects.exists()
    assert not CollectionJob.objects.exists()


def test_duplicate_locations_use_six_decimal_tenant_scoped_identity() -> None:
    system = make_system()
    site = submitted(system.member, system.tenant.pk)
    with raises_code("location_already_exists"):
        submitted(system.member, system.tenant.pk, latitude=41.1234562)
    other = Tenant.objects.create(name="Other")
    Membership.objects.create(user=system.member, tenant=other, role=WorkspaceRole.ADMIN)
    assert submitted(system.member, other.pk).pk != site.pk
    with pytest.raises(IntegrityError), transaction.atomic():
        Region.objects.create(
            tenant=system.tenant,
            name="Direct",
            latitude=41.1234563,
            longitude=30.1234563,
            timezone="UTC",
        )


def test_one_plant_per_location_and_restore_rejects_a_replacement_location() -> None:
    system = make_system()
    plant = pending_plant(system)
    parent = (Member(system.member), system.tenant.pk, system.region.pk)
    with raises_code("location_already_has_plant"):
        pending_plant(system)
    with pytest.raises(IntegrityError), transaction.atomic():
        Plant.objects.create(region=system.region, name="Direct")
    trash_region(*parent)
    replacement_region = submit_region(
        Member(system.member),
        system.tenant.pk,
        name="Replacement",
        latitude=40,
        longitude=29,
    )
    with raises_code("location_already_exists"):
        restore_region(*parent)
    trash_region(Member(system.member), system.tenant.pk, replacement_region.pk)
    assert restore_region(*parent).deleted_at is None
    assert PlantSubmission.objects.filter(plant=plant).exists()


def test_a_location_request_onto_another_plant_is_refused_without_changing_approval() -> None:
    system = make_system(approved=True)
    submitted(system.member, system.tenant.pk)
    with raises_code("location_already_exists"):
        request_location_change(
            Member(system.member),
            system.region.pk,
            system.tenant.pk,
            expected_revision=1,
            latitude=41.1234562,
            longitude=30.1234562,
        )
    system.region.refresh_from_db()
    assert system.region.status == "approved"
    assert not RegionLocationChangeRequest.objects.exists()


@pytest.mark.parametrize("kind", ["site", "plant"])
def test_concurrent_site_and_plant_submission_preserve_uniqueness(kind: str) -> None:
    system = make_system()
    barrier = Barrier(2)

    def submit() -> str:
        close_old_connections()
        try:
            actor = User.objects.get(pk=system.member.pk)
            barrier.wait(timeout=10)
            if kind == "site":
                submitted(actor, system.tenant.pk)
            else:
                create_plant(
                    Member(actor),
                    system.tenant.pk,
                    system.region.pk,
                    PlantParameters(production_start=plant_today(), name="PV"),
                    Values(1, 1),
                )
            return "created"
        except ValidationError:
            return "duplicate"
        finally:
            connection.close()

    with ThreadPoolExecutor(max_workers=2) as executor:
        outcomes = list(executor.map(lambda _: submit(), range(2)))
    assert sorted(outcomes) == ["created", "duplicate"]
    assert Plant.objects.count() == PlantSubmission.objects.count() == 1


def test_pending_submission_is_purged_with_its_plant() -> None:
    system = make_system()
    plant = pending_plant(system)
    trash_region(Member(system.member), system.tenant.pk, system.region.pk)
    from pyracast.trash import RETENTION

    assert purge_expired(timezone.now() + RETENTION) == {"regions": 1, "plants": 1}
    assert not PlantSubmission.objects.filter(plant_id=plant.pk).exists()


def test_site_creation_requires_regime_answers_and_accepts_optional_feeds_consumer() -> None:
    system = make_system()
    client = Client()
    client.force_login(system.member)
    base = f"/api/tenants/{system.tenant.pk}/sites/"
    payload = {
        "name": "Regime Site",
        "latitude": 40.5,
        "longitude": 31.5,
        "mount_card": "ground_fixed",
        "direction": "south",
        "dc_capacity_mw": 10.0,
        "permitted_power_mw": 8.0,
        "production_start": plant_today().isoformat(),
        "site_equipment": "none",
    }

    missing = client.post(base, payload, content_type="application/json")
    assert missing.status_code == 400
    assert "licence_choice" in missing.json()["fields"]

    mismatched = client.post(
        base,
        {**payload, "licence_choice": "unlicensed_all_grid", "seller": "self"},
        content_type="application/json",
    )
    assert mismatched.status_code == 400
    assert "seller" in mismatched.json()["fields"]

    licensed_with_surplus = client.post(
        base,
        {
            **payload,
            "licence_choice": "licensed",
            "seller": "self",
            "surplus_to_grid": "yes",
        },
        content_type="application/json",
    )
    assert licensed_with_surplus.status_code == 400
    assert "surplus_to_grid" in licensed_with_surplus.json()["fields"]

    created = client.post(
        base,
        {
            **payload,
            "licence_choice": "unlicensed_own_site",
            "surplus_to_grid": "yes",
        },
        content_type="application/json",
    )
    assert created.status_code == 201, created.content
    regime = created.json()["plant"]["regime"]
    assert regime["revision"] == 1
    row = regime["rows"][0]
    assert row["first_day"] == plant_today().isoformat()
    assert row["licence_kind"] == "unlicensed"
    assert row["seller"] == "incumbent_supplier"
    assert row["grid_level"] == "distribution"
    assert row["field_sources"]["grid_level"] == "assumed"
    assert row["feeds_consumer_at_connection_point"] is True
    assert row["field_sources"]["feeds_consumer_at_connection_point"] == "declared"
