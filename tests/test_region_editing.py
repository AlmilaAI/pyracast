from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from threading import Barrier
from typing import Any

import pytest
from django.contrib.auth.models import User
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import close_old_connections, connection
from django.test import Client
from django.test.utils import CaptureQueriesContext

from pyracast.accounts.authorization import Member
from pyracast.accounts.models import Membership, Tenant, WorkspaceRole
from pyracast.connections.models import SiteBinding
from pyracast.connections.operations import create_account
from pyracast.errors import ConflictError
from pyracast.forecasts.validation import validate_binding
from pyracast.regions.models import AuditEvent, Region, RegionLocationChangeRequest
from pyracast.regions.operations import (
    approve_location_change,
    configure_binding,
    reject_location_change,
    request_location_change,
)
from pyracast.regions.review import SETUP_CHANGED
from pyracast.trash import purge_expired, trash_region
from tests.support.approvals import approve_region
from tests.support.domain import (
    NOW,
    FakeAdapter,
    ProviderSystem,
    System,
    make_system,
    with_provider_site,
)
from tests.support.errors import raises_code

pytestmark = pytest.mark.django_db(transaction=True)


def test_location_request_api_tenant_boundary_validation_and_soft_deletion() -> None:
    system = with_provider_site(make_system(approved=True))
    client = Client()
    client.force_login(system.member)
    base = f"/api/tenants/{system.tenant.pk}/regions/{system.region.pk}/"
    path = f"{base}location-change-requests/"
    data = {"latitude": 41, "longitude": 30, "expected_revision": 1}
    assert (
        client.post(
            path, {**data, "status": "approved"}, content_type="application/json"
        ).status_code
        == 400
    )
    assert (
        client.post(
            path, {**data, "timezone": "invalid"}, content_type="application/json"
        ).status_code
        == 400
    )
    response = client.post(path, data, content_type="application/json")
    assert response.status_code == 201
    assert response.json()["status"] == "pending"
    assert "requested_by" not in response.json()
    assert (
        client.post(path, data, content_type="application/json").json()["id"]
        == response.json()["id"]
    )
    assert client.get(path).json()["count"] == 1
    assert (
        client.post(path, {**data, "latitude": 39.91}, content_type="application/json").status_code
        == 409
    )
    system.region.refresh_from_db()
    assert (system.region.latitude, system.region.status, system.region.approved_binding_id) == (
        40,
        "approved",
        system.binding.pk,
    )
    other = Tenant.objects.create(name="Other")
    other_member = User.objects.create(username="other")
    Membership.objects.create(user=other_member, tenant=other, role=WorkspaceRole.ADMIN)
    client.force_login(other_member)
    assert client.get(path).status_code == 403
    assert client.post(path, data, content_type="application/json").status_code == 403
    own_path = path.replace(f"tenants/{system.tenant.pk}", f"tenants/{other.pk}")
    assert client.get(own_path).status_code == 404
    assert client.post(own_path, data, content_type="application/json").status_code == 404
    client.force_login(system.member)
    trash_region(Member(system.member), system.tenant.pk, system.region.pk)
    assert client.get(path).status_code == 404
    assert client.post(path, data, content_type="application/json").status_code == 404
    with pytest.raises(Region.DoesNotExist):
        approve_location_change(system.admin, response.json()["id"], expected_revision=1)
    assert RegionLocationChangeRequest.objects.get().status == "pending"


