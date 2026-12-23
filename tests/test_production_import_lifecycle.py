from datetime import date, datetime, timedelta
from typing import Any
from uuid import uuid4

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import IntegrityError, transaction
from django.test import Client
from django.utils import timezone

from pyracast.accounts.authorization import Member
from pyracast.irradiance import local_day_bounds
from pyracast.plants import production_import_runtime as runtime
from pyracast.plants.models import Plant, PlantEvent, ProductionObservation
from pyracast.plants.production_import_jobs import review_action, upload
from pyracast.plants.production_import_writes import commit_chunk
from pyracast.retention import RETENTION
from pyracast.trash import restore_region, trash_region
from tests.support.domain import NOW
from tests.support.plant_operations import make_plant
from tests.support.production_changes import edit, write
from tests.support.provisional_measurements import DAY

pytestmark = pytest.mark.django_db(transaction=True)


def test_edits_after_review_survive_even_with_a_frozen_clock(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pyracast.plants.models import ProductionImportJob

    system, plant = make_plant(monkeypatch)
    start, _ = local_day_bounds(DAY, plant.region.timezone)
    client = Client()
    client.force_login(system.member)
    url = (
        f"/api/tenants/{system.tenant.pk}/regions/{system.region.pk}/"
        f"plants/{plant.pk}/production/imports/"
    )
    payload = b"Start,End,MW\n2026-11-01 12:00,2026-11-01 13:00,10\n"
    response = client.post(url, {"file": SimpleUploadedFile("history.csv", payload)})
    assert response.status_code == 201
    job = ProductionImportJob.objects.get()

    def deliver() -> None:
        runtime.deliver_production_import(
            job.pk, admit_background=lambda *_: True, mark_served=lambda *_: None
        )
        job.refresh_from_db()

    deliver()
    assert job.status == "review"
    assert (
        client.post(
            f"{url}{job.pk}/confirm/", {"review_version": 1}, content_type="application/json"
        ).status_code
        == 200
    )
    write(system, plant, [edit(start + timedelta(hours=12), 15)])
    deliver()
    assert job.status == "stopped"
    assert job.stop_reason == "revisions_changed"
    assert job.file_bytes is None
    assert ProductionObservation.objects.get().energy_mwh == 15
    assert client.post(url, {"file": SimpleUploadedFile("history.csv", payload)}).status_code == 201


def test_expiry_covers_waiting_and_abandoned_leases(monkeypatch: pytest.MonkeyPatch) -> None:
    from pyracast.plants.models import ProductionImportJob

    system, plant = make_plant(monkeypatch)
    retention = next(item for item in RETENTION if item.rows == "abandoned_production_imports")
    for status in ("uploaded", "review", "analysing", "queued", "writing"):
        fields: dict[str, Any] = {}
        if status in ("analysing", "writing"):
            fields.update(lease_token=uuid4(), lease_expires_at=NOW + timedelta(minutes=5))
        job = ProductionImportJob.objects.create(
            plant=plant,
            configuration=plant.current_configuration,
            actor=system.member,
            measurement_basis="net_export",
            code_run=0,
            capacity_revision=1,
            status=status,
            file_name="meter.csv",
            file_sha256="c" * 64,
            file_size=1,
            file_bytes=b"x",
            file_format="csv",
            cutoff_at=NOW,
            available_at=NOW,
            expires_at=NOW + timedelta(days=1),
            **fields,
        )
        with pytest.raises(IntegrityError), transaction.atomic():
            ProductionImportJob.objects.filter(pk=job.pk).update(
                status="expired", finished_at=NOW, lease_token=None, lease_expires_at=None
            )
        assert retention.run(NOW + timedelta(days=1)) == 1
        job.refresh_from_db()
        assert job.status == "expired"
        assert job.file_bytes is None
        assert job.lease_token is None
    assert not PlantEvent.objects.filter(action="production_imported").exists()


def test_trash_fences_the_running_reader(monkeypatch: pytest.MonkeyPatch) -> None:
    from pyracast.plants.models import ProductionImportJob

    system, plant = make_plant(monkeypatch)
    token = uuid4()
    job = ProductionImportJob.objects.create(
        plant=plant,
        configuration=plant.current_configuration,
        actor=system.member,
        measurement_basis="net_export",
        code_run=0,
        capacity_revision=1,
        status="analysing",
        file_name="meter.csv",
        file_sha256="c" * 64,
        file_size=1,
        file_bytes=b"x",
        file_format="csv",
        cutoff_at=NOW,
        available_at=NOW,
        expires_at=NOW + timedelta(days=1),
        lease_token=token,
        lease_expires_at=NOW + timedelta(minutes=5),
    )
    trash_region(Member(system.member), system.tenant.pk, system.region.pk)
    job.refresh_from_db()
    assert job.status == "cancelled"
    assert job.fenced_token == token
    assert job.lease_token is None
    assert job.file_bytes is None


def test_customer_import_review_hides_internal_fields_while_keeping_audit_data(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pyracast.plants.models import ProductionImportJob

    system, plant = make_plant(monkeypatch)
    client = Client()
    client.force_login(system.member)
    url = (
        f"/api/tenants/{system.tenant.pk}/regions/{system.region.pk}/"
        f"plants/{plant.pk}/production/imports/"
    )
    payload = (
        b"Start,End,MW\n"
        b"2026-11-01 01:00,2026-11-01 02:00,1\n"
        b"2026-11-01 09:00,2026-11-01 10:00,99\n"
        b"2026-11-01 10:00,2026-11-01 11:00,99\n"
        b"2026-11-01 11:00,2026-11-01 12:00,99\n"
        b"2026-11-01 12:00,2026-11-01 13:00,99\n"
        b"2026-11-01 13:00,2026-11-01 14:00,99\n"
    )
    response = client.post(url, {"file": SimpleUploadedFile("plateau.csv", payload)})
    assert response.status_code == 201
    job = ProductionImportJob.objects.get()
    runtime.deliver_production_import(
        job.pk, admit_background=lambda *_: True, mark_served=lambda *_: None
    )
    job.refresh_from_db()
    assert job.status == "review"
    assert job.review["night_zeroed"] == 1
    assert "daylight_rest_zeroed" in job.review
    assert job.review["capacity_min_mw"] is not None
    assert job.review["capacity_max_mw"] is not None
    assert set(job.review["warnings"]) >= {"plateau", "sun_check_skipped"}

    body = client.get(f"{url}{job.pk}/").json()
    assert body["timezone"] == plant.region.timezone
    review = body["review"]
    for hidden in (
        "capacity_min_mw",
        "capacity_max_mw",
        "night_zeroed",
        "daylight_rest_zeroed",
    ):
        assert hidden not in review
    assert review["warnings"] == []
    assert review["writable"] == 6
    assert review["samples"]

    # Actionable warnings stay in the customer review while internal ones stay filtered out.
    from pyracast.plants.production_import_api import _customer_review

    mixed = _customer_review(
        {
            "capacity_min_mw": 100.0,
            "capacity_max_mw": 100.0,
            "night_zeroed": 2,
            "daylight_rest_zeroed": 1,
            "warnings": [
                "plateau",
                "sun_offset_warning",
                "sun_check_skipped",
                "timestamp_edge_sun_mismatch",
            ],
            "writable": 10,
        }
    )
    assert mixed == {
        "warnings": ["sun_offset_warning", "timestamp_edge_sun_mismatch"],
        "writable": 10,
    }
    assert _customer_review({}) == {}


def test_a_confirmed_import_has_a_day_from_its_confirmation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = make_plant(monkeypatch)
    clock = NOW
    monkeypatch.setattr(timezone, "now", lambda: clock)
    scope = (Member(system.member), system.tenant.pk, plant.region_id, plant.pk)
    payload = b"Start,End,MW\n" + b"".join(
        b"2026-10-%02d 12:00,2026-10-%02d 13:00,20\n" % (day, day) for day in range(1, 29)
    )
    job, _ = upload(*scope, SimpleUploadedFile("history.csv", payload))

    def commit_a_minute_later(*args: Any) -> None:
        nonlocal clock
        commit_chunk(*args)
        clock += timedelta(minutes=1)

    def deliver() -> None:
        runtime.deliver_production_import(
            job.pk, admit_background=lambda *_: True, mark_served=lambda *_: None
        )
        job.refresh_from_db()

    deliver()
    assert job.status == "review"
    clock += timedelta(hours=23, minutes=58)
    review_action(*scope, job.pk, "confirm", {"review_version": job.review_version})
    monkeypatch.setattr(runtime, "commit_chunk", commit_a_minute_later)
    deliver()
    assert (job.status, ProductionObservation.objects.count()) == ("succeeded", 28)


def test_an_import_has_stops_judged_from_the_first_hour_it_changes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = make_plant(monkeypatch)
    scope = (Member(system.member), system.tenant.pk, plant.region_id, plant.pk)

    def judged_from_after_importing(*days: int) -> datetime | None:
        payload = b"Start,End,MW\n" + b"".join(
            b"2026-10-%02d 12:00,2026-10-%02d 13:00,10\n" % (day, day) for day in days
        )
        Plant.objects.filter(pk=plant.pk).update(
            stops_unjudged_since=None, stop_judgement_due_at=None, stop_evidence_changed_since=None
        )
        job, _ = upload(*scope, SimpleUploadedFile("history.csv", payload))
        for _ in range(2):
            runtime.deliver_production_import(
                job.pk, admit_background=lambda *_: True, mark_served=lambda *_: None
            )
            job.refresh_from_db()
            if job.status == "review":
                review_action(*scope, job.pk, "confirm", {"review_version": job.review_version})
        assert job.status == "succeeded"
        plant.refresh_from_db()
        return plant.stops_unjudged_since

    first, second = (
        local_day_bounds(date(2026, 10, day), plant.region.timezone)[0] + timedelta(hours=12)
        for day in (1, 2)
    )
    assert judged_from_after_importing(1) == first
    assert judged_from_after_importing(1, 2) == second


def test_days_saved_before_a_deletion_are_judged_after_the_restoration(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = make_plant(monkeypatch)
    scope = (Member(system.member), system.tenant.pk, plant.region_id, plant.pk)
    payload = b"Start,End,MW\n" + b"".join(
        b"2026-10-%02d 12:00,2026-10-%02d 13:00,0\n" % (day, day) for day in (1, 8, 15, 22)
    )
    job, _ = upload(*scope, SimpleUploadedFile("history.csv", payload))
    answers = iter((True, True, False))

    def deliver() -> None:
        runtime.deliver_production_import(
            job.pk, admit_background=lambda *_: next(answers), mark_served=lambda *_: None
        )
        job.refresh_from_db()

    deliver()
    review_action(*scope, job.pk, "confirm", {"review_version": job.review_version})
    deliver()
    assert (job.status, job.progress["written"]) == ("queued", 1)
    Plant.objects.filter(pk=plant.pk).update(
        stops_unjudged_since=None,
        stop_judgement_due_at=None,
        stop_evidence_changed_since=None,
        calibration_preparation_due_at=None,
    )
    trash_region(*scope[:3])
    restore_region(*scope[:3])
    job.refresh_from_db()
    assert job.status == "cancelled"
    plant.refresh_from_db()
    assert plant.stops_unjudged_since is not None
    assert plant.stops_unjudged_since <= ProductionObservation.objects.get().starts_at
    assert plant.calibration_preparation_due_at is not None
