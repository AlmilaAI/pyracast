import logging
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from datetime import date, datetime, timedelta
from threading import Event
from typing import Any
from zoneinfo import ZoneInfo

import psycopg.errors
import pytest
from allauth.account.models import EmailAddress
from django.contrib.auth.models import User
from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import OperationalError, connection, connections, transaction
from django.test import Client
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from pyracast.accounts.authorization import Member, Platform
from pyracast.accounts.models import Membership, Tenant, WorkspaceRole
from pyracast.background.deadlines import DATABASE_STATEMENT_SECONDS, LEASE, TIME_LIMIT
from pyracast.method_forecasts.background_admission import (
    Resource,
    may_start,
    ready_production_imports,
)
from pyracast.method_forecasts.capacity_save import save_capacity
from pyracast.method_forecasts.retrospective import Selection, _production_is_arriving
from pyracast.orchestration.delivery_health import delivery_health
from pyracast.plants import production_import_jobs as import_jobs
from pyracast.plants import production_import_runtime as runtime
from pyracast.plants import production_import_writes as import_writes
from pyracast.plants.capacity import DeclareLayout, capacity_rows, current_capacity
from pyracast.plants.models import (
    Plant,
    PlantEvent,
    PlantMethodFacts,
    PlantRegimeEvidence,
    PlantSensorReading,
    ProductionImportJob,
    ProductionObservation,
)
from pyracast.plants.production_import_reader import FileRefused
from pyracast.regions.models import Region, RegionStatus
from pyracast.trash import trash_region
from tests.support.admin_setup import form_fields
from tests.support.api import verified_admin
from tests.support.concurrency import (
    committed_elsewhere,
    row_locked_elsewhere,
    short_lock_timeout,
)
from tests.support.delivery_health import answering_broker
from tests.support.domain import NOW, System
from tests.support.plant_operations import add_capacity_row, make_plant

pytestmark = pytest.mark.django_db(transaction=True)

ONE_DAY_CSV = b"Start,End,MW\n2026-11-01 12:00,2026-11-01 13:00,10\n"
MULTI_CHUNK_CSV = (
    "Start,End,MW\n"
    + "".join(f"2026-10-{day:02d} 12:00,2026-10-{day:02d} 13:00,20\n" for day in range(1, 16))
).encode()
QUARTER = timedelta(minutes=15)
SENSOR_CSV = "\n".join(
    [
        "Start,End,MW,Isinim (W/m2),Panel temp",
        *(
            f"{datetime(2026, 11, 1, 12) + i * QUARTER},"
            f"{datetime(2026, 11, 1, 12) + (i + 1) * QUARTER},"
            f"{10 + i},{400 + i * 10},{20 + i}"
            for i in range(4)
        ),
    ]
).encode()


def _upload(
    system: System,
    plant: Plant,
    data: bytes = ONE_DAY_CSV,
    name: str = "secret-site-history.csv",
) -> ProductionImportJob:
    job, _ = import_jobs.upload(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        SimpleUploadedFile(name, data),
    )
    return job


def _confirm(system: System, plant: Plant, job: ProductionImportJob) -> ProductionImportJob:
    return import_jobs.review_action(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        job.pk,
        "confirm",
        {"review_version": job.review_version},
    )


def _deliver(
    job_id: int,
    *,
    wait: Callable[[float], None] = lambda _: None,
    admit: Callable[[int, datetime], bool] | None = None,
) -> ProductionImportJob:
    runtime.deliver_production_import(
        job_id,
        admit_background=admit or (lambda *_: True),
        mark_served=lambda *_: None,
        wait=wait,
    )
    return ProductionImportJob.objects.get(pk=job_id)


def _finish_logs(logs: pytest.LogCaptureFixture, event: str, job_id: int) -> list[tuple[int, str]]:
    prefix = f"{event} kind=production_import job_id={job_id} "
    return [
        (record.levelno, record.getMessage())
        for record in logs.records
        if record.getMessage().startswith(prefix)
    ]


def _setup_pre_approval_confirmed(
    monkeypatch: pytest.MonkeyPatch, *, change_power_before_approval: bool
) -> tuple[Tenant, User, Plant, ProductionImportJob]:
    now = NOW
    monkeypatch.setattr(timezone, "now", lambda: now)
    answering_broker(monkeypatch)
    tenant = Tenant.objects.create(name="PendingSite")
    member = User.objects.create_user(username="pending-admin", email="pending@example.com")
    EmailAddress.objects.create(user=member, email=member.email, primary=True, verified=True)
    Membership.objects.create(user=member, tenant=tenant, role=WorkspaceRole.ADMIN)
    client = Client()
    client.force_login(member)
    console, operator = verified_admin()
    site_resp = client.post(
        f"/api/tenants/{tenant.pk}/sites/",
        {
            "name": "Pending Plant",
            "latitude": 39,
            "longitude": 35,
            "mount_card": "tracker",
            "licence_choice": "unlicensed_own_site",
            "zero_export_device": "not_sure",
            "dc_capacity_mw": 12,
            "permitted_power_mw": 10,
            "production_start": "2025-10-01",
            "site_equipment": "none",
        },
        content_type="application/json",
    )
    assert site_resp.status_code == 201, site_resp.content
    plant = Plant.objects.get(region__tenant=tenant)
    noon = datetime(2026, 11, 1, 12, tzinfo=ZoneInfo("Europe/Istanbul"))
    csv_bytes = (
        "Start,End,MW\n"
        + "".join(
            f"{(noon + timedelta(hours=i)).isoformat()},"
            f"{(noon + timedelta(hours=i + 1)).isoformat()},{v}\n"
            for i, v in enumerate((4, 8, 5))
        )
    ).encode()
    root = (
        f"/api/tenants/{tenant.pk}/regions/{plant.region_id}/plants/{plant.pk}/production/imports/"
    )
    created = client.post(root, {"file": SimpleUploadedFile("pending.csv", csv_bytes)})
    assert created.status_code == 201, created.content
    job = _deliver(created.json()["id"])
    assert job.status == "review"
    confirmed = client.post(
        f"{root}{job.pk}/confirm/",
        {"review_version": job.review_version},
        content_type="application/json",
    )
    assert confirmed.status_code == 200, confirmed.content
    job.refresh_from_db()
    assert (job.status, job.configuration_id) == ("queued", None)
    assert job.confirmed_at is not None

    if change_power_before_approval:
        capacity = current_capacity(plant.pk)
        (row,) = capacity_rows(capacity)
        save_capacity(
            Platform(operator),
            tenant.pk,
            plant.region_id,
            plant.pk,
            capacity.revision,
            DeclareLayout(
                entry=row.entry,
                arrays=row.arrays,
                export_limit_mw=row.export_limit_mw,
                inverter_capacity_mw=6,
                stations=row.stations,
                storage=row.storage,
                other_generation=row.other_generation,
                provenance=row.provenance,
            ),
        )
    PlantRegimeEvidence.objects.create(
        plant=plant,
        kind="epdk_licence",
        reference="DOC",
        checked_by=operator,
        checked_at=now,
    )
    url = reverse("admin:workspace_plant", args=(plant.region_id,))
    form = {
        **form_fields(console.get(url).content, "approve"),
        "action": "approve",
    }
    approved = console.post(url, form)
    assert approved.status_code == 302, approved.content
    plant.refresh_from_db()
    plant.region.refresh_from_db()
    assert plant.region.status == RegionStatus.APPROVED
    return tenant, member, plant, job