def test_location_review_requires_new_binding_and_follows_binding_revisions() -> None:
    system = with_provider_site(make_system(approved=True))
    change = request_location_change(
        Member(system.member),
        system.region.pk,
        system.tenant.pk,
        expected_revision=1,
        latitude=41,
        longitude=30,
        reason="Correct the reference site",
    )
    with pytest.raises(PermissionDenied):
        approve_location_change(system.member, change.pk, expected_revision=change.base_revision)
    reviewed = approve_location_change(
        system.admin, change.pk, expected_revision=change.base_revision
    ).change
    assert reviewed.reviewed_by_id == system.admin.pk
    assert reviewed.reviewed_at is not None
    assert (
        approve_location_change(
            system.admin, change.pk, expected_revision=change.base_revision
        ).change.pk
        == change.pk
    )
    with raises_code("location_change_already_reviewed"):
        reject_location_change(system.admin, change.pk, expected_revision=change.base_revision)
    system.region.refresh_from_db()
    assert (system.region.latitude, system.region.longitude, system.region.timezone) == (
        41,
        30,
        "Europe/Istanbul",
    )
    assert (system.region.revision, system.region.status, system.region.approved_binding_id) == (
        2,
        "pending",
        None,
    )
    system.binding.refresh_from_db()
    assert (system.binding.latitude, system.binding.longitude, system.binding.region_revision) == (
        40,
        29,
        1,
    )
    with pytest.raises(ConflictError) as refusal:
        approve_region(
            system.admin, system.region.pk, system.binding.pk, NOW, verified_market_code=False
        )
    assert refusal.value.message == SETUP_CHANGED
    assert AuditEvent.objects.filter(action="location_change_approved").count() == 1
    second = request_location_change(
        Member(system.member),
        system.region.pk,
        system.tenant.pk,
        expected_revision=2,
        latitude=41.1,
        longitude=31,
    )
    configure_binding(
        system.admin,
        system.region.pk,
        provider_account_id=system.account.pk,
        site_id="new",
        capacity_kw=1,
        capacity_semantics_verified=True,
    )
    configure_binding(
        system.admin,
        system.region.pk,
        provider_account_id=system.account.pk,
        site_id="newer",
        capacity_kw=1,
        capacity_semantics_verified=True,
    )
    second.refresh_from_db()
    assert second.base_revision == 3
    rejected = reject_location_change(
        system.admin, second.pk, expected_revision=second.base_revision
    ).change
    assert rejected.status == "rejected"
    assert (
        reject_location_change(
            system.admin, second.pk, expected_revision=second.base_revision
        ).change.pk
        == second.pk
    )
    system.region.refresh_from_db()
    assert (system.region.latitude, system.region.revision) == (41, 3)


def test_approved_location_requires_validated_replacement_before_collection_resumes() -> None:
    system = with_provider_site(make_system(approved=True))
    change = request_location_change(
        Member(system.member),
        system.region.pk,
        system.tenant.pk,
        expected_revision=1,
        latitude=41,
        longitude=30,
    )
    approve_location_change(system.admin, change.pk, expected_revision=change.base_revision)
    replacement = configure_binding(
        system.admin,
        system.region.pk,
        provider_account_id=system.account.pk,
        site_id="new-location",
        capacity_kw=1,
        capacity_semantics_verified=True,
    )
    assert (replacement.latitude, replacement.longitude, replacement.timezone) == (
        41,
        30,
        "Europe/Istanbul",
    )
    with pytest.raises(ValidationError, match="Validate the current setup"):
        approve_region(
            system.admin, system.region.pk, replacement.pk, NOW, verified_market_code=False
        )
    validate_binding(system.admin, replacement.pk, FakeAdapter(), NOW)
    job = approve_region(
        system.admin, system.region.pk, replacement.pk, NOW, verified_market_code=False
    ).job
    assert job is not None
    system.region.refresh_from_db()
    assert (system.region.status, system.region.approved_binding_id) == ("approved", replacement.pk)
    assert job.binding_id == replacement.pk


def test_request_operation_validation_permissions_and_rejection_keep_active_region() -> None:
    system = with_provider_site(make_system(approved=True))
    with pytest.raises(ValidationError, match="1,000"):
        request_location_change(
            Member(system.member),
            system.region.pk,
            system.tenant.pk,
            expected_revision=1,
            reason="x" * 1001,
            latitude=41,
            longitude=30,
        )
    with raises_code("region_revision_changed"):
        request_location_change(
            Member(system.member),
            system.region.pk,
            system.tenant.pk,
            expected_revision=2,
            latitude=41,
            longitude=30,
        )
    with raises_code("location_unchanged"):
        request_location_change(
            Member(system.member),
            system.region.pk,
            system.tenant.pk,
            expected_revision=1,
            latitude=40,
            longitude=29,
        )
    other = Tenant.objects.create(name="Other")
    with pytest.raises(PermissionDenied):
        request_location_change(
            Member(system.member),
            system.region.pk,
            other.pk,
            expected_revision=1,
            latitude=41,
            longitude=30,
        )
    Membership.objects.create(user=system.member, tenant=other, role=WorkspaceRole.ADMIN)
    with pytest.raises(Region.DoesNotExist):
        request_location_change(
            Member(system.member),
            system.region.pk,
            other.pk,
            expected_revision=1,
            latitude=41,
            longitude=30,
        )
    change = request_location_change(
        Member(system.member),
        system.region.pk,
        system.tenant.pk,
        expected_revision=1,
        latitude=41,
        longitude=30,
    )
    reject_location_change(system.admin, change.pk, expected_revision=change.base_revision)
    system.region.refresh_from_db()
    assert (
        system.region.latitude,
        system.region.revision,
        system.region.status,
        system.region.approved_binding_id,
    ) == (40, 1, "approved", system.binding.pk)


