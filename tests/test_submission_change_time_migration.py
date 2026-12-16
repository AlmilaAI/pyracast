from datetime import UTC, datetime

import pytest
from django.db import connection
from django.db.migrations.executor import MigrationExecutor

from pyracast.plants.models import PlantSubmission
from tests.support.domain import make_system
from tests.support.migrations import migrate

pytestmark = pytest.mark.django_db(transaction=True)

PREVIOUS = ("plants", "0005_calibration_preparation_due_at")
CREATED = datetime(2026, 11, 1, 9, tzinfo=UTC)


@pytest.mark.usefixtures("leaf")
def test_every_stored_submission_keeps_its_row_and_was_last_changed_when_created() -> None:
    system = make_system()
    migrate(PREVIOUS)
    apps = MigrationExecutor(connection).loader.project_state([PREVIOUS]).apps
    plant = apps.get_model("plants", "Plant")._default_manager.create(
        region_id=system.region.pk, name="Pending plant"
    )
    submissions = apps.get_model("plants", "PlantSubmission")._default_manager
    submission_id = submissions.create(
        **{
            "plant_id": plant.pk,
            "mounting_type": "fixed",
            "submitted_by_id": system.member.pk,
            "dc_capacity_mw": 4.2,
            "export_limit_mw": 3.8,
        }
    ).pk
    submissions.filter(pk=submission_id).update(created_at=CREATED)

    MigrationExecutor(connection).migrate(MigrationExecutor(connection).loader.graph.leaf_nodes())

    submission = PlantSubmission.objects.get(pk=submission_id)
    assert (submission.created_at, submission.updated_at) == (CREATED, CREATED)
    assert PlantSubmission._meta.get_field("updated_at").null is False
