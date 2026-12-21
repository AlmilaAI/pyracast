from datetime import timedelta
from typing import Any
from uuid import uuid4

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import IntegrityError, transaction
from django.test import Client

from pyracast.accounts.authorization import Member
from pyracast.irradiance import local_day_bounds
from pyracast.plants.models import PlantEvent, ProductionObservation
from pyracast.retention import RETENTION
from pyracast.trash import trash_region
from tests.support.domain import NOW
from tests.support.plant_operations import make_plant
from tests.support.production_changes import edit, write
from tests.support.provisional_measurements import DAY

pytestmark = pytest.mark.django_db(transaction=True)


def test_edits_after_review_survive_even_with_a_frozen_clock(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pyracast.plants import production_import_runtime as runtime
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
    from pyracast.plants import production_import_runtime as runtime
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
