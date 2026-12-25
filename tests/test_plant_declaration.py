from dataclasses import replace
from datetime import UTC, date, datetime
from importlib import import_module
from typing import Any

import pytest
from django.contrib.auth.models import User
from django.core.cache import caches
from django.test import Client
from django.urls import reverse
from django.utils import timezone

from pyracast.accounts.authorization import Member
from pyracast.accounts.models import Membership, WorkspaceRole
from pyracast.errors import DomainError, ErrorCode
from pyracast.metering.models import PlantCodeProposal
from pyracast.method_forecasts.capacity_save import save_capacity
from pyracast.plants.capacity import Correct, Values, capacity_rows
from pyracast.plants.models import Plant, PlantSubmission
from pyracast.plants.operations import create_plant
from pyracast.plants.parameters import PlantParameters
from pyracast.plants.serializers import PlantParametersInput
from pyracast.regions.models import AuditEvent, Region
from tests.support.admin_setup import plant_without_declaration
from tests.support.api import verified_admin
from tests.support.concurrency import behind_open_transaction
from tests.support.domain import System, make_system
from tests.support.method_issues import capacity_of
from tests.support.ob4 import SiteFree, approve_without_site, site_free_approval
from tests.support.ob4 import site_free as site_free
from tests.support.openapi import components
from tests.support.plant_operations import make_plant

pytestmark = pytest.mark.django_db(transaction=True)

TODAY = datetime(2026, 12, 9, 22, tzinfo=UTC)
FIRST_ROW = date(2025, 10, 23)
BEFORE_PRODUCTION = "Choose the production start date or a later day."
OUTSIDE_ZONE = "Forecasts are not yet available for plants at this location."
MISTYPED = "This code looks mistyped. Check each character."
EIC_DESCRIPTION = (
    "16 characters once spaces and invisible characters are removed; letters are upper-cased."
)


@pytest.fixture
def workspace(monkeypatch: pytest.MonkeyPatch) -> tuple[System, Client, str]:
    monkeypatch.setattr(timezone, "now", lambda: TODAY)
    system = make_system()
    client = Client()
    client.force_login(system.member)
    caches["throttle"].clear()
    return system, client, f"/api/tenants/{system.tenant.pk}/sites/"


def declaration(**changes: object) -> dict[str, object]:
    return {
        "name": "Istanbul plant",
        "latitude": 41.0082,
        "longitude": 28.9784,
        "mount_card": "ground_fixed",
        "direction": "south",
        "production_start": "2026-06-01",
        "dc_capacity_mw": 100,
        "permitted_power_mw": 80,
        "licence_choice": "licensed",
        "seller": "self",
        "site_equipment": "none",
        **changes,
    }


def test_site_capacity_defaults_to_production_start(
    workspace: tuple[System, Client, str],
) -> None:
    _, client, path = workspace
    response = client.post(path, declaration(), content_type="application/json")

    assert response.status_code == 201, response.content
    plant = response.json()["plant"]
    assert plant["parameters"]["production_start"] == "2026-06-01"
    assert plant["capacity"]["rows"][0]["first_day"] == "2026-06-01"
    stored = PlantSubmission.objects.values("production_start").get(plant_id=plant["id"])
    assert stored["production_start"] == date(2026, 6, 1)


@pytest.mark.parametrize(
    ("field", "value", "message"),
    [
        ("production_start", "2026-12-11", "Choose today or an earlier day."),
        ("eic", "48W00", "Enter 16 characters."),
        ("eic", "48W00000000012_4", "Use only letters A-Z, digits or hyphens."),
        ("eic", "48w\u0131000000001234", "Use only letters A-Z, digits or hyphens."),
        ("eic", "40B0000000000014", MISTYPED),
        ("eic", "40W000000000123-", MISTYPED),
        ("eic", "40W0000000000015", MISTYPED),
        ("eic", "39W000000000123R", MISTYPED),
    ],
)
def test_site_names_the_rejected_declaration_field(
    workspace: tuple[System, Client, str], field: str, value: str, message: str
) -> None:
    _, client, path = workspace
    regions = Region.objects.count()
    response = client.post(path, declaration(**{field: value}), content_type="application/json")

    assert response.status_code == 400, response.content
    assert response.json().get("fields") == {field: message}, response.content
    assert Region.objects.count() == regions
    assert not Plant.objects.exists()
    assert not PlantSubmission.objects.exists()
    assert not PlantCodeProposal.objects.exists()


