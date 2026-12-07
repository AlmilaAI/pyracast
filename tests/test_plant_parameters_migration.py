from datetime import date, timedelta

import pytest
from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.utils import timezone

from pyracast.forecasts.models import CollectionJob
from pyracast.plants.models import Plant
from pyracast.plants.parameters import declaration
from pyracast.regions.models import Region
from tests.support.domain import NOW, make_system
from tests.support.migrations import forward, migrate
from tests.support.trash_operations import sibling

pytestmark = pytest.mark.django_db(transaction=True)

PREVIOUS = (
    ("plants", "0006_submission_updated_at"),
    ("regions", "0009_audit_connection_validation_failed"),
)


def test_an_upgrade_lists_a_started_purge_and_keeps_every_plant_on_its_configuration(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(timezone, "now", lambda: NOW)
    system = make_system(approved=True)
    waiting, waiting_binding = sibling(system)
    CollectionJob.objects.create(
        binding=waiting_binding,
        target_date=NOW.date() + timedelta(days=1),
        scheduled_for=NOW,
        available_at=NOW,
    )
    migrate(*PREVIOUS)
    try:
        apps = MigrationExecutor(connection).loader.project_state(list(PREVIOUS)).apps
        plants = apps.get_model("plants", "Plant")._default_manager
        plant = plants.create(region_id=system.region.pk, name="Dated plant")
        configuration = apps.get_model("plants", "PlantConfiguration")._default_manager.create(
            **{
                "plant_id": plant.pk,
                "mounting_type": "fixed",
                "region_id": system.region.pk,
                "binding_id": system.binding.pk,
                "created_by_id": system.member.pk,
                "revision": 1,
                "dc_capacity_mw": 130,
                "export_limit_mw": 100,
            }
        )
        plant.current_configuration_id = configuration.pk
        plant.save(update_fields=("current_configuration",))
        apps.get_model("plants", "PlantSubmission")._default_manager.create(
            **{
                "plant_id": plant.pk,
                "mounting_type": "fixed",
                "submitted_by_id": system.member.pk,
                "dc_capacity_mw": 1,
                "export_limit_mw": 1,
            }
        )
        regions = apps.get_model("regions", "Region")._default_manager
        regions.filter(pk=system.region.pk).update(deleted_at=NOW, purge_started_at=NOW)
        regions.filter(pk=waiting.pk).update(deleted_at=NOW)
        prior_capacity = ("plants", "0016_configuration_location")
        migrate(prior_capacity)
        migrated = MigrationExecutor(connection).loader.project_state([prior_capacity]).apps
        migrated.get_model("plants", "PlantMethodFacts")._default_manager.create(
            **{
                "plant_id": plant.pk,
                "revision": 1,
                "altitude_m": 1000,
                "history_from": date(2025, 11, 1),
                "recorded_at": NOW,
                "actor_id": system.admin.pk,
                "reason": "Record plant history",
                "facts": [{"first_day": "2025-11-01", "dc_mw": 130, "export_limit_mw": 100}],
            }
        )
    finally:
        forward()

    found = {
        pk: (plant_ids, bindings)
        for pk, plant_ids, bindings in Region.objects.values_list(
            "pk", "purge_plant_ids", "purge_bindings"
        )
    }
    assert found[system.region.pk] == ([plant.pk], [f"fixture:{system.account.pk}:site"])
    assert found[waiting.pk] == (None, None)
    stored = Plant.objects.select_related("submission", "current_configuration").get(pk=plant.pk)
    assert stored.parameters_revision == 1
    assert stored.submission.base_configuration_id is None
    assert declaration(stored) == stored.current_configuration
