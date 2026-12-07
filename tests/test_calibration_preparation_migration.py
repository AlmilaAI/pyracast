import pytest
from django.db import connection

from tests.support.domain import NOW, make_system
from tests.support.migrations import (
    forward,
    historical_state,
    legacy_configuration,
    migrate,
    record_cutover_facts,
)
from tests.support.trash_operations import sibling

pytestmark = pytest.mark.django_db(transaction=True)


@pytest.mark.usefixtures("leaf")
def test_migration_requests_preparation_for_every_configured_plant() -> None:
    system = make_system(approved=True)
    other, _ = sibling(system)
    previous = ("plants", "0004_schema_naming_convention")
    migrate(previous)
    apps = historical_state(previous)
    configured, _ = legacy_configuration(apps, system)
    unconfigured = apps.get_model("plants", "Plant")._default_manager.create(
        region_id=other.pk, name="Pending plant"
    )
    apps.get_model("plants", "PlantSubmission")._default_manager.create(
        **{
            "plant_id": unconfigured.pk,
            "mounting_type": "fixed",
            "submitted_by_id": system.member.pk,
            "dc_capacity_mw": 50,
            "export_limit_mw": 40,
        }
    )
    with connection.cursor() as cursor:
        cursor.execute("SELECT count(*) FROM plants_plant")
        assert cursor.fetchone() == (2,)

    record_cutover_facts(configured, system.admin.pk, NOW)
    forward()

    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT id, calibration_preparation_due_at IS NOT NULL FROM plants_plant ORDER BY id"
        )
        assert cursor.fetchall() == [(configured, True), (unconfigured.pk, False)]
