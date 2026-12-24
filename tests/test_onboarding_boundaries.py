import pytest
from django.test import Client

from pyracast.plants.models import PlantCapacity, PlantConfiguration, PlantEvent, PlantSubmission
from pyracast.plants.operations import EDIT_BLOCK_MESSAGES, PlantEditBlock
from pyracast.regions.models import Region
from tests.support.plant_operations import make_plant

pytestmark = pytest.mark.django_db(transaction=True)


def test_suspension_blocks_edits(monkeypatch: pytest.MonkeyPatch) -> None:
    system, plant = make_plant(monkeypatch)
    configuration_id = plant.current_configuration_id
    assert configuration_id is not None
    previous_configuration = PlantConfiguration.objects.values().get(pk=configuration_id)
    events = list(PlantEvent.objects.filter(plant=plant).values_list("pk", flat=True))
    Region.objects.filter(pk=system.region.pk).update(status="suspended")

    client = Client()
    client.force_login(system.member)
    response = client.put(
        f"/api/tenants/{system.tenant.pk}/regions/{system.region.pk}/plants/{plant.pk}/",
        {
            "name": "Changed",
            "inverter_capacity_mw": 150,
            "measurement_basis": "ac_generation",
            "expected_revision": 1,
            "mounting_type": "fixed",
            "production_start": "2025-10-23",
        },
        content_type="application/json",
    )

    plant.refresh_from_db()
    assert response.status_code == 400
    assert response.json() == {
        "code": "plant_edit_blocked",
        "message": str(EDIT_BLOCK_MESSAGES[PlantEditBlock.SUSPENDED]),
    }
    assert plant.name == "Plant"
    assert plant.current_configuration_id == previous_configuration["id"]
    assert PlantConfiguration.objects.values().get(pk=configuration_id) == (previous_configuration)
    assert PlantConfiguration.objects.count() == 1
    assert PlantCapacity.objects.count() == 1
    assert list(PlantEvent.objects.filter(plant=plant).values_list("pk", flat=True)) == events
    assert not PlantSubmission.objects.exists()