@pytest.mark.parametrize("mounting", [{}, {"mounting_type": "unknown"}])
def test_plant_parameters_require_a_supported_mounting(mounting: dict[str, str]) -> None:
    serializer = PlantParametersInput(data={"name": "Plant", **mounting})

    assert not serializer.is_valid(), serializer.validated_data
    messages = serializer.errors.get("mounting_type")
    assert messages
    if not mounting:
        assert messages == ["Choose the panel mounting."]


def test_plant_parameters_ask_for_the_missing_production_start() -> None:
    serializer = PlantParametersInput(data={"name": "Plant", "mounting_type": "fixed"})

    assert not serializer.is_valid()
    assert serializer.errors == {"production_start": ["Choose the production start date."]}


def test_plant_parameters_refuse_an_angle_as_an_unknown_field() -> None:
    serializer = PlantParametersInput(
        data={"name": "Plant", "mounting_type": "fixed", "surface_tilt_degrees": 25}
    )

    assert not serializer.is_valid(), serializer.validated_data
    assert set(serializer.errors) == {"non_field_errors"}


@pytest.mark.parametrize(
    ("entered", "stored"),
    [
        (" 40w 0000 0000 0001 4 ", "40W0000000000014"),
        ("40W0000\u00a0000000014", "40W0000000000014"),
        ("\u200b", ""),
        ("\ufeff", ""),
    ],
)
def test_a_declared_eic_ignores_spaces_and_invisible_characters(
    workspace: tuple[System, Client, str], entered: str, stored: str
) -> None:
    _, client, path = workspace
    response = client.post(path, declaration(eic=entered), content_type="application/json")

    assert response.status_code == 201, response.content
    plant = response.json()["plant"]
    assert "eic" not in plant["parameters"]
    assert plant["market_code"] is None
    assert list(PlantCodeProposal.objects.values_list("eic", flat=True)) == (
        [stored] if stored else []
    )


def test_the_customer_api_cannot_confirm_a_plant_code_as_registered(
    workspace: tuple[System, Client, str],
) -> None:
    _, client, path = workspace
    response = client.post(
        path,
        declaration(eic="40W0000000000014", eic_confirmed_as_registered=True),
        content_type="application/json",
    )

    assert response.status_code == 400, response.content
    assert not Plant.objects.exists()


@pytest.mark.parametrize(
    ("component", "prop"),
    [
        ("SiteRegistrationInput", "eic"),
        ("PlantRegistrationInput", "eic"),
        ("PlantCodeOperationInput", "code"),
    ],
)
def test_the_api_describes_the_plant_code_without_a_length_cap(component: str, prop: str) -> None:
    assert components()[component]["properties"][prop] == {
        "type": "string",
        "description": EIC_DESCRIPTION,
    }


def test_market_schedule_import_and_catalog_share_the_eic_matcher() -> None:
    schedules = import_module("pyracast.metering.official_schedules")
    catalog = import_module("pyracast.platform_admin.official_schedule_catalog")

    assert schedules.is_eic is catalog.is_eic


def site_counts() -> tuple[int, int, int]:
    return Region.objects.count(), Plant.objects.count(), AuditEvent.objects.count()


def test_checking_a_location_creates_no_records_and_submit_checks_it_again(
    workspace: tuple[System, Client, str],
) -> None:
    _, client, path = workspace
    point = {"latitude": 41.0082001, "longitude": 28.9784001}
    before = site_counts()
    check = client.post(f"{path}location-check/", point, content_type="application/json")
    assert check.status_code == 204, check.content
    assert site_counts() == before

    occupant = client.post(path, declaration(), content_type="application/json")
    assert occupant.status_code == 201, occupant.content
    for response in (
        client.post(f"{path}location-check/", point, content_type="application/json"),
        client.post(path, declaration(**point), content_type="application/json"),
    ):
        assert response.status_code == 400, response.content
        assert response.json()["code"] == "location_already_exists"
        assert response.json()["region_id"] == occupant.json()["id"]