@pytest.mark.parametrize("same_values", [True, False])
def test_concurrent_requests_preserve_one_pending_request(same_values: bool) -> None:
    system = make_system(approved=True)
    barrier = Barrier(2)

    def submit(latitude: float) -> int | str:
        close_old_connections()
        try:
            barrier.wait(timeout=10)
            return request_location_change(
                Member(system.member),
                system.region.pk,
                system.tenant.pk,
                expected_revision=1,
                latitude=latitude,
                longitude=30,
            ).pk
        except ValidationError:
            return "pending_conflict"
        finally:
            connection.close()

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(submit, latitude) for latitude in (41, 41 if same_values else 39.91)]
        results = [future.result(timeout=15) for future in futures]
    assert RegionLocationChangeRequest.objects.count() == 1
    assert len(set(results)) == (1 if same_values else 2)
    assert results.count("pending_conflict") == (0 if same_values else 1)


def test_concurrent_reviews_apply_location_at_most_once() -> None:
    system = make_system(approved=True)
    change = request_location_change(
        Member(system.member),
        system.region.pk,
        system.tenant.pk,
        expected_revision=1,
        latitude=41,
        longitude=30,
    )
    barrier = Barrier(2)

    def approve() -> str:
        close_old_connections()
        try:
            barrier.wait(timeout=10)
            return approve_location_change(
                system.admin, change.pk, expected_revision=change.base_revision
            ).change.status
        finally:
            connection.close()

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(approve) for _ in range(2)]
        assert [future.result(timeout=15) for future in futures] == ["approved", "approved"]
    system.region.refresh_from_db()
    assert system.region.revision == 2
    assert AuditEvent.objects.filter(action="location_change_approved").count() == 1


def test_purge_removes_location_requests_without_deleting_review_actors() -> None:
    from datetime import timedelta

    from django.utils import timezone

    system = make_system(approved=True)
    change = request_location_change(
        Member(system.member),
        system.region.pk,
        system.tenant.pk,
        expected_revision=1,
        latitude=41,
        longitude=30,
    )
    reject_location_change(system.admin, change.pk, expected_revision=change.base_revision)
    trash_region(Member(system.member), system.tenant.pk, system.region.pk)
    assert purge_expired(timezone.now() + timedelta(days=31))["regions"] == 1
    assert not RegionLocationChangeRequest.objects.exists()
    assert User.objects.filter(pk__in=(system.member.pk, system.admin.pk)).count() == 2


BINDING_SUBMISSION: dict[str, Any] = {"site_id": "site", "capacity_kw": 1}


def submit_binding(system: ProviderSystem, **changes: Any) -> SiteBinding:
    return configure_binding(
        system.admin,
        system.region.pk,
        **{
            "provider_account_id": system.account.pk,
            "capacity_semantics_verified": True,
            **BINDING_SUBMISSION,
            **changes,
        },
    )


def test_identical_binding_save_returns_the_existing_binding() -> None:
    system = with_provider_site(make_system(approved=True))
    events = AuditEvent.objects.count()
    assert submit_binding(system, site_id=" site ", capacity_kw=1.0).pk == system.binding.pk
    system.region.refresh_from_db()
    assert (system.region.revision, system.region.status, system.region.approved_binding_id) == (
        1,
        "approved",
        system.binding.pk,
    )
    assert SiteBinding.objects.count() == 1
    assert AuditEvent.objects.count() == events


