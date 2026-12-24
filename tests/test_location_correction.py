from typing import Any

import pytest
from django.core.exceptions import PermissionDenied

from pyracast.accounts.authorization import Member, Platform
from pyracast.errors import DomainError
from pyracast.regions.models import (
    AuditAction,
    AuditEvent,
    LocationChangeStatus,
    Region,
    RegionLocationChangeRequest,
    RegionStatus,
)
from pyracast.regions.operations import correct_location, request_location_change
from tests.support.domain import make_system, with_provider_site

pytestmark = pytest.mark.django_db(transaction=True)


def test_location_correction_requests_and_approves_in_one_step() -> None:
    system = make_system(approved=True)
    correction = correct_location(
        Platform(system.admin),
        system.region.pk,
        expected_revision=system.region.revision,
        latitude=40.1234567,
        longitude=29.5,
        reason="Surveyed coordinates",
    )
    region = Region.objects.get(pk=system.region.pk)
    assert (region.latitude, region.longitude, region.revision, region.status) == (
        40.123457,
        29.5,
        system.region.revision + 1,
        RegionStatus.PENDING,
    )
    assert region.approved_binding_id is None
    assert (correction.status, correction.requested_by, correction.reviewed_by) == (
        LocationChangeStatus.APPROVED,
        system.admin,
        system.admin,
    )
    assert correction.reason == "Surveyed coordinates"
    assert list(
        AuditEvent.objects.filter(region=region, actor=system.admin)
        .order_by("pk")
        .values_list("action", flat=True)
    )[-2:] == [AuditAction.LOCATION_CHANGE_REQUESTED, AuditAction.LOCATION_CHANGE_APPROVED]


def test_location_correction_refusals_change_nothing() -> None:
    system = with_provider_site(make_system())
    revision = system.region.revision
    with pytest.raises(PermissionDenied):
        correct_location(
            Platform(system.member),
            system.region.pk,
            expected_revision=revision,
            latitude=41,
            longitude=29,
        )
    refusals: dict[str, dict[str, Any]] = {
        "location_unchanged": {"latitude": 40, "longitude": 29},
        "region_revision_changed": {
            "expected_revision": revision + 1,
            "latitude": 41,
            "longitude": 29,
        },
    }
    for code, values in refusals.items():
        with pytest.raises(DomainError) as refusal:
            correct_location(
                Platform(system.admin),
                system.region.pk,
                **{"expected_revision": revision, **values},
            )
        assert refusal.value.code == code
    request_location_change(
        Member(system.member),
        system.region.pk,
        system.tenant.pk,
        expected_revision=revision,
        latitude=41,
        longitude=29,
    )
    with pytest.raises(DomainError) as refusal:
        correct_location(
            Platform(system.admin),
            system.region.pk,
            expected_revision=revision,
            latitude=41,
            longitude=29,
        )
    assert refusal.value.code == "location_change_already_pending"
    region = Region.objects.get(pk=system.region.pk)
    assert (region.latitude, region.revision) == (40, revision)
    assert RegionLocationChangeRequest.objects.get().status == LocationChangeStatus.PENDING


def test_weather_point_agrees_with_registration_moves_and_corrections() -> None:
    from decimal import Decimal

    from django.db.models import Value

    from pyracast.hosted_weather.points import coordinate_decimal, coordinate_decimal_sql
    from pyracast.regions.operations import submit_region, validate_location

    system = make_system(approved=True)
    access = Member(system.member)
    raw = 40.0049996
    region = submit_region(access, system.tenant.pk, name="Second", latitude=raw, longitude=35)
    change = request_location_change(
        access,
        region.pk,
        system.tenant.pk,
        expected_revision=region.revision,
        latitude=raw,
        longitude=36,
    )
    correction = correct_location(
        Platform(system.admin),
        system.region.pk,
        expected_revision=system.region.revision,
        latitude=raw,
        longitude=37,
    )
    for location in (region, change, correction):
        assert (location.latitude, location.timezone) == (40.005, "Europe/Istanbul")
    with pytest.raises(DomainError):
        validate_location(-raw, 35)
    for value, expected in (
        (40.0049994, "40.00"),
        (40.005, "40.01"),
        (-40.005, "-40.01"),
        (-0.004, "0.00"),
        (-0.0000001, "0.00"),
        (-0.0, "0.00"),
        (0.0, "0.00"),
        (raw, "40.01"),
        (40.0049995, "40.01"),
        (-raw, "-40.01"),
        (-0.0049996, "-0.01"),
    ):
        sql_point = (
            Region.objects.annotate(raw=Value(value), point=coordinate_decimal_sql("raw"))
            .values_list("point", flat=True)
            .get(pk=region.pk)
        )
        point = coordinate_decimal(value)
        assert (point, sql_point) == (Decimal(expected), Decimal(expected))
        if not point:
            assert not point.is_signed()
            assert not sql_point.is_signed()


def test_site_zero_has_positive_sign() -> None:
    from math import copysign

    from pyracast.regions.operations import canonical_coordinate

    for value in (-0.0000001, -0.0, 0.0):
        assert copysign(1.0, canonical_coordinate(value)) == 1.0
