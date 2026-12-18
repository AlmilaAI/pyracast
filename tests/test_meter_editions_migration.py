from datetime import timedelta
from typing import cast
from uuid import uuid4

import pytest

from pyracast.metering.models import (
    EpiasCollectionJob,
    EpiasConnectionRevision,
    EpiasSnapshot,
    MeterPublication,
    MeterRequest,
)
from pyracast.method_forecasts.background_candidates import due_background_epias_jobs
from pyracast.method_forecasts.inputs import recorded_call, recorded_inputs_match
from pyracast.notifications.jobs import process_notification
from pyracast.notifications.models import NotificationDelivery
from pyracast.plants.models import MethodIssue, PlantMethodFacts
from tests.support.metering import connect
from tests.support.method_issues import fake_version
from tests.support.migrations import forward, historical_rows, migrate_schema
from tests.support.morning import REFERENCE, TICK, Morning
from tests.support.morning import morning as morning
from tests.support.provisional_measurements import hourly_readings

pytestmark = pytest.mark.django_db(transaction=True)


def test_migration_preserves_legacy_snapshots_issues_and_reconciles_interrupted_work(
    morning: Morning,
) -> None:
    morning.hold_previous()
    fake_version(morning.monkeypatch)
    morning.cycle(REFERENCE + TICK)
    morning.cycle(REFERENCE + timedelta(minutes=20))
    delivery = NotificationDelivery.objects.get(scheduled_for=morning.now)
    assert process_notification(delivery.pk, morning.now)
    link = connect(morning.plant, morning.system.admin)
    jobs = EpiasCollectionJob.objects.filter(connection=link).order_by("pk")
    first, second, third, running = jobs[:4]
    for index, job in enumerate((first, second, third)):
        readings = hourly_readings(["1.5"] * 24, job.target_date)
        EpiasSnapshot.objects.create(
            job=job,
            connection=link,
            configuration=job.configuration,
            source_kind=job.source_kind,
            attempt=1,
            target_date=job.target_date,
            provider_plant=job.provider_plant if index < 2 else {},
            readings=readings[3:] if index == 1 else readings,
            complete=index != 1,
            collected_at=morning.now,
            available_at=morning.now,
            raw_payload={"items": readings[3:] if index == 1 else readings},
            content_sha256=str(index) * 64,
        )
        EpiasCollectionJob.objects.filter(pk=job.pk).update(status="succeeded", attempts=1)
    jobs.filter(pk=running.pk).update(
        status="running", attempts=1, lease_token=uuid4(), lease_expires_at=morning.now
    )
    # 0019 pre-dates 0025's shared-collection columns; clear them before comparing across rollback.
    jobs.update(subscription=None, requirement=None, receipt=None)

    def inventory() -> list[object]:
        return [
            list(model._default_manager.order_by("pk").values())
            for model in (
                EpiasConnectionRevision,
                EpiasCollectionJob,
                EpiasSnapshot,
                MethodIssue,
                PlantMethodFacts,
                NotificationDelivery,
            )
        ]

    before = inventory()
    expected = [
        before[0],
        [
            {
                **row,
                "status": "superseded",
                "lease_token": None,
                "lease_expires_at": None,
                "dispatched_at": None,
                "active_meter_request_id": None,
            }
            if row["status"] in ("pending", "awaiting_publication", "running")
            or row["lease_token"] is not None
            or row["lease_expires_at"] is not None
            else row
            for row in cast("list[dict[str, object]]", before[1])
        ],
        *before[2:],
    ]
    assert MethodIssue.objects.exists()
    assert NotificationDelivery.objects.filter(prepared_message__isnull=False).exists()
    try:
        apps = migrate_schema(("metering", "0019_official_schedule_knowledge"))
        assert historical_rows(apps, EpiasSnapshot).count() == 3
        assert historical_rows(apps, EpiasCollectionJob).get(pk=running.pk).status == "running"
    finally:
        forward()
    assert inventory() == expected
    assert EpiasCollectionJob.objects.get(pk=running.pk).status == "superseded"
    assert not EpiasCollectionJob.objects.filter(
        status__in=("pending", "awaiting_publication", "running")
    ).exists()
    assert not MeterRequest.objects.exists()
    assert not MeterPublication.objects.exists()
    assert not EpiasSnapshot.objects.exclude(meter_publication=None).exists()
    assert due_background_epias_jobs(morning.now).count() == 90
    for issue in MethodIssue.objects.all():
        assert recorded_inputs_match(issue, recorded_call(issue).prepare())
