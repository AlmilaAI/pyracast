from datetime import UTC, datetime, timedelta

import pytest
from django.db import connection
from django.db.migrations.executor import MigrationExecutor

from pyracast.plants.models import CalibrationRun
from tests.support.delivery_health import NOW
from tests.support.domain import make_system
from tests.support.migrations import (
    forward,
    legacy_configuration,
    migrate,
    record_cutover_facts,
)

pytestmark = pytest.mark.django_db(transaction=True)

PREVIOUS = ("plants", "0007_plant_parameters_revision")


def test_a_requeued_run_waits_from_the_upgrade_and_every_other_run_keeps_no_wait_time() -> None:
    system = make_system(approved=True)
    migrate(PREVIOUS)
    try:
        apps = MigrationExecutor(connection).loader.project_state([PREVIOUS]).apps
        plant_id, configuration_id = legacy_configuration(apps, system)
        runs = apps.get_model("plants", "CalibrationRun")._default_manager
        common = {
            "plant_id": plant_id,
            "configuration_id": configuration_id,
            "binding_id": system.binding.pk,
            "requested_by_id": system.member.pk,
            "window_start": NOW.date() - timedelta(days=7),
            "window_end": NOW.date() - timedelta(days=1),
            "cutoff_at": NOW - timedelta(days=1),
        }
        requeued = runs.create(**common, status="pending", attempts=1).pk
        finished = runs.create(
            **common, status="ready", attempts=1, completed_at=NOW - timedelta(hours=1)
        ).pk
        replaced = runs.create(**common, status="superseded", completed_at=NOW).pk
        runs.filter(pk__in=(requeued, finished, replaced)).update(
            created_at=NOW - timedelta(days=2)
        )
        before = datetime.now(UTC)
        record_cutover_facts(plant_id, system.admin.pk, NOW)
    finally:
        forward()

    waits = dict(CalibrationRun.objects.values_list("pk", "available_at"))
    assert waits[finished] is None
    assert waits[replaced] is None
    requeued_wait = waits[requeued]
    assert requeued_wait is not None
    assert before <= requeued_wait <= datetime.now(UTC)