def test_transient_region_lock_in_publish_recovers_on_retry(
    monkeypatch: pytest.MonkeyPatch,
    pyracast_logs: pytest.LogCaptureFixture,
) -> None:
    system, plant = make_plant(monkeypatch)
    job = _upload(system, plant, name="confidential-meter-export.csv")
    original_analyse = runtime._analyse
    original_review = runtime._review
    analyse_calls = 0
    review_calls = 0
    delays: list[float] = []

    with ExitStack() as locks:

        def analyse_then_lock(current: ProductionImportJob) -> Any:
            nonlocal analyse_calls
            analyse_calls += 1
            result = original_analyse(current)
            locks.enter_context(row_locked_elsewhere(Region, system.region.pk))
            return result

        def count_review(current: ProductionImportJob, result: Any) -> Any:
            nonlocal review_calls
            review_calls += 1
            return original_review(current, result)

        def release_during_backoff(delay: float) -> None:
            delays.append(delay)
            locks.close()

        monkeypatch.setattr(runtime, "_analyse", analyse_then_lock)
        monkeypatch.setattr(runtime, "_review", count_review)
        with short_lock_timeout():
            job = _deliver(job.pk, wait=release_during_backoff)

    assert analyse_calls == 1
    assert review_calls == 1
    assert delays == [0.25]
    assert (job.status, job.failures, job.lease_token, job.lease_expires_at) == (
        "review",
        0,
        None,
        None,
    )
    assert _finish_logs(pyracast_logs, "job_finish_recovered", job.pk) == [
        (
            logging.INFO,
            f"job_finish_recovered kind=production_import job_id={job.pk} "
            "error_type=LockNotAvailable retries=1",
        )
    ]
    assert _finish_logs(pyracast_logs, "job_finish_contended", job.pk) == []
    all_logs = "\n".join(record.getMessage() for record in pyracast_logs.records)
    assert "confidential-meter-export.csv" not in all_logs


def test_persistent_region_lock_in_publish_defers_to_uploaded_and_recovers(
    monkeypatch: pytest.MonkeyPatch,
    pyracast_logs: pytest.LogCaptureFixture,
) -> None:
    system, plant = make_plant(monkeypatch)
    job = _upload(system, plant)
    original_analyse = runtime._analyse
    delays: list[float] = []

    with ExitStack() as locks:

        def analyse_then_lock(current: ProductionImportJob) -> Any:
            result = original_analyse(current)
            locks.enter_context(row_locked_elsewhere(Region, system.region.pk))
            return result

        monkeypatch.setattr(runtime, "_analyse", analyse_then_lock)
        with short_lock_timeout():
            job = _deliver(job.pk, wait=delays.append)

        assert delays == [0.25, 1.0]
        assert (
            job.status,
            job.failures,
            job.lease_token,
            job.lease_expires_at,
            job.dispatched_at,
        ) == ("uploaded", 0, None, None, None)
        assert NOW + timedelta(seconds=30) <= job.available_at <= NOW + timedelta(seconds=60)
        assert may_start(NOW, Resource.COMPUTATION)
        assert not ready_production_imports(NOW).filter(pk=job.pk).exists()
        report = delivery_health(NOW, timedelta(minutes=5))
        assert report.counts["overdue_production_imports"] == 0
        assert report.counts["interrupted_production_imports"] == 0
        assert report.counts["failed_production_imports"] == 0

    assert _finish_logs(pyracast_logs, "job_finish_contended", job.pk) == [
        (
            logging.WARNING,
            f"job_finish_contended kind=production_import job_id={job.pk} "
            "error_type=LockNotAvailable retries=2 outcome=deferred",
        )
    ]

    monkeypatch.setattr(runtime, "_analyse", original_analyse)
    monkeypatch.setattr(timezone, "now", lambda: job.available_at)
    assert ready_production_imports(job.available_at).filter(pk=job.pk).exists()
    job = _deliver(job.pk)
    assert (job.status, job.failures, job.lease_token) == ("review", 0, None)


@pytest.mark.parametrize("change_power", [False, True])
def test_pre_approval_confirmed_file_contended_in_publish_defers_to_uploaded(
    monkeypatch: pytest.MonkeyPatch,
    change_power: bool,
) -> None:
    tenant, member, plant, job = _setup_pre_approval_confirmed(
        monkeypatch, change_power_before_approval=change_power
    )
    original_analyse = runtime._analyse

    with ExitStack() as locks:

        def analyse_then_lock(current: ProductionImportJob) -> Any:
            result = original_analyse(current)
            locks.enter_context(row_locked_elsewhere(Region, plant.region_id))
            return result

        monkeypatch.setattr(runtime, "_analyse", analyse_then_lock)
        with short_lock_timeout():
            job = _deliver(job.pk)

    assert job.status == "uploaded"
    assert job.confirmed_at is not None
    assert job.configuration_id == plant.current_configuration_id
    assert (job.failures, job.lease_token) == (0, None)
    assert not ProductionObservation.objects.filter(plant=plant).exists()

    # Repeating confirm with the same review_version remains idempotent while deferred in UPLOADED.
    reconfirmed = import_jobs.review_action(
        Member(member),
        tenant.pk,
        plant.region_id,
        plant.pk,
        job.pk,
        "confirm",
        {"review_version": job.review_version},
    )
    assert (reconfirmed.pk, reconfirmed.status) == (job.pk, "uploaded")

    # Retrospective planning still sees the confirmed file as arriving while deferred in UPLOADED.
    facts = PlantMethodFacts.objects.filter(plant=plant).first()
    selection = Selection(
        plant=plant,
        facts=facts,  # type: ignore[arg-type]
        capacity=current_capacity(plant.pk),
        period=None,
        as_of=NOW,
    )
    assert _production_is_arriving(selection, date(2026, 11, 2)) is True

    monkeypatch.setattr(runtime, "_analyse", original_analyse)
    monkeypatch.setattr(timezone, "now", lambda: job.available_at)
    job = _deliver(job.pk)
    if change_power:
        assert (job.status, job.confirmed_at, job.review_version, job.failures) == (
            "review",
            None,
            2,
            0,
        )
        assert not ProductionObservation.objects.filter(plant=plant).exists()
    else:
        assert (job.status, job.failures) == ("queued", 0)
        job = _deliver(job.pk)
        assert (job.status, job.failures) == ("succeeded", 0)
        assert ProductionObservation.objects.filter(plant=plant).count() == 3


