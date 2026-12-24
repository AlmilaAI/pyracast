import re

import pytest
from django.contrib.auth.models import User
from django.test import Client
from django.urls import reverse
from django.utils import timezone

from pyracast.plants.models import PlantCapacityRow
from pyracast.regions.models import AuditEvent, Region
from tests.support.admin_setup import (
    form_fields,
    plant_without_declaration,
    setup_url,
    submitted_plant,
)
from tests.support.api import verified_admin
from tests.support.domain import make_system

pytestmark = pytest.mark.django_db(transaction=True)


def visible_text(html: str) -> str:
    return re.sub(r"<[^>]*>", "", html)


def test_admin_reviews_and_approves_the_submitted_plant() -> None:
    system = make_system()
    plant = submitted_plant(system)
    client, _ = verified_admin()

    page = client.get(setup_url(system))

    assert page.status_code == 200
    assert b"Customer solar park" in page.content
    assert b"4.2" in page.content
    assert page.context["can_approve"] is True
    assert setup_url(system).encode() in client.get("/admin/regions/region/").content
    approval = {**form_fields(page.content, "approve"), "action": "approve"}
    assert client.post(setup_url(system), approval).status_code == 302
    system.region.refresh_from_db()
    plant.refresh_from_db()
    assert system.region.status == "approved"
    assert plant.current_configuration is not None
    assert PlantCapacityRow.objects.get(capacity__plant=plant).dc_capacity_mw == 4.2
    assert AuditEvent.objects.filter(region=system.region, action="region_approved").count() == 1


@pytest.mark.parametrize("identity", ["anonymous", "member", "staff", "unverified_admin"])
def test_setup_requires_superuser_and_mfa(identity: str) -> None:
    system = make_system()
    client = Client()
    if identity != "anonymous":
        user = User.objects.create_user(
            username=f"setup-{identity}",
            is_staff=identity in {"staff", "unverified_admin"},
            is_superuser=identity == "unverified_admin",
        )
        client.force_login(user)
    for method in (client.get, client.post):
        assert method(setup_url(system)).status_code == 302


def test_setup_csrf_deleted_regions_and_missing_plant_states() -> None:
    system = make_system()
    client, _ = verified_admin()
    csrf_client = Client(enforce_csrf_checks=True)
    csrf_client.cookies = client.cookies
    assert csrf_client.post(setup_url(system), {"action": "approve"}).status_code == 403
    region = Region.objects.create(
        tenant=system.tenant, name="Empty", latitude=41, longitude=30, timezone="Europe/Istanbul"
    )
    response = client.get(reverse("admin:workspace_plant", args=(region.pk,)))
    assert response.status_code == 200
    assert b"No plant has been submitted" in response.content
    assert b'value="approve"' not in response.content
    plant_without_declaration(system, region, "Legacy plant")
    response = client.get(reverse("admin:workspace_plant", args=(region.pk,)))
    assert b"No saved technical details or customer submission" in response.content
    system.region.deleted_at = timezone.now()
    system.region.save(update_fields=("deleted_at",))
    assert client.get(setup_url(system)).status_code == 404


def test_stale_action_fields_ask_for_a_reload_without_naming_form_keys() -> None:
    system = make_system()
    client, _ = verified_admin()
    url = setup_url(system)

    response = client.post(url, {"action": "approve"})

    assert response.status_code == 400
    html = response.content.decode()
    assert f'<li>This field is required. <a href="{url}">Reload this page</a></li>' in html
    for key in ("__all__", "expected_revision", "declaration"):
        assert key not in visible_text(html)
