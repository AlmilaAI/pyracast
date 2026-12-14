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
