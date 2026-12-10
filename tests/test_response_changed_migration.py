from datetime import timedelta

import pytest
from django.db import connection, transaction
from django.db.migrations.executor import MigrationExecutor

from pyracast.metering.models import EpiasCollectionJob, OfficialScheduleJob
from pyracast.plants.models import Plant
from tests.support.domain import NOW, System
from tests.support.metering import connect
from tests.support.migrations import forward, migrate
from tests.support.official_schedule_jobs import TODAY, JobProvider, manual_mapping
from tests.support.official_schedule_jobs import setup as setup

pytestmark = pytest.mark.django_db(transaction=True)
PREVIOUS = ("metering", "0015_meter_periods")
NEXT = ("metering", "0016_market_response_changed")


def jobs(system: System, plant: Plant) -> tuple[int, int]:
    connect(plant, system.admin)
    meter = EpiasCollectionJob.objects.order_by("pk").first()
    assert meter is not None
    plan = OfficialScheduleJob.objects.create(
        mapping=manual_mapping(system, plant), target_date=TODAY, available_at=NOW
    )
    return meter.pk, plan.pk


def test_both_job_tables_accept_a_changed_market_response(
    setup: tuple[System, Plant, JobProvider],
) -> None:
    system, plant, _ = setup
    meter, plan = jobs(system, plant)
    for model, pk in ((EpiasCollectionJob, meter), (OfficialScheduleJob, plan)):
        with transaction.atomic():
            model.objects.filter(pk=pk).update(last_error="epias_response_changed")
        assert model.objects.filter(pk=pk, last_error="epias_response_changed").exists()


def test_the_forward_migration_keeps_existing_jobs_without_an_attempt_end(
    setup: tuple[System, Plant, JobProvider],
) -> None:
    system, plant, _ = setup
    meter, plan = jobs(system, plant)
    migrate(PREVIOUS)
    try:
        old = MigrationExecutor(connection).loader.project_state([PREVIOUS]).apps
        tables = {
            "EpiasCollectionJob": meter,
            "OfficialScheduleJob": plan,
        }
        added = {
            "EpiasCollectionJob": {"attempt_ended_at": None},
            "OfficialScheduleJob": {"response_changed_at": None},
        }
        before = {}
        for name, pk in tables.items():
            rows = old.get_model("metering", name)._default_manager
            rows.filter(pk=pk).update(
                last_error="partial_data", available_at=NOW + timedelta(days=1)
            )
            before[name] = rows.values().get(pk=pk)
        migrate(NEXT)
        new = MigrationExecutor(connection).loader.project_state([NEXT]).apps
        for name, pk in tables.items():
            migrated = new.get_model("metering", name)._default_manager.values().get(pk=pk)
            assert migrated == {**before[name], **added[name]}
    finally:
        forward()