@pytest.mark.parametrize(
    ("point", "field", "message"),
    [
        ({"latitude": 52.52, "longitude": 13.405}, "latitude", OUTSIDE_ZONE),
        (
            {"latitude": 41, "longitude": 181},
            "longitude",
            "Ensure this value is less than or equal to 180.",
        ),
    ],
)
def test_location_check_names_an_invalid_coordinate(
    workspace: tuple[System, Client, str], point: dict[str, float], field: str, message: str
) -> None:
    _, client, path = workspace
    response = client.post(f"{path}location-check/", point, content_type="application/json")

    assert response.status_code == 400, response.content
    assert response.json()["code"] == "invalid_request"
    assert response.json()["fields"] == {field: message}


def test_location_check_is_for_workspace_administrators(
    workspace: tuple[System, Client, str],
) -> None:
    system, client, path = workspace
    viewer = User.objects.create_user(username="viewer")
    Membership.objects.create(tenant=system.tenant, user=viewer, role=WorkspaceRole.VIEWER)
    client.force_login(viewer)

    response = client.post(
        f"{path}location-check/",
        {"latitude": 41.0082, "longitude": 28.9784},
        content_type="application/json",
    )
    assert response.status_code == 403, response.content


def test_thirty_location_checks_are_allowed_per_hour(workspace: tuple[System, Client, str]) -> None:
    _, client, path = workspace
    point = {"latitude": 41.0082, "longitude": 28.9784}
    for _ in range(30):
        response = client.post(f"{path}location-check/", point, content_type="application/json")
        assert response.status_code == 204, response.content

    response = client.post(f"{path}location-check/", point, content_type="application/json")
    assert response.status_code == 429, response.content
    assert response.json()["code"] == "throttled"


def approved_plant(production_start: date = FIRST_ROW) -> tuple[Client, Plant, str]:
    system = make_system(approved=True)
    plant = create_plant(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        PlantParameters(name="Approved plant", production_start=production_start),
        Values(80, 100, FIRST_ROW, mounting_type="tracking"),
    )
    client = Client()
    client.force_login(system.member)
    path = f"/api/tenants/{system.tenant.pk}/regions/{system.region.pk}/plants/{plant.pk}/"
    return client, plant, path


def production_edit(plant: Plant, start: str, **changes: object) -> dict[str, object]:
    return {
        "name": plant.name,
        "expected_revision": plant.parameters_revision,
        "mounting_type": "tracking",
        "production_start": start,
        **changes,
    }


@pytest.mark.parametrize(("start", "status"), [("2025-08-12", 200), ("2025-10-24", 400)])
def test_production_start_must_be_on_or_before_the_first_capacity_day(
    start: str,
    status: int,
) -> None:
    client, plant, path = approved_plant()
    response = client.put(path, production_edit(plant, start), content_type="application/json")

    assert response.status_code == status, response.content
    if status == 200:
        assert response.json()["current_configuration"]["production_start"] == start
    else:
        assert response.json().get("fields") == {
            "production_start": "Choose 23 October 2025 or an earlier day."
        }, response.content


def add_capacity(client: Client, path: str, day: str) -> Any:
    return client.post(
        f"{path}capacity/",
        {
            "operation": "add",
            "revision": 1,
            "first_day": day,
            "dc_capacity_mw": 95,
            "export_limit_mw": 75,
        },
        content_type="application/json",
    )


def test_a_capacity_row_cannot_start_before_production() -> None:
    client, _, path = approved_plant()
    response = add_capacity(client, path, "2025-10-01")

    assert response.status_code == 400, response.content
    assert response.json()["fields"] == {"first_day": BEFORE_PRODUCTION}


def test_a_production_start_save_accounts_for_a_concurrent_capacity_add() -> None:
    writer, plant, path = approved_plant(date(2025, 8, 12))
    other = Client()
    other.force_login(plant.region.tenant.membership_set.get(role=WorkspaceRole.ADMIN).user)

    def add() -> Any:
        return add_capacity(writer, path, "2025-09-01")

    def move_start() -> Any:
        return other.put(
            path, production_edit(plant, "2025-10-01"), content_type="application/json"
        )

    added, refused = behind_open_transaction(add, move_start)
    assert added.status_code == 200, added.content
    assert refused.status_code == 400, refused.content
    assert refused.json().get("fields") == {
        "production_start": "Choose 1 September 2025 or an earlier day."
    }, refused.content


