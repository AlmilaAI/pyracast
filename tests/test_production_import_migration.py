from uuid import uuid4

import pytest
from django.db import connection
from django.db.migrations.recorder import MigrationRecorder

from pyracast.plants.models import PlantEvent, ProductionImport
from tests.support.migrations import leaf_nodes, migrate
from tests.support.plant_operations import make_plant

pytestmark = [pytest.mark.django_db(transaction=True), pytest.mark.usefixtures("leaf")]


def test_confirmed_megawatts_are_preserved(monkeypatch: pytest.MonkeyPatch) -> None:
    system, plant = make_plant(monkeypatch)
    batch = ProductionImport.objects.create(
        plant=plant,
        import_key=uuid4(),
        file_sha256="a" * 64,
        file_name="power.csv",
        unit="MW",
        interval_minutes=15,
        measurement_basis="net_export",
        imported_by=system.member,
    )
    assert ProductionImport.objects.get(pk=batch.pk).unit == "MW"
    with pytest.raises(ValueError, match="MW"):
        migrate(("plants", "0033_production_observation_basis_and_import"))


def test_import_schema_can_roll_back_until_an_event_exists(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    heads = leaf_nodes()
    assert ("plants", "0035_site_facts_validity_and_withdrawal_impacts") in heads
    recorder = MigrationRecorder(connection)
    import_job = ("plants", "0034_production_import_job")
    assert import_job in recorder.applied_migrations()
    previous = ("plants", "0033_production_observation_basis_and_import")
    try:
        migrate(previous)
        assert import_job not in recorder.applied_migrations()
    finally:
        migrate(*heads)
    assert import_job in recorder.applied_migrations()
    system, plant = make_plant(monkeypatch)
    PlantEvent.objects.create(
        plant=plant, actor=system.member, action="production_imported", details={}
    )
    with pytest.raises(ValueError, match="production_imported"):
        migrate(previous)
