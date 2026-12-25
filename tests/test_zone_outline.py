from importlib import import_module

import pytest
from django.test import Client

from pyracast.regions.models import RegionLocationChangeRequest
from tests.support.domain import make_system

OUTSIDE_ZONE = "Forecasts are not yet available for plants at this location."
OUTSIDE = [(36.8932, 27.2877), (40.6401, 22.9444), (41.6938, 44.8015), (52.52, 13.405)]


@pytest.mark.parametrize(
    ("latitude", "longitude", "zone"),
    [
        (41.0082, 28.9784, "Europe/Istanbul"),
        (39.9334, 32.8597, "Europe/Istanbul"),
        (38.5012, 43.3730, "Europe/Istanbul"),
        (41.6771, 26.5557, "Europe/Istanbul"),
        (39.8333, 26.0500, "Europe/Istanbul"),
        (36.879819, 38.105474, "Europe/Istanbul"),
        *((latitude, longitude, None) for latitude, longitude in OUTSIDE),
    ],
)
def test_the_time_zone_follows_the_location(
    latitude: float, longitude: float, zone: str | None
) -> None:
    zones = import_module("pyracast.regions.zones")

    assert zones.zone_at(latitude, longitude) == zone


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(("latitude", "longitude"), OUTSIDE)
def test_an_outside_location_cannot_be_requested(latitude: float, longitude: float) -> None:
    system = make_system(approved=True)
    client = Client()
    client.force_login(system.member)
    path = f"/api/tenants/{system.tenant.pk}/regions/{system.region.pk}/location-change-requests/"
    response = client.post(
        path,
        {"expected_revision": system.region.revision, "latitude": latitude, "longitude": longitude},
        content_type="application/json",
    )

    assert response.status_code == 400, response.content
    assert response.json()["fields"] == {"latitude": OUTSIDE_ZONE}
    assert not RegionLocationChangeRequest.objects.exists()


@pytest.mark.django_db(transaction=True)
def test_a_location_change_stores_the_zone_of_the_requested_point() -> None:
    system = make_system(approved=True)
    client = Client()
    client.force_login(system.member)
    path = f"/api/tenants/{system.tenant.pk}/regions/{system.region.pk}/location-change-requests/"
    point = {"expected_revision": system.region.revision, "latitude": 39.9334, "longitude": 32.8597}
    entered = client.post(
        path, {**point, "timezone": "Europe/Istanbul"}, content_type="application/json"
    )
    assert entered.status_code == 400, entered.content
    assert entered.json()["code"] == "invalid_request"
    assert not RegionLocationChangeRequest.objects.exists()

    response = client.post(path, point, content_type="application/json")
    assert response.status_code == 201, response.content
    assert response.json()["timezone"] == "Europe/Istanbul"
    assert RegionLocationChangeRequest.objects.get().timezone == "Europe/Istanbul"
# Run once beside this change.
