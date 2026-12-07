import pytest
from django.db import connection
from django.db.migrations.executor import MigrationExecutor

from pyracast.plants.models import Plant
from tests.support.domain import NOW, System
from tests.support.migrations import forward, migrate
from tests.support.official_schedule_jobs import TODAY, JobProvider, manual_mapping
from tests.support.official_schedule_jobs import setup as setup

pytestmark = pytest.mark.django_db(transaction=True)

PREVIOUS = ("metering", "0009_official_schedule_source_periods")
NEXT = ("metering", "0010_officialschedulejob_automatic_returns")


def test_existing_plan_jobs_keep_their_state_with_no_returns_spent(
    setup: tuple[System, Plant, JobProvider],
) -> None:
    system, plant, _ = setup
    mapping = manual_mapping(system, plant)
    migrate(PREVIOUS)
    try:
        executor = MigrationExecutor(connection)
        old = executor.loader.project_state([PREVIOUS]).apps
        jobs = old.get_model("metering", "OfficialScheduleJob")._default_manager
        job = jobs.create(
            mapping_id=mapping.pk,
            target_date=TODAY,
            available_at=NOW,
            status="failed",
            last_error="epias_provider_failure",
            attempts=1,
        )
        before = jobs.values().get(pk=job.pk)

        migrate(NEXT)
        new = MigrationExecutor(connection).loader.project_state([NEXT]).apps
        migrated = new.get_model("metering", "OfficialScheduleJob")._default_manager
        assert migrated.values().get(pk=job.pk) == {**before, "automatic_returns": 0}
    finally:
        forward()
