from datetime import timedelta

import pytest
from django.contrib.auth.models import User
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import IntegrityError, transaction

from pyracast.accounts.authorization import (
    Member,
    authorize,
    require_platform_admin,
)
from pyracast.accounts.models import Membership, Tenant
from pyracast.connections.models import ProviderAccount
from pyracast.plants.approval import ReviewDecision, decide_review
from pyracast.regions.models import AuditEvent, Region
from pyracast.regions.operations import (
    approve_location_change,
    request_location_change,
    submit_region,
    validate_location,
)
from tests.support.admin_setup import submitted_plant
from tests.support.approvals import approve_region
from tests.support.domain import NOW, make_system

pytestmark = pytest.mark.django_db(transaction=True)


def test_tenant_and_platform_authorization() -> None:
    system = make_system()
    other = Tenant.objects.create(name="Other")
    with pytest.raises(PermissionDenied):
        authorize(Member(system.member), other.pk)
    with pytest.raises(PermissionDenied):
        require_platform_admin(system.member)
    system.admin.is_active = False
    with pytest.raises(PermissionDenied):
        require_platform_admin(system.admin)
    User.objects.filter(pk=system.member.pk).update(is_active=False)
    with pytest.raises(PermissionDenied):
        authorize(Member(system.member), system.tenant.pk)


@pytest.mark.parametrize(
    ("latitude", "longitude"),
    [
        (float("nan"), 0),
        (91, 0),
        (0, float("inf")),
        (0, -181),
        (0, 0),
    ],
)
def test_location_rejects_invalid_values(latitude: float, longitude: float) -> None:
    with pytest.raises(ValidationError):
        validate_location(latitude, longitude)


@pytest.mark.parametrize("name", [" ", "x" * 201])
def test_region_names_are_bounded(name: str) -> None:
    system = make_system()
    with pytest.raises(ValidationError):
        submit_region(
            Member(system.member),
            system.tenant.pk,
            name=name,
            latitude=39,
            longitude=35,
        )


def test_a_move_returns_an_approved_plant_to_review_until_it_is_approved_again() -> None:
    system = make_system(approved=True)
    submitted_plant(system)
    change = request_location_change(
        Member(system.member),
        system.region.pk,
        system.tenant.pk,
        expected_revision=1,
        latitude=39,
        longitude=35,
    )
    approve_location_change(system.admin, change.pk, expected_revision=change.base_revision)
    changed = Region.objects.get(pk=system.region.pk)
    assert (changed.revision, changed.status, changed.approved_at) == (2, "pending", None)
    assert approve_region(system.admin, changed.pk, NOW, verified_market_code=False)
    changed.refresh_from_db()
    assert (changed.status, changed.approved_revision, changed.approved_at) == ("approved", 2, NOW)


def test_approval_is_atomic_idempotent_and_permissions_checked() -> None:
    system = make_system()
    with pytest.raises(ValidationError):
        approve_region(system.admin, system.region.pk, NOW, verified_market_code=False)
    submitted_plant(system)
    assert approve_region(system.admin, system.region.pk, NOW, verified_market_code=False)
    assert not approve_region(
        system.admin,
        system.region.pk,
        NOW + timedelta(seconds=1),
        verified_market_code=False,
    )
    assert AuditEvent.objects.filter(action="region_approved").count() == 1
    assert decide_review(system.admin, system.region.pk, ReviewDecision.SUSPEND, reason="Paused.")
    assert Region.objects.get(pk=system.region.pk).status == "suspended"
    assert AuditEvent.objects.filter(action="region_suspended").count() == 1
    with pytest.raises(ValidationError):
        decide_review(system.admin, system.region.pk, ReviewDecision.REJECT, reason="Refused.")
    with pytest.raises(ValidationError):
        decide_review(system.admin, system.region.pk, "approved", reason="Approved.")
    with pytest.raises(ValidationError):
        approve_region(
            system.admin,
            system.region.pk,
            NOW.replace(tzinfo=None),
            verified_market_code=False,
        )


@pytest.mark.parametrize("field", ["approved_revision", "approved_at"])
def test_an_approved_region_requires_approval_metadata_in_the_database(field: str) -> None:
    system = make_system(approved=True)
    region = Region.objects.filter(pk=system.region.pk)
    region.update(approved_binding=None)
    with pytest.raises(IntegrityError, match="region_status_approved_revision_chk"):
        region.update(**{field: None})
    region.update(status="suspended", **{field: None})
    with pytest.raises(IntegrityError, match="region_status_approved_revision_chk"):
        region.update(status="approved")


def test_database_rejects_duplicate_canonical_account_and_membership() -> None:
    system = make_system()
    with pytest.raises(IntegrityError), transaction.atomic():
        Membership.objects.create(user=system.member, tenant=system.tenant)
    with pytest.raises(IntegrityError), transaction.atomic():
        ProviderAccount.objects.create(
            provider=" FIXTURE ",
            external_account_id="CUSTOMER",
            encrypted_api_key="",
        )