def _stored(field: str, value: object) -> Callable[[ProviderSystem], dict[str, Any]]:
    def change(system: ProviderSystem) -> dict[str, Any]:
        SiteBinding.objects.filter(pk=system.binding.pk).update(**{field: value})
        return {}

    return change


def _other_account(system: System) -> dict[str, Any]:
    account = create_account(
        system.admin, provider="fixture", external_account_id="other", api_key=""
    )
    return {"provider_account_id": account.pk}


BINDING_FIELDS_OUTSIDE_SETUP = {
    "id",
    "region",
    "region_revision",
    "validated_at",
    "validated_credential_revision",
    "health",
    "created_at",
}
BINDING_FIELD_CHANGES: dict[str, Callable[[ProviderSystem], dict[str, Any]]] = {
    "provider_account": _other_account,
    "site_id": lambda system: {"site_id": "other"},
    "capacity_kw": lambda system: {"capacity_kw": 2},
    "dc_capacity_kw": lambda system: {"dc_capacity_kw": 1.2},
    "power_basis": lambda system: {"power_basis": "dc"},
    "capacity_semantics_verified": _stored("capacity_semantics_verified", False),
    "azimuth_degrees": lambda system: {"azimuth_degrees": 10},
    "losses_percent": lambda system: {"losses_percent": 5},
    "installation_date": lambda system: {"installation_date": date(2020, 1, 1)},
    "settings_verification_reference": lambda system: {
        "settings_verification_reference": "Checked with the account owner"
    },
    "latitude": _stored("latitude", 40.5),
    "longitude": _stored("longitude", 29.5),
    "timezone": _stored("timezone", "UTC"),
}


@pytest.mark.parametrize(
    "field",
    [
        field.name
        for field in SiteBinding._meta.concrete_fields
        if field.name not in BINDING_FIELDS_OUTSIDE_SETUP
    ],
)
def test_a_change_of_any_binding_setup_field_replaces_the_binding(field: str) -> None:
    system = with_provider_site(make_system(approved=True))
    replacement = submit_binding(system, **BINDING_FIELD_CHANGES[field](system))
    assert replacement.pk != system.binding.pk
    system.region.refresh_from_db()
    assert (system.region.revision, system.region.status, system.region.approved_binding_id) == (
        2,
        "pending",
        None,
    )
    assert replacement.region_revision == 2


def _pending_location_request(system: System) -> RegionLocationChangeRequest:
    return request_location_change(
        Member(system.member),
        system.region.pk,
        system.tenant.pk,
        expected_revision=system.region.revision,
        latitude=41,
        longitude=30,
    )


def test_binding_replacement_rebases_pending_location_request() -> None:
    system = with_provider_site(make_system(approved=True))
    change = _pending_location_request(system)
    submit_binding(system)
    change.refresh_from_db()
    assert change.base_revision == 1
    submit_binding(system, site_id="replacement")
    change.refresh_from_db()
    system.region.refresh_from_db()
    assert change.base_revision == system.region.revision == 2
    rebased = AuditEvent.objects.get(action="location_change_rebased")
    assert (rebased.actor_id, rebased.region_id, rebased.revision) == (
        system.admin.pk,
        system.region.pk,
        2,
    )
    from django.utils import translation

    from pyracast.platform_admin.read_models import recent_activity_context

    with translation.override("tr"):
        labels = [row.label for row in recent_activity_context(system.region.pk)]
    assert any(label.startswith("Konum değişikliği talebi yeni revizyona") for label in labels)
    assert _pending_location_request(system).pk == change.pk
    with raises_code("location_change_already_pending"):
        request_location_change(
            Member(system.member),
            system.region.pk,
            system.tenant.pk,
            expected_revision=system.region.revision,
            latitude=41.1,
            longitude=31,
        )
    assert (
        approve_location_change(
            system.admin, change.pk, expected_revision=change.base_revision
        ).change.status
        == "approved"
    )
    system.region.refresh_from_db()
    assert (system.region.latitude, system.region.revision) == (41, 3)


