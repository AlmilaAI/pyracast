from typing import Any

import pytest
from django.apps import apps
from django.urls import reverse
from django.utils import timezone

from pyracast.accounts.authorization import Member
from pyracast.plants.models import Plant, PlantCapacity, PlantCapacityRow
from pyracast.regions.models import Region
from pyracast.trash import RETENTION, purge_expired, trash_region
from tests.support.api import verified_admin
from tests.support.domain import NOW
from tests.support.plant_operations import make_plant

pytestmark = pytest.mark.django_db(transaction=True)


def _model(name: str) -> Any:
    return apps.get_model("plants", name)


def test_purge_expired_deletes_plant_with_layout_children_under_small_budget(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = make_plant(monkeypatch)
    array_model = _model("PlantCapacityArray")
    station_model = _model("PlantCapacityStation")

    admin_client, _ = verified_admin()
    url = reverse("admin:workspace_plant_layout", args=(system.region.pk, 1))
    saved = admin_client.post(
        url,
        {
            "expected_revision": "1",
            "export_limit_mode": "value",
            "export_limit_mw": "100",
            "inverter_capacity_mw": "100",
            "storage_present": "no",
            "other_generation_present": "no",
            "arrays-TOTAL_FORMS": "2",
            "arrays-INITIAL_FORMS": "1",
            "arrays-MIN_NUM_FORMS": "1",
            "arrays-MAX_NUM_FORMS": "100",
            "arrays-0-dc_share": "0.600000",
            "arrays-0-placement": "roof",
            "arrays-0-mount": "fixed",
            "arrays-0-tilt": "20",
            "arrays-0-azimuth": "90",
            "arrays-1-dc_share": "0.400000",
            "arrays-1-placement": "roof",
            "arrays-1-mount": "fixed",
            "arrays-1-tilt": "20",
            "arrays-1-azimuth": "270",
            "stations-TOTAL_FORMS": "2",
            "stations-INITIAL_FORMS": "0",
            "stations-MIN_NUM_FORMS": "0",
            "stations-MAX_NUM_FORMS": "100",
            "stations-0-number": "1",
            "stations-0-name": "Station 1",
            "stations-0-ac_capacity_mw": "50",
            "stations-0-inverter_make": "SMA",
            "stations-1-number": "2",
            "stations-1-name": "Station 2",
            "stations-1-ac_capacity_mw": "50",
            "stations-1-inverter_make": "SMA",
            "form_action": "save",
        },
    )
    assert saved.status_code == 302, saved.content
    assert array_model._default_manager.filter(row__capacity__plant=plant).count() >= 2
    assert station_model._default_manager.filter(row__capacity__plant=plant).count() == 2

    trash_region(Member(system.member), system.tenant.pk, system.region.pk)
    expired_at = NOW + RETENTION
    monkeypatch.setattr(timezone, "now", lambda: expired_at)

    # Tiny chunk and statement budget forces commits between deleting children and parent rows.
    monkeypatch.setattr("pyracast.trash.PURGE_CHUNK_SIZE", 1)
    monkeypatch.setattr("pyracast.trash.PURGE_STATEMENT_BUDGET", 1)
    for _ in range(100):
        purge_expired(expired_at)
        if not Region.objects.filter(pk=system.region.pk).exists():
            break

    assert not Region.objects.filter(pk=system.region.pk).exists()
    assert not Plant.objects.filter(pk=plant.pk).exists()
    assert not PlantCapacity.objects.filter(plant_id=plant.pk).exists()
    assert not PlantCapacityRow.objects.filter(capacity__plant_id=plant.pk).exists()
    assert array_model._default_manager.filter(row__capacity__plant_id=plant.pk).count() == 0
    assert station_model._default_manager.filter(row__capacity__plant_id=plant.pk).count() == 0
