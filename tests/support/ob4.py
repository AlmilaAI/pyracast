from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING

import pytest
from allauth.account.models import EmailAddress
from django.contrib.auth.models import User
from django.test import Client
from django.urls import reverse
from django.utils import timezone

from pyracast.accounts.authorization import Member
from pyracast.accounts.models import Membership, Tenant, WorkspaceRole
from pyracast.plants.approval import declaration_fingerprint
from pyracast.plants.capacity import Values
from pyracast.plants.models import MountingType, Plant
from pyracast.plants.parameters import PlantParameters
from pyracast.plants.sites import submit_site
from pyracast.regions.models import Region
from tests.support.api import verified_admin
from tests.support.domain import plant_today

if TYPE_CHECKING:
    from django.test.client import _MonkeyPatchedWSGIResponse

APPROVED_AT = datetime(2026, 12, 9, 10, tzinfo=UTC)
MORNING = datetime(2026, 12, 10, 5, 40, tzinfo=UTC)


@dataclass(frozen=True)
class SiteFree:
    tenant: Tenant
    region: Region
    plant: Plant
    member: User
    operator: User
    client: Client


@pytest.fixture
def site_free(monkeypatch: pytest.MonkeyPatch) -> SiteFree:
    monkeypatch.setattr(timezone, "now", lambda: APPROVED_AT)
    member = User.objects.create_user(username="workspace-admin", email="admin@example.com")
    EmailAddress.objects.create(user=member, email=member.email, primary=True, verified=True)
    tenant = Tenant.objects.create(name="Solar workspace")
    Membership.objects.create(tenant=tenant, user=member, role=WorkspaceRole.ADMIN)
    region = submit_site(
        Member(member),
        tenant.pk,
        PlantParameters(
            production_start=plant_today(), name="Solar plant", mounting_type=MountingType.TRACKING
        ),
        Values(76, 100),
        latitude=39,
        longitude=35,
    )
    client, operator = verified_admin()
    return SiteFree(tenant, region, Plant.objects.get(region=region), member, operator, client)


def site_free_approval(region: Region) -> dict[str, object]:
    return {
        "action": "approve",
        "binding_id": "",
        "credential_revision": "",
        "expected_revision": region.revision,
        "expected_status": region.status,
        "declaration": declaration_fingerprint(region.pk),
    }


def approve_without_site(scenario: SiteFree) -> _MonkeyPatchedWSGIResponse:
    url = reverse("admin:workspace_plant", args=(scenario.region.pk,))
    return scenario.client.post(url, site_free_approval(scenario.region))