def test_chunked_write_preserves_progress_on_persistent_contention_and_recovers_transient(
    monkeypatch: pytest.MonkeyPatch,
    pyracast_logs: pytest.LogCaptureFixture,
) -> None:
    system, plant = make_plant(monkeypatch)
    job = _deliver(_upload(system, plant, data=MULTI_CHUNK_CSV).pk)
    assert job.status == "review"
    _confirm(system, plant, job)

    original_lock = import_jobs.lock_job
    lock_calls = 0

    with ExitStack() as locks:

        def lock_region_before_second_chunk(
            job_id: int, *, nowait: bool = False
        ) -> ProductionImportJob | None:
            nonlocal lock_calls
            lock_calls += 1
            # Call 1: claim_import, call 2: chunk 1 commit, call 3: chunk 2 initial lock.
            if lock_calls == 3:
                locks.enter_context(row_locked_elsewhere(Region, system.region.pk))
            return original_lock(job_id, nowait=nowait)

        monkeypatch.setattr(runtime, "lock_job", lock_region_before_second_chunk)
        with short_lock_timeout():
            job = _deliver(job.pk)

    assert job.status == "queued"
    assert job.failures == 0
    assert job.lease_token is None
    assert job.day_cursor == date(2026, 10, 7)
    assert job.progress["days_done"] == 7
    assert job.progress["written"] == 7
    assert job.production_import_id is not None
    saved_import_id = job.production_import_id
    assert ProductionObservation.objects.filter(plant=plant).count() == 7
    assert PlantEvent.objects.filter(action="production_imported").count() == 0
    assert _finish_logs(pyracast_logs, "job_finish_contended", job.pk) == [
        (
            logging.WARNING,
            f"job_finish_contended kind=production_import job_id={job.pk} "
            "error_type=LockNotAvailable retries=2 outcome=deferred",
        )
    ]

    # Re-deliver with a transient Region lock on chunk 3: recovers cleanly on retry and finishes.
    monkeypatch.setattr(timezone, "now", lambda: job.available_at)
    lock_calls = 0
    delays: list[float] = []
    with ExitStack() as locks:

        def transient_on_third_chunk(
            job_id: int, *, nowait: bool = False
        ) -> ProductionImportJob | None:
            nonlocal lock_calls
            lock_calls += 1
            # Call 1: claim_import, call 2: chunk 2 commit, call 3: chunk 3 initial lock.
            if lock_calls == 3:
                locks.enter_context(row_locked_elsewhere(Region, system.region.pk))
            return original_lock(job_id, nowait=nowait)

        def release_on_backoff(delay: float) -> None:
            delays.append(delay)
            locks.close()

        monkeypatch.setattr(runtime, "lock_job", transient_on_third_chunk)
        with short_lock_timeout():
            job = _deliver(job.pk, wait=release_on_backoff)

    assert delays == [0.25]
    assert (job.status, job.failures, job.production_import_id) == (
        "succeeded",
        0,
        saved_import_id,
    )
    assert job.progress["written"] == 15
    assert ProductionObservation.objects.filter(plant=plant).count() == 15
    assert PlantEvent.objects.filter(action="production_imported").count() == 1
    assert _finish_logs(pyracast_logs, "job_finish_recovered", job.pk) == [
        (
            logging.INFO,
            f"job_finish_recovered kind=production_import job_id={job.pk} "
            "error_type=LockNotAvailable retries=1",
        )
    ]