def test_approval_accepts_an_unchanged_declaration(site_free: SiteFree) -> None:
    response = approve_without_site(site_free)

    assert response.status_code == 302, response.content
    site_free.plant.refresh_from_db()
    assert site_free.plant.current_configuration_id is not None


def test_approval_refuses_a_change_to_the_production_start(
    site_free: SiteFree,
) -> None:
    snapshot = site_free_approval(site_free.region)
    client = Client()
    client.force_login(site_free.member)
    path = (
        f"/api/tenants/{site_free.tenant.pk}/regions/{site_free.region.pk}/"
        f"plants/{site_free.plant.pk}/"
    )
    saved = client.put(
        path, production_edit(site_free.plant, "2025-08-12"), content_type="application/json"
    )
    assert saved.status_code == 200, saved.content

    response = site_free.client.post(f"/admin/plants/{site_free.region.pk}/", snapshot)
    assert response.status_code == 400, response.content
    site_free.plant.refresh_from_db()
    assert site_free.plant.current_configuration_id is None


def test_a_capacity_save_of_a_plant_without_a_declaration_is_refused(
    workspace: tuple[System, Client, str],
) -> None:
    system, _, _ = workspace
    plant = plant_without_declaration(system, system.region, "Damaged plant")
    (row,) = capacity_rows(capacity_of(plant))

    with pytest.raises(DomainError) as refused:
        save_capacity(
            Member(system.member),
            system.tenant.pk,
            system.region.pk,
            plant.pk,
            1,
            Correct(replace(row, export_limit_mw=41)),
        )

    assert refused.value.code == ErrorCode.CONFIGURATION_UNAVAILABLE
    assert [row.export_limit_mw for row in capacity_rows(capacity_of(plant))] == [40]


@pytest.mark.parametrize(("mounting", "arrays"), [("tracking", "assumed"), ("fixed", "declared")])
def test_an_open_technical_details_form_keeps_the_inverter_power_support_corrected(
    monkeypatch: pytest.MonkeyPatch, mounting: str, arrays: str
) -> None:
    system, plant = make_plant(monkeypatch, mounting_type=mounting)
    administrator = Client()
    administrator.force_login(system.member)
    path = f"/api/tenants/{system.tenant.pk}/regions/{system.region.pk}/plants/{plant.pk}/"
    support, _ = verified_admin()
    layout = reverse("admin:workspace_plant_layout", args=(system.region.pk, 1))

    def support_saves(inverter: str) -> None:
        page = support.get(layout).context
        payload: dict[str, object] = {}
        for form in (
            page["form"],
            page["array_formset"].management_form,
            page["station_formset"].management_form,
            *page["array_formset"].forms,
        ):
            for bound in form:
                value = bound.value()
                payload[bound.html_name] = "" if value is None else value
        payload |= {
            "inverter_capacity_mw": inverter,
            "storage_present": "no",
            "other_generation_present": "no",
            "form_action": "save",
        }
        if arrays == "declared":
            payload |= {"arrays-0-tilt": "25", "arrays-0-azimuth": "180"}
        saved = support.post(layout, payload)
        assert saved.status_code == 302, [
            saved.context["form"].errors,
            saved.context["array_formset"].errors,
        ]

    support_saves("110")
    opened = administrator.get(path.removesuffix(f"{plant.pk}/")).json()["results"][0]
    shown = opened["parameters"]
    assert shown["inverter_capacity_mw"] == 110
    assert (shown["mounting_type"] is None) is (arrays == "declared")

    support_saves("120")
    renamed = administrator.put(
        path,
        {
            "name": "Renamed",
            **({"mounting_type": shown["mounting_type"]} if shown["mounting_type"] else {}),
            "production_start": shown["production_start"],
            "inverter_capacity_mw": shown["inverter_capacity_mw"],
            "measurement_basis": shown["measurement_basis"],
            "expected_revision": opened["parameters_revision"],
        },
        content_type="application/json",
    )

    (row,) = capacity_of(plant).rows.all()
    assert (renamed.status_code, row.inverter_capacity_mw) == (409, 120)
# Run once beside this change.
