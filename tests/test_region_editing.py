from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest
from django.contrib.auth.models import User
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import close_old_connections, connection
from django.test import Client
from django.test.utils import CaptureQueriesContext

from pyracast.accounts.authorization import Member
from pyracast.accounts.models import Membership, Tenant, WorkspaceRole
from pyracast.regions.models import AuditEvent, Region, RegionLocationChangeRequest
from pyracast.regions.operations import (
    approve_location_change,
    reject_location_change,
    request_location_change,
)
from pyracast.trash import purge_expired, trash_region
from tests.support.domain import System, make_system
from tests.support.errors import raises_code
from tests.support.provider_rows import with_provider_rows

pytestmark = pytest.mark.django_db(transaction=True)


def test_location_request_api_tenant_boundary_validation_and_soft_deletion() -> None:
    system = with_provider_rows(make_system(approved=True))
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


def test_request_operation_validation_permissions_and_rejection_keep_active_region() -> None:
    system = with_provider_rows(make_system(approved=True))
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
    decisions = [
        reject_location_change(system.admin, change.pk, expected_revision=change.base_revision)
        for _ in range(2)
    ]
    assert [(decision.change.status, decision.changed) for decision in decisions] == [
        ("rejected", True),
        ("rejected", False),
    ]
    assert AuditEvent.objects.filter(action="location_change_rejected").count() == 1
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


def _pending_location_request(system: System) -> RegionLocationChangeRequest:
    return request_location_change(
        Member(system.member),
        system.region.pk,
        system.tenant.pk,
        expected_revision=system.region.revision,
        latitude=41,
        longitude=30,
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


def _move_by_administrator(system: System) -> CaptureQueriesContext:
    Region.objects.filter(pk=system.region.pk).update(revision=2)
    system.region.refresh_from_db()
    with CaptureQueriesContext(connection) as queries:
        assert _pending_location_request(system).status == "approved"
    return queries


@pytest.mark.parametrize(
    ("approved", "move"),
    [(True, _move_by_operator), (False, _move_by_administrator)],
    ids=["operator-approval", "administrator-move"],
)
def test_a_pending_plant_moves_without_its_earlier_approval_in_one_update(
    approved: bool, move: Callable[[System], CaptureQueriesContext]
) -> None:
    system = make_system(approved=approved)
    queries = move(system)
    system.region.refresh_from_db()
    assert (system.region.latitude, system.region.longitude, system.region.timezone) == (
        41,
        30,
        "Europe/Istanbul",
    )
    assert (system.region.status, system.region.approved_revision) == ("pending", None)
    [update] = _region_updates(queries)
    for column in ("latitude", "longitude", "timezone", "revision", "approved_revision"):
        assert f'"{column}" = ' in update