def test_plant_lock_contention_releases_region_before_backoff_and_retries_nowait(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = make_plant(monkeypatch)
    job = _upload(system, plant)
    original_analyse = runtime._analyse
    delays: list[float] = []

    with ExitStack() as locks:

        def analyse_then_lock_plant(current: ProductionImportJob) -> Any:
            result = original_analyse(current)
            locks.enter_context(row_locked_elsewhere(Plant, plant.pk))
            return result

        def verify_region_free_and_release(delay: float) -> None:
            delays.append(delay)
            # The timed-out transaction rolled back before sleeping, so Region is unlocked.
            region_pk = committed_elsewhere(
                lambda: Region.objects.select_for_update(nowait=True).get(pk=system.region.pk).pk
            )
            assert region_pk == system.region.pk
            locks.close()

        monkeypatch.setattr(runtime, "_analyse", analyse_then_lock_plant)
        with short_lock_timeout(), CaptureQueriesContext(connection) as queries:
            job = _deliver(job.pk, wait=verify_region_free_and_release)

    assert delays == [0.25]
    assert job.status == "review"
    nowait_sql = [q["sql"] for q in queries if "FOR UPDATE NOWAIT" in q["sql"]]
    for table in ("regions_region", "plants_plant", "plants_productionimportjob"):
        assert any(table in sql for sql in nowait_sql), table


@pytest.mark.parametrize("contend_at", ["second_batch", "final_commit", "transient_batch"])
def test_sensor_batch_and_final_commit_contention_preserve_production_and_finish(
    monkeypatch: pytest.MonkeyPatch,
    pyracast_logs: pytest.LogCaptureFixture,
    contend_at: str,
) -> None:
    system, plant = make_plant(monkeypatch)
    job = _deliver(_upload(system, plant, data=SENSOR_CSV).pk)
    _confirm(system, plant, job)
    monkeypatch.setattr(runtime, "SENSOR_BATCH", 2)

    original_lock = import_jobs.lock_job
    lock_calls = 0
    # Call 1: claim_import, call 2: production chunk,
    # calls 3..6: 4 sensor batches (2 series * 2 batches), call 7: final SUCCEEDED commit.
    target_call = 7 if contend_at == "final_commit" else 4

    with ExitStack() as locks:

        def lock_at_target(job_id: int, *, nowait: bool = False) -> ProductionImportJob | None:
            nonlocal lock_calls
            lock_calls += 1
            if lock_calls == target_call:
                locks.enter_context(row_locked_elsewhere(Region, system.region.pk))
            return original_lock(job_id, nowait=nowait)

        def on_wait(_delay: float) -> None:
            if contend_at == "transient_batch":
                locks.close()

        monkeypatch.setattr(runtime, "lock_job", lock_at_target)
        with short_lock_timeout():
            job = _deliver(job.pk, wait=on_wait)

    expected_sensors = [
        (
            "light",
            datetime(2026, 11, 1, 9, tzinfo=ZoneInfo("UTC")) + i * QUARTER,
            15,
            float(400 + i * 10),
            "",
        )
        for i in range(4)
    ] + [
        (
            "panel_temperature",
            datetime(2026, 11, 1, 9, tzinfo=ZoneInfo("UTC")) + i * QUARTER,
            15,
            float(20 + i),
            "",
        )
        for i in range(4)
    ]

    def saved_sensors(import_id: int | None) -> list[tuple[str, datetime, int, float, str]]:
        rows = PlantSensorReading.objects.filter(plant=plant).order_by("quantity", "starts_at")
        assert set(rows.values_list("production_import_id", flat=True)) == {import_id}
        return [(r.quantity, r.starts_at, r.interval_minutes, r.value, r.mark) for r in rows]

    if contend_at == "transient_batch":
        assert (job.status, job.failures, job.progress["sensor_readings"]) == ("succeeded", 0, 8)
        assert saved_sensors(job.production_import_id) == expected_sensors
        assert PlantEvent.objects.filter(action="production_imported").count() == 1
        assert _finish_logs(pyracast_logs, "job_finish_recovered", job.pk) == [
            (
                logging.INFO,
                f"job_finish_recovered kind=production_import job_id={job.pk} "
                "error_type=LockNotAvailable retries=1",
            )
        ]
        return

    assert (job.status, job.failures, job.lease_token) == ("queued", 0, None)
    assert ProductionObservation.objects.filter(plant=plant).count() == 4
    expected_partial = 2 if contend_at == "second_batch" else 8
    assert PlantSensorReading.objects.filter(plant=plant).count() == expected_partial
    assert PlantEvent.objects.filter(action="production_imported").count() == 0
    assert _finish_logs(pyracast_logs, "job_finish_contended", job.pk) == [
        (
            logging.WARNING,
            f"job_finish_contended kind=production_import job_id={job.pk} "
            "error_type=LockNotAvailable retries=2 outcome=deferred",
        )
    ]

    monkeypatch.setattr(runtime, "lock_job", original_lock)
    monkeypatch.setattr(timezone, "now", lambda: job.available_at)
    job = _deliver(job.pk)
    assert (job.status, job.failures, job.progress["sensor_readings"]) == ("succeeded", 0, 8)
    assert ProductionObservation.objects.filter(plant=plant).count() == 4
    assert saved_sensors(job.production_import_id) == expected_sensors
    assert PlantEvent.objects.filter(action="production_imported").count() == 1


@pytest.mark.parametrize("persists", [True, False])
def test_validation_error_recovery_contention_defers_and_stops_on_redelivery(
    monkeypatch: pytest.MonkeyPatch,
    pyracast_logs: pytest.LogCaptureFixture,
    persists: bool,
) -> None:
    system, plant = make_plant(monkeypatch)
    job = _deliver(_upload(system, plant).pk)
    _confirm(system, plant, job)
    original_lock = import_jobs.lock_job
    original_commit = import_writes.commit_chunk
    lock_calls = 0

    with ExitStack() as locks:

        def fail_with_validation(*_args: Any, **_kwargs: Any) -> None:
            raise ValidationError("overlapping revision")

        def lock_region_on_recovery(
            job_id: int, *, nowait: bool = False
        ) -> ProductionImportJob | None:
            nonlocal lock_calls
            lock_calls += 1
            # Call 1: claim_import, call 2: chunk commit (raises ValidationError and rolls back),
            # call 3: ValidationError recovery lock_job.
            if lock_calls == 3:
                locks.enter_context(row_locked_elsewhere(Region, system.region.pk))
            return original_lock(job_id, nowait=nowait)

        monkeypatch.setattr(runtime, "commit_chunk", fail_with_validation)
        monkeypatch.setattr(runtime, "lock_job", lock_region_on_recovery)
        with short_lock_timeout():
            job = _deliver(job.pk)

    assert (job.status, job.failures, job.lease_token) == ("queued", 0, None)
    assert not ProductionObservation.objects.filter(plant=plant).exists()
    assert _finish_logs(pyracast_logs, "job_finish_contended", job.pk) == [
        (
            logging.WARNING,
            f"job_finish_contended kind=production_import job_id={job.pk} "
            "error_type=LockNotAvailable retries=2 outcome=deferred",
        )
    ]

    monkeypatch.setattr(runtime, "lock_job", original_lock)
    if not persists:
        monkeypatch.setattr(runtime, "commit_chunk", original_commit)
    monkeypatch.setattr(timezone, "now", lambda: job.available_at)
    job = _deliver(job.pk)
    if persists:
        assert (job.status, job.stop_reason, job.failures) == ("stopped", "revisions_changed", 0)
    else:
        assert (job.status, job.stop_reason, job.failures) == ("succeeded", "", 0)
        assert ProductionObservation.objects.filter(plant=plant).count() == 1


@pytest.mark.parametrize("stage", ["analysing", "writing"])
def test_file_refused_contention_defers_and_refuses_cleanly_on_retry(
    monkeypatch: pytest.MonkeyPatch,
    pyracast_logs: pytest.LogCaptureFixture,
    stage: str,
) -> None:
    system, plant = make_plant(monkeypatch)
    job = _upload(system, plant)
    if stage == "writing":
        job = _deliver(job.pk)
        _confirm(system, plant, job)

    with ExitStack() as locks:

        def refuse_while_contended(_current: ProductionImportJob) -> Any:
            locks.enter_context(row_locked_elsewhere(Region, system.region.pk))
            raise FileRefused("unreadable_file", mixed_days=[date(2026, 11, 1)])

        monkeypatch.setattr(runtime, "_analyse", refuse_while_contended)
        with short_lock_timeout():
            job = _deliver(job.pk)

    expected_deferred = "uploaded" if stage == "analysing" else "queued"
    assert (job.status, job.failures, job.lease_token) == (expected_deferred, 0, None)
    assert job.file_bytes is not None
    assert _finish_logs(pyracast_logs, "job_finish_contended", job.pk) == [
        (
            logging.WARNING,
            f"job_finish_contended kind=production_import job_id={job.pk} "
            "error_type=LockNotAvailable retries=2 outcome=deferred",
        )
    ]

    # Next delivery hits transient contention on FileRefused and recovers on retry.
    monkeypatch.setattr(timezone, "now", lambda: job.available_at)
    with ExitStack() as locks:

        def refuse_transient(_current: ProductionImportJob) -> Any:
            locks.enter_context(row_locked_elsewhere(Region, system.region.pk))
            raise FileRefused("unreadable_file", mixed_days=[date(2026, 11, 1)])

        monkeypatch.setattr(runtime, "_analyse", refuse_transient)
        with short_lock_timeout():
            job = _deliver(job.pk, wait=lambda _: locks.close())

    assert (job.status, job.stop_reason, job.failures, job.file_bytes) == (
        "refused",
        "file_refused",
        0,
        None,
    )
    assert job.review["refusal_code"] == "unreadable_file"
    assert job.review["mixed_days"] == {"count": 1, "days": 1, "first_days": ["2026-11-01"]}
    assert _finish_logs(pyracast_logs, "job_finish_recovered", job.pk) == [
        (
            logging.INFO,
            f"job_finish_recovered kind=production_import job_id={job.pk} "
            "error_type=LockNotAvailable retries=1",
        )
    ]


@pytest.mark.parametrize("action", ["cancel", "trash"])
def test_cancel_or_trash_during_backoff_preserves_fence_and_logs_ownership_lost(
    monkeypatch: pytest.MonkeyPatch,
    pyracast_logs: pytest.LogCaptureFixture,
    action: str,
) -> None:
    system, plant = make_plant(monkeypatch)
    job = _deliver(_upload(system, plant).pk)
    _confirm(system, plant, job)
    original_analyse = runtime._analyse
    claimed_token: list[Any] = []

    with ExitStack() as locks:

        def analyse_then_lock(current: ProductionImportJob) -> Any:
            claimed_token.append(current.lease_token)
            result = original_analyse(current)
            locks.enter_context(row_locked_elsewhere(Region, system.region.pk))
            return result

        def interrupt_during_backoff(_delay: float) -> None:
            locks.close()
            if action == "cancel":
                committed_elsewhere(
                    lambda: import_jobs.review_action(
                        Member(system.member),
                        system.tenant.pk,
                        system.region.pk,
                        plant.pk,
                        job.pk,
                        "cancel",
                        {},
                    )
                )
            else:
                committed_elsewhere(
                    lambda: trash_region(Member(system.member), system.tenant.pk, system.region.pk)
                )

        monkeypatch.setattr(runtime, "_analyse", analyse_then_lock)
        with short_lock_timeout():
            job = _deliver(job.pk, wait=interrupt_during_backoff)

    expected_reason = "cancelled" if action == "cancel" else "trashed"
    assert (job.status, job.stop_reason, job.fenced_token, job.file_bytes) == (
        "cancelled",
        expected_reason,
        claimed_token[0],
        None,
    )
    assert not ProductionObservation.objects.filter(plant=plant).exists()
    assert _finish_logs(pyracast_logs, "job_finish_contended", job.pk) == [
        (
            logging.WARNING,
            f"job_finish_contended kind=production_import job_id={job.pk} "
            "error_type=LockNotAvailable retries=1 outcome=ownership_lost",
        )
    ]


def test_expired_and_reclaimed_lease_during_contention_never_overwrites_new_owner(
    monkeypatch: pytest.MonkeyPatch,
    pyracast_logs: pytest.LogCaptureFixture,
) -> None:
    system, plant = make_plant(monkeypatch)
    job = _upload(system, plant)
    original_analyse = runtime._analyse

    with ExitStack() as locks:

        def analyse_then_lock(current: ProductionImportJob) -> Any:
            result = original_analyse(current)
            locks.enter_context(row_locked_elsewhere(Region, system.region.pk))
            return result

        def steal_after_expiry(_delay: float) -> None:
            locks.close()
            job.refresh_from_db()
            assert job.lease_expires_at is not None
            expired_at = job.lease_expires_at
            monkeypatch.setattr(timezone, "now", lambda: expired_at)
            monkeypatch.setattr(runtime, "_analyse", original_analyse)

            def run_other_worker() -> None:
                try:
                    _deliver(job.pk)
                finally:
                    connections.close_all()

            with ThreadPoolExecutor(max_workers=1) as pool:
                pool.submit(run_other_worker).result(timeout=20)

        monkeypatch.setattr(runtime, "_analyse", analyse_then_lock)
        with short_lock_timeout():
            job = _deliver(job.pk, wait=steal_after_expiry)

    assert (job.status, job.failures, job.attempts, job.lease_token) == (
        "review",
        1,
        2,
        None,
    )
    assert _finish_logs(pyracast_logs, "job_finish_contended", job.pk) == [
        (
            logging.WARNING,
            f"job_finish_contended kind=production_import job_id={job.pk} "
            "error_type=LockNotAvailable retries=0 outcome=ownership_lost",
        )
    ]


def test_locked_region_and_job_falls_back_to_lease_expiry_with_skip_locked(
    monkeypatch: pytest.MonkeyPatch,
    pyracast_logs: pytest.LogCaptureFixture,
) -> None:
    system, plant = make_plant(monkeypatch)
    job = _upload(system, plant)
    original_analyse = runtime._analyse

    with ExitStack() as locks:

        def hold_region_and_job(current: ProductionImportJob) -> Any:
            result = original_analyse(current)
            locks.enter_context(row_locked_elsewhere(Region, system.region.pk))
            locks.enter_context(row_locked_elsewhere(ProductionImportJob, job.pk))
            return result

        monkeypatch.setattr(runtime, "_analyse", hold_region_and_job)
        with short_lock_timeout(), CaptureQueriesContext(connection) as queries:
            job = _deliver(job.pk)

        assert (job.status, job.failures) == ("analysing", 0)
        assert job.lease_token is not None
        assert job.lease_expires_at is not None
        expires_at = job.lease_expires_at

    assert any(
        "plants_productionimportjob" in q["sql"] and "FOR UPDATE SKIP LOCKED" in q["sql"]
        for q in queries
    )
    assert _finish_logs(pyracast_logs, "job_finish_contended", job.pk) == [
        (
            logging.WARNING,
            f"job_finish_contended kind=production_import job_id={job.pk} "
            "error_type=LockNotAvailable retries=2 outcome=lease_fallback",
        )
    ]

    monkeypatch.setattr(runtime, "_analyse", original_analyse)
    monkeypatch.setattr(timezone, "now", lambda: expires_at)
    job = _deliver(job.pk)
    assert (job.status, job.failures, job.lease_token) == ("review", 1, None)


def test_repeated_deferrals_keep_failures_intact_and_saturate_attempts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = make_plant(monkeypatch)
    now = NOW
    monkeypatch.setattr(timezone, "now", lambda: now)

    job = _upload(system, plant, name="near-exhaustion.csv")
    assert runtime.claim_import(job.pk, lambda *_: True) is not None
    for _ in range(3):
        now += LEASE + timedelta(seconds=1)
        assert runtime.claim_import(job.pk, lambda *_: True) is not None
    # Now failures=3; the next expired reclaim inside deliver brings failures=4 (one before 5).
    now += LEASE + timedelta(seconds=1)
    original_analyse = runtime._analyse

    # Trigger 3 consecutive persistent-contention deferrals starting at failures=4.
    for expected_defer in range(3):
        with ExitStack() as locks:

            def analyse_and_lock(current: ProductionImportJob) -> Any:
                result = original_analyse(current)
                locks.enter_context(row_locked_elsewhere(Region, system.region.pk))
                return result

            monkeypatch.setattr(runtime, "_analyse", analyse_and_lock)
            with short_lock_timeout():
                job = _deliver(job.pk)
        assert (job.status, job.failures, job.lease_token) == ("uploaded", 4, None), expected_defer
        now = job.available_at

    # Also verify attempts saturates at smallint max (32767) without DB overflow.
    ProductionImportJob.objects.filter(pk=job.pk).update(attempts=32767)
    monkeypatch.setattr(runtime, "_analyse", original_analyse)
    job = _deliver(job.pk)
    assert (job.status, job.failures, job.attempts) == ("review", 4, 32767)


@pytest.mark.parametrize("exhaust_after_wait", [False, True])
def test_actor_budget_stops_retries_before_statement_margin(
    monkeypatch: pytest.MonkeyPatch,
    pyracast_logs: pytest.LogCaptureFixture,
    exhaust_after_wait: bool,
) -> None:
    system, plant = make_plant(monkeypatch)
    job = _upload(system, plant)
    original_analyse = runtime._analyse
    near_limit = TIME_LIMIT.total_seconds() - DATABASE_STATEMENT_SECONDS
    clock = [0.0]
    delays: list[float] = []
    monkeypatch.setattr(runtime, "monotonic", lambda: clock[0])

    with ExitStack() as locks:

        def advance_and_lock(current: ProductionImportJob) -> Any:
            result = original_analyse(current)
            clock[0] = near_limit - (1.0 if exhaust_after_wait else 0.1)
            locks.enter_context(row_locked_elsewhere(Region, system.region.pk))
            return result

        def slow_wait(delay: float) -> None:
            delays.append(delay)
            clock[0] = near_limit + 1.0

        monkeypatch.setattr(runtime, "_analyse", advance_and_lock)
        with short_lock_timeout():
            job = _deliver(job.pk, wait=slow_wait)

    assert delays == ([0.25] if exhaust_after_wait else [])
    assert (job.status, job.failures, job.lease_token) == ("uploaded", 0, None)
    assert _finish_logs(pyracast_logs, "job_finish_contended", job.pk) == [
        (
            logging.WARNING,
            f"job_finish_contended kind=production_import job_id={job.pk} "
            "error_type=LockNotAvailable retries=0 outcome=deferred",
        )
    ]


def test_locked_job_row_alone_reaches_job_lock_and_falls_back_to_lease_expiry(
    monkeypatch: pytest.MonkeyPatch,
    pyracast_logs: pytest.LogCaptureFixture,
) -> None:
    system, plant = make_plant(monkeypatch)
    job = _upload(system, plant)
    original_analyse = runtime._analyse

    with ExitStack() as locks:

        def hold_job_row_only(current: ProductionImportJob) -> Any:
            result = original_analyse(current)
            locks.enter_context(row_locked_elsewhere(ProductionImportJob, job.pk))
            return result

        monkeypatch.setattr(runtime, "_analyse", hold_job_row_only)
        with short_lock_timeout(), CaptureQueriesContext(connection) as queries:
            job = _deliver(job.pk)

        assert (job.status, job.failures) == ("analysing", 0)
        assert job.lease_token is not None
        assert job.lease_expires_at is not None
        expires_at = job.lease_expires_at

    # Region and Plant were unlocked, so lock_job reached ProductionImportJob FOR UPDATE NOWAIT
    # on retries before _defer_contended skipped the locked job row via SKIP LOCKED.
    assert any(
        "plants_productionimportjob" in q["sql"] and "FOR UPDATE NOWAIT" in q["sql"]
        for q in queries
    )
    assert any(
        "plants_productionimportjob" in q["sql"] and "FOR UPDATE SKIP LOCKED" in q["sql"]
        for q in queries
    )
    assert _finish_logs(pyracast_logs, "job_finish_contended", job.pk) == [
        (
            logging.WARNING,
            f"job_finish_contended kind=production_import job_id={job.pk} "
            "error_type=LockNotAvailable retries=2 outcome=lease_fallback",
        )
    ]

    monkeypatch.setattr(runtime, "_analyse", original_analyse)
    monkeypatch.setattr(timezone, "now", lambda: expires_at)
    job = _deliver(job.pk)
    assert (job.status, job.failures, job.lease_token) == ("review", 1, None)


def test_actor_time_limit_nearly_spent_skips_initial_lock_and_defer_transaction(
    monkeypatch: pytest.MonkeyPatch,
    pyracast_logs: pytest.LogCaptureFixture,
) -> None:
    # Case 1: <= DATABASE_LOCK_SECONDS remaining before _run_locked even starts skips the initial
    # lock attempt completely (zero FOR UPDATE queries after claim).
    system, plant = make_plant(monkeypatch, label="budget-entry")
    job = _upload(system, plant)
    original_analyse = runtime._analyse
    clock = [0.0]
    delays: list[float] = []
    monkeypatch.setattr(runtime, "monotonic", lambda: clock[0])

    def leave_one_second(current: ProductionImportJob) -> Any:
        result = original_analyse(current)
        clock[0] = TIME_LIMIT.total_seconds() - 1.0
        return result

    with monkeypatch.context() as patch:
        patch.setattr(runtime, "_analyse", leave_one_second)
        with CaptureQueriesContext(connection) as queries:
            job = _deliver(job.pk, wait=delays.append)

    assert delays == []
    # Only claim_import's own FOR UPDATE queries ran; no post-claim lock or SKIP LOCKED ran.
    assert not any("FOR UPDATE SKIP LOCKED" in q["sql"] for q in queries)
    assert not any("FOR UPDATE NOWAIT" in q["sql"] for q in queries)
    assert (job.status, job.failures) == ("analysing", 0)
    assert job.lease_token is not None

    # Case 2: 6s remain before initial lock; a 5s lock timeout leaves 1s <= DATABASE_LOCK_SECONDS,
    # so retries AND _defer_contended are skipped and lease_fallback is logged.
    system2, plant2 = make_plant(monkeypatch, label="budget-midlock")
    job2 = _upload(system2, plant2)
    clock[0] = 0.0
    original_lock = import_jobs.lock_job
    lock_calls = 0

    with ExitStack() as locks:

        def leave_six_seconds_and_lock(current: ProductionImportJob) -> Any:
            result = original_analyse(current)
            clock[0] = TIME_LIMIT.total_seconds() - 6.0
            locks.enter_context(row_locked_elsewhere(Region, system2.region.pk))
            return result

        def simulate_five_second_wait(
            job_id: int, *, nowait: bool = False
        ) -> ProductionImportJob | None:
            nonlocal lock_calls
            lock_calls += 1
            try:
                return original_lock(job_id, nowait=nowait)
            except OperationalError:
                if lock_calls == 2:
                    clock[0] += 5.0
                raise

        with monkeypatch.context() as patch:
            patch.setattr(runtime, "_analyse", leave_six_seconds_and_lock)
            patch.setattr(runtime, "lock_job", simulate_five_second_wait)
            with short_lock_timeout(), CaptureQueriesContext(connection) as queries2:
                job2 = _deliver(job2.pk, wait=delays.append)

    assert delays == []
    assert not any("FOR UPDATE SKIP LOCKED" in q["sql"] for q in queries2)
    assert (job2.status, job2.failures) == ("analysing", 0)
    assert job2.lease_token is not None
    assert _finish_logs(pyracast_logs, "job_finish_contended", job2.pk) == [
        (
            logging.WARNING,
            f"job_finish_contended kind=production_import job_id={job2.pk} "
            "error_type=LockNotAvailable retries=0 outcome=lease_fallback",
        )
    ]


def test_rolling_lease_renewal_across_chunks_tracks_renewed_lease_and_fixed_actor_deadline(
    monkeypatch: pytest.MonkeyPatch,
    pyracast_logs: pytest.LogCaptureFixture,
) -> None:
    system, plant = make_plant(monkeypatch)
    job = _deliver(_upload(system, plant, data=MULTI_CHUNK_CSV).pk)
    _confirm(system, plant, job)

    now = [NOW]
    clock = [0.0]
    monkeypatch.setattr(timezone, "now", lambda: now[0])
    monkeypatch.setattr(runtime, "monotonic", lambda: clock[0])

    original_lock = import_jobs.lock_job
    lock_calls = 0
    delays: list[float] = []

    with ExitStack() as locks:

        def advance_wall_clock_between_chunks(
            job_id: int, *, nowait: bool = False
        ) -> ProductionImportJob | None:
            nonlocal lock_calls
            lock_calls += 1
            if lock_calls == 2:
                # Chunk 1 commits 200s after claim (within 300s lease), renewing lease to +500s.
                now[0] = NOW + timedelta(seconds=200)
                clock[0] = 10.0
            elif lock_calls == 3:
                # Before chunk 2, wall clock passes the ORIGINAL lease expiry (+310s),
                # still 190s before the RENEWED lease (+500s); actor clock is 20s -> retries OK.
                now[0] = NOW + timedelta(seconds=310)
                clock[0] = 20.0
                locks.enter_context(row_locked_elsewhere(Region, system.region.pk))
            elif lock_calls == 5:
                # Before chunk 3 (after chunk 2 renewed lease to +610s), actor clock reaches 200s
                # (only 10s left of fixed 210s actor deadline despite 290s left on renewed lease).
                # Retries must be skipped and the chunk must defer cleanly.
                now[0] = NOW + timedelta(seconds=320)
                clock[0] = 200.0
                locks.enter_context(row_locked_elsewhere(Region, system.region.pk))
            return original_lock(job_id, nowait=nowait)

        def release_on_retry(delay: float) -> None:
            delays.append(delay)
            locks.close()

        monkeypatch.setattr(runtime, "lock_job", advance_wall_clock_between_chunks)
        with short_lock_timeout():
            job = _deliver(job.pk, wait=release_on_retry)

    assert delays == [0.25]
    assert (job.status, job.failures, job.progress["written"]) == ("queued", 0, 14)
    assert _finish_logs(pyracast_logs, "job_finish_recovered", job.pk) == [
        (
            logging.INFO,
            f"job_finish_recovered kind=production_import job_id={job.pk} "
            "error_type=LockNotAvailable retries=1",
        )
    ]
    assert _finish_logs(pyracast_logs, "job_finish_contended", job.pk) == [
        (
            logging.WARNING,
            f"job_finish_contended kind=production_import job_id={job.pk} "
            "error_type=LockNotAvailable retries=0 outcome=deferred",
        )
    ]


def test_real_postgresql_deadlock_between_region_and_plant_completes_cleanly(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = make_plant(monkeypatch)
    job = _upload(system, plant)
    original_analyse = runtime._analyse
    original_lock = import_jobs.lock_job
    peer_locked_plant = Event()
    worker_locked_region = Event()
    peer_finished = Event()
    lock_calls = 0

    def reverse_order_peer() -> None:
        try:
            with transaction.atomic():
                Plant.objects.select_for_update().get(pk=plant.pk)
                peer_locked_plant.set()
                assert worker_locked_region.wait(timeout=10)
                # Lock Region AFTER Plant to form a real lock cycle with lock_job (Region -> Plant).
                Region.objects.select_for_update().get(pk=system.region.pk)
        except OperationalError as error:
            if not isinstance(error.__cause__, psycopg.errors.DeadlockDetected):
                raise
        finally:
            connections.close_all()
            peer_finished.set()

    with ThreadPoolExecutor(max_workers=1) as pool:
        peer_future: list[Any] = []

        def start_peer_after_claim(current: ProductionImportJob) -> Any:
            result = original_analyse(current)
            peer_future.append(pool.submit(reverse_order_peer))
            assert peer_locked_plant.wait(timeout=10)
            return result

        def coordinate_lock(job_id: int, *, nowait: bool = False) -> ProductionImportJob | None:
            nonlocal lock_calls
            lock_calls += 1
            if lock_calls == 2:
                # Hold Region first, then signal peer to request Region while holding Plant.
                Region.objects.select_for_update().get(pk=system.region.pk)
                worker_locked_region.set()
            return original_lock(job_id, nowait=nowait)

        monkeypatch.setattr(runtime, "_analyse", start_peer_after_claim)
        monkeypatch.setattr(runtime, "lock_job", coordinate_lock)
        job = _deliver(job.pk, wait=lambda _: assert_event(peer_finished))
        peer_future[0].result(timeout=20)

    # Regardless of which backend PostgreSQL selected as deadlock victim, the worker recovered
    # in a clean transaction and completed the review without unhandled errors.
    assert (job.status, job.failures, job.lease_token) == ("review", 0, None)


def assert_event(event: Event) -> None:
    assert event.wait(timeout=10)


def test_deadlock_during_lock_acquisition_recovers_on_retry(
    monkeypatch: pytest.MonkeyPatch,
    pyracast_logs: pytest.LogCaptureFixture,
) -> None:
    system, plant = make_plant(monkeypatch)
    job = _upload(system, plant)
    original_lock = import_jobs.lock_job
    calls = 0

    def deadlock_once(job_id: int, *, nowait: bool = False) -> ProductionImportJob | None:
        nonlocal calls
        calls += 1
        # Call 1 is claim_import; call 2 is _publish attempt 0; call 3 is retry 1 (nowait=True).
        if calls == 2:
            assert not nowait
            error = OperationalError("deadlock detected")
            error.__cause__ = psycopg.errors.DeadlockDetected()
            raise error
        if calls == 3:
            assert nowait
        return original_lock(job_id, nowait=nowait)

    monkeypatch.setattr(runtime, "lock_job", deadlock_once)
    delays: list[float] = []
    job = _deliver(job.pk, wait=delays.append)

    assert delays == [0.25]
    assert (job.status, job.failures) == ("review", 0)
    assert _finish_logs(pyracast_logs, "job_finish_recovered", job.pk) == [
        (
            logging.INFO,
            f"job_finish_recovered kind=production_import job_id={job.pk} "
            "error_type=DeadlockDetected retries=1",
        )
    ]


def test_contention_after_lock_acquisition_and_other_db_errors_still_raise(
    monkeypatch: pytest.MonkeyPatch,
    pyracast_logs: pytest.LogCaptureFixture,
) -> None:
    system, plant = make_plant(monkeypatch)
    job = _deliver(_upload(system, plant).pk)
    _confirm(system, plant, job)
    delays: list[float] = []

    lock_error = OperationalError("post-lock contention")
    lock_error.__cause__ = psycopg.errors.LockNotAvailable()
    monkeypatch.setattr(
        runtime, "commit_chunk", lambda *_a, **_kw: (_ for _ in ()).throw(lock_error)
    )
    with pytest.raises(OperationalError) as caught:
        _deliver(job.pk, wait=delays.append)
    assert caught.value is lock_error
    assert delays == []
    assert _finish_logs(pyracast_logs, "job_finish_contended", job.pk) == []

    # Non-contention DatabaseError during lock_job propagates without retry.
    original_lock = import_jobs.lock_job
    for cause in (psycopg.errors.QueryCanceled(), None):
        other_system, other_plant = make_plant(monkeypatch, label=f"other-{cause}")
        other = _upload(other_system, other_plant)
        calls = 0
        raised_error = OperationalError("database failure")
        raised_error.__cause__ = cause

        def fail_on_publish(
            job_id: int,
            *,
            nowait: bool = False,
            _err: OperationalError = raised_error,
        ) -> ProductionImportJob | None:
            nonlocal calls
            calls += 1
            if calls == 2:
                raise _err
            return original_lock(job_id, nowait=nowait)

        with monkeypatch.context() as patch:
            patch.setattr(runtime, "lock_job", fail_on_publish)
            with pytest.raises(OperationalError) as caught_other:
                _deliver(other.pk, wait=delays.append)
        assert caught_other.value is raised_error
        assert delays == []
        assert _finish_logs(pyracast_logs, "job_finish_contended", other.pk) == []


def test_defer_contended_and_sensor_guard_edge_cases(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = make_plant(monkeypatch)
    job = _upload(system, plant)
    token = runtime.claim_import(job.pk, lambda *_: True)
    assert token is not None
    job.refresh_from_db()
    assert job.lease_expires_at is not None
    run = runtime._ImportRun(
        job_id=job.pk,
        token=token,
        status=job.status,
        lease_expires_at=job.lease_expires_at,
        deadline=time.monotonic() + TIME_LIMIT.total_seconds(),
        wait=lambda _: None,
    )

    deadlock = OperationalError("deadlock")
    deadlock.__cause__ = psycopg.errors.DeadlockDetected()
    with monkeypatch.context() as patch:
        patch.setattr(runtime, "release", lambda *_a, **_kw: (_ for _ in ()).throw(deadlock))
        assert runtime._defer_contended(run) == "lease_fallback"

    canceled = OperationalError("canceled")
    canceled.__cause__ = psycopg.errors.QueryCanceled()
    with monkeypatch.context() as patch:
        patch.setattr(runtime, "release", lambda *_a, **_kw: (_ for _ in ()).throw(canceled))
        with pytest.raises(OperationalError) as caught:
            runtime._defer_contended(run)
        assert caught.value is canceled

    # Ownership lost inside _defer_contended (expired lease / fenced job / deleted row).
    with monkeypatch.context() as patch:
        patch.setattr(timezone, "now", lambda: run.lease_expires_at)
        assert runtime._defer_contended(run) == "ownership_lost"

    # Sensor guard branches when _production_saved is False.
    sensor_system, sensor_plant = make_plant(monkeypatch, label="sensor-guard")
    sensor_job = _deliver(_upload(sensor_system, sensor_plant, data=SENSOR_CSV).pk)
    _confirm(sensor_system, sensor_plant, sensor_job)
    sensor_token = runtime.claim_import(sensor_job.pk, lambda *_: True)
    assert sensor_token is not None
    sensor_job.refresh_from_db()
    assert sensor_job.lease_expires_at is not None
    analysis = runtime._analyse(sensor_job)
    sensor_run = runtime._ImportRun(
        job_id=sensor_job.pk,
        token=sensor_token,
        status=sensor_job.status,
        lease_expires_at=sensor_job.lease_expires_at,
        deadline=time.monotonic() + TIME_LIMIT.total_seconds(),
        wait=lambda _: None,
    )
    # Batch guard: days_done=0 != days_total=1 stops with REVISIONS_CHANGED.
    runtime._write_sensors(sensor_job, sensor_run, analysis.sensors)
    sensor_job.refresh_from_db()
    assert (sensor_job.status, sensor_job.stop_reason) == ("stopped", "revisions_changed")

    # Final guard: empty sensors list with unsaved production stops with REVISIONS_CHANGED.
    sensor_job2 = _deliver(_upload(sensor_system, sensor_plant, data=SENSOR_CSV, name="s2.csv").pk)
    _confirm(sensor_system, sensor_plant, sensor_job2)
    sensor_token2 = runtime.claim_import(sensor_job2.pk, lambda *_: True)
    assert sensor_token2 is not None
    sensor_job2.refresh_from_db()
    assert sensor_job2.lease_expires_at is not None
    sensor_run2 = runtime._ImportRun(
        job_id=sensor_job2.pk,
        token=sensor_token2,
        status=sensor_job2.status,
        lease_expires_at=sensor_job2.lease_expires_at,
        deadline=time.monotonic() + TIME_LIMIT.total_seconds(),
        wait=lambda _: None,
    )
    runtime._write_sensors(sensor_job2, sensor_run2, [])
    sensor_job2.refresh_from_db()
    assert (sensor_job2.status, sensor_job2.stop_reason) == ("stopped", "revisions_changed")

    # Deleted job returns ownership_lost in _defer_contended, and lock_job returns None if the job
    # disappears after the unlocked identity lookup.
    select_plant = Plant.objects.select_for_update

    def delete_job_before_plant_lock(*, nowait: bool = False) -> Any:
        ProductionImportJob.objects.filter(pk=job.pk).delete()
        return select_plant(nowait=nowait)

    with monkeypatch.context() as patch, transaction.atomic():
        patch.setattr(Plant.objects, "select_for_update", delete_job_before_plant_lock)
        assert import_jobs.lock_job(job.pk, nowait=True) is None
    assert runtime._defer_contended(run) == "ownership_lost"


def test_stop_if_changed_after_claim_stops_without_publishing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = make_plant(monkeypatch)
    job = _upload(system, plant)
    original_analyse = runtime._analyse

    def change_capacity_during_analyse(current: ProductionImportJob) -> Any:
        result = original_analyse(current)
        response = add_capacity_row(
            system,
            plant,
            first_day=NOW.date().isoformat(),
            export_limit_mw=100,
            dc_capacity_mw=131,
        )
        assert response.status_code == 200, response.content
        return result

    monkeypatch.setattr(runtime, "_analyse", change_capacity_during_analyse)
    job = _deliver(job.pk)
    assert (job.status, job.stop_reason, job.file_bytes) == ("stopped", "capacity_changed", None)