def test_concurrent_location_request_and_binding_replacement_leave_no_stale_request() -> None:
    system = with_provider_site(make_system(approved=True))
    barrier = Barrier(2)

    def request() -> str:
        close_old_connections()
        try:
            barrier.wait(timeout=10)
            _pending_location_request(system)
            return "requested"
        except ValidationError as error:
            return str(error.code)
        finally:
            connection.close()

    def replace() -> str:
        close_old_connections()
        try:
            barrier.wait(timeout=10)
            submit_binding(system, site_id="replacement")
            return "replaced"
        finally:
            connection.close()

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(request), pool.submit(replace)]
        results = [future.result(timeout=15) for future in futures]
    assert results[1] == "replaced"
    assert results[0] in {"requested", "region_revision_changed"}
    system.region.refresh_from_db()
    assert system.region.revision == 2
    assert not RegionLocationChangeRequest.objects.filter(status="pending").exclude(
        base_revision=system.region.revision
    )


def test_approval_requires_the_request_to_match_the_region_revision() -> None:
    system = make_system(approved=True)
    change = _pending_location_request(system)
    Region.objects.filter(pk=system.region.pk).update(revision=2)
    with raises_code("region_revision_changed"):
        approve_location_change(system.admin, change.pk, expected_revision=2)
    change.refresh_from_db()
    assert change.status == "pending"


def test_approval_requires_the_page_to_match_the_region_revision() -> None:
    system = make_system(approved=True)
    change = _pending_location_request(system)
    Region.objects.filter(pk=system.region.pk).update(revision=2)
    RegionLocationChangeRequest.objects.filter(pk=change.pk).update(base_revision=2)
    with raises_code("region_revision_changed"):
        approve_location_change(system.admin, change.pk, expected_revision=1)
    change.refresh_from_db()
    assert change.status == "pending"


def _region_updates(queries: CaptureQueriesContext) -> list[str]:
    return [
        query["sql"]
        for query in queries.captured_queries
        if query["sql"].startswith('UPDATE "regions_region" ')
    ]


def _move_by_operator(system: System) -> CaptureQueriesContext:
    Region.objects.filter(pk=system.region.pk).update(status="pending")
    change = _pending_location_request(system)
    with CaptureQueriesContext(connection) as queries:
        approve_location_change(system.admin, change.pk, expected_revision=1)
    return queries


def _move_by_administrator(system: ProviderSystem) -> CaptureQueriesContext:
    Region.objects.filter(pk=system.region.pk).update(revision=2, approved_binding=system.binding)
    system.region.refresh_from_db()
    with CaptureQueriesContext(connection) as queries:
        assert _pending_location_request(system).status == "approved"
    return queries


@pytest.mark.parametrize(
    ("approved", "move"),
    [(True, _move_by_operator), (False, _move_by_administrator)],
    ids=["operator-approval", "administrator-move"],
)
def test_a_pending_plant_moves_without_its_earlier_approved_binding_in_one_update(
    approved: bool, move: Callable[[ProviderSystem], CaptureQueriesContext]
) -> None:
    system = with_provider_site(make_system(approved=approved))
    queries = move(system)
    system.region.refresh_from_db()
    assert (system.region.latitude, system.region.longitude, system.region.timezone) == (
        41,
        30,
        "Europe/Istanbul",
    )
    assert (system.region.status, system.region.approved_binding_id) == ("pending", None)
    [update] = _region_updates(queries)
    for column in ("latitude", "longitude", "timezone", "revision", "approved_binding_id"):
        assert f'"{column}" = ' in update


def test_a_binding_replacement_on_a_pending_plant_drops_its_earlier_approved_binding() -> None:
    system = with_provider_site(make_system(approved=True))
    Region.objects.filter(pk=system.region.pk).update(status="pending")
    with CaptureQueriesContext(connection) as queries:
        replacement = submit_binding(system, site_id="replacement")
    system.region.refresh_from_db()
    assert (system.region.revision, replacement.region_revision) == (2, 2)
    assert (system.region.status, system.region.approved_binding_id) == ("pending", None)
    [update] = _region_updates(queries)
    for column in ("revision", "approved_binding_id"):
        assert f'"{column}" = ' in update
