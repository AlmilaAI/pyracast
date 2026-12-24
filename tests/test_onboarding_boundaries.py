import pytest
from django.test import Client

from pyracast.plants.models import PlantCapacity, PlantConfiguration, PlantEvent, PlantSubmission
from pyracast.plants.operations import EDIT_BLOCK_MESSAGES, PlantEditBlock
from pyracast.regions.models import Region
from tests.support.plant_operations import make_provider_plant
from tests.support.providers import replace_key

pytestmark = pytest.mark.django_db(transaction=True)


@pytest.mark.parametrize("change", ["approval_revoked", "credential_rotated"])
def test_suspension_blocks_edits_and_provider_key_rotation_keeps_the_plant_editable(
    monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    system, plant = make_provider_plant(monkeypatch)
    configuration_id = plant.current_configuration_id
    assert configuration_id is not None
    previous_configuration = PlantConfiguration.objects.values().get(pk=configuration_id)
    events = list(PlantEvent.objects.filter(plant=plant).values_list("pk", flat=True))
    if change == "approval_revoked":
        Region.objects.filter(pk=system.region.pk).update(status="suspended")
    else:
        replace_key(system.admin, system.account.pk, "test-only-rotated-key")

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
    if change == "credential_rotated":
        assert response.status_code == 200
        assert plant.name == "Changed"
        assert plant.current_configuration_id != configuration_id
        assert PlantConfiguration.objects.count() == 2
        assert response.json()["capacity"]["rows"][0]["inverter_capacity_mw"] == 150
        return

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
