from datetime import timedelta

import pytest
from django.db import connection
from django.db.migrations.executor import MigrationExecutor

from pyracast.plants.models import Plant
from tests.support.domain import NOW, System
from tests.support.migrations import forward, migrate
from tests.support.official_schedule_jobs import MIDNIGHT, TODAY, JobProvider, manual_mapping
from tests.support.official_schedule_jobs import setup as setup

pytestmark = pytest.mark.django_db(transaction=True)
PREVIOUS = ("metering", "0010_officialschedulejob_automatic_returns")
NEXT = ("metering", "0011_official_schedule_job_refused_call")


def test_existing_and_older_writer_plan_jobs_get_empty_request_details(
    setup: tuple[System, Plant, JobProvider],
) -> None:
    system, plant, _ = setup
    mapping = manual_mapping(system, plant)
    migrate(PREVIOUS)
    try:
        old = MigrationExecutor(connection).loader.project_state([PREVIOUS]).apps
        jobs = old.get_model("metering", "OfficialScheduleJob")._default_manager
        job = jobs.create(
            mapping_id=mapping.pk,
            target_date=TODAY,
            available_at=NOW + timedelta(hours=6),
            retry_until=MIDNIGHT + timedelta(hours=9),
            status="pending",
            attempts=2,
            automatic_returns=2,
            last_error="epias_provider_failure",
        )
        before = jobs.values().get(pk=job.pk)

        migrate(NEXT)
        new = MigrationExecutor(connection).loader.project_state([NEXT]).apps
        migrated = new.get_model("metering", "OfficialScheduleJob")._default_manager
        assert migrated.values().get(pk=job.pk) == {
            **before,
            "last_call": "",
            "last_call_status": "",
        }

        inserted = jobs.create(
            mapping_id=mapping.pk,
            target_date=TODAY - timedelta(days=1),
            available_at=NOW,
        )
        assert migrated.values_list("last_call", "last_call_status").get(pk=inserted.pk) == ("", "")
    finally:
        forward()
