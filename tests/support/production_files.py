import csv
from io import StringIO
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import transaction
from django.test import Client

from pyracast.accounts.authorization import Member, WorkspaceAccess, authorize_change
from pyracast.accounts.models import WorkspaceRole
from pyracast.plants.models import Plant, ProductionImportJob, ProductionObservation
from pyracast.plants.production_changes import (
    ObservationImportResult,
    ObservationInput,
    ProductionChange,
    change_production,
    lock_production_configuration,
)
from pyracast.plants.production_import_jobs import review_action, upload
from pyracast.plants.production_import_runtime import deliver_production_import
from tests.support.domain import System
from tests.support.plant_operations import make_plant


@transaction.atomic
def enter_observations(
    access: WorkspaceAccess,
    tenant_id: int,
    region_id: int,
    plant_id: int,
    *,
    configuration_id: int,
    unit: str,
    observations: list[ObservationInput],
) -> ObservationImportResult:
    authorize_change(access, tenant_id, role=WorkspaceRole.ADMIN)
    config = lock_production_configuration(tenant_id, region_id, plant_id, configuration_id)
    revisions = {
        (r.starts_at, r.ends_at): r.pk
        for r in ProductionObservation.objects.filter(
            plant_id=plant_id,
            is_current=True,
            code_run=config.code_run,
            measurement_basis=config.measurement_basis,
        )
    }
    return change_production(
        access,
        tenant_id,
        region_id,
        plant_id,
        configuration_id=configuration_id,
        unit=unit,
        confirm_implausible=True,
        changes=[
            ProductionChange(
                r.starts_at,
                r.ends_at,
                revisions.get((r.starts_at, r.ends_at)),
                "set",
                r.energy,
                r.quality,
                r.source,
            )
            for r in observations
        ],
    )


def import_file(
    system: System,
    plant: Plant,
    rows: list[ObservationInput],
    name: str = "readings.csv",
    unit: str = "MWh",
) -> ProductionImportJob:
    zone = ZoneInfo(system.binding.timezone)
    stream = StringIO()
    writer = csv.writer(stream)
    writer.writerow(["Start", "End", f"Actual ({unit})", "Status", "Source"])
    for row in rows:
        writer.writerow(
            [
                row.starts_at.astimezone(zone).isoformat(),
                row.ends_at.astimezone(zone).isoformat(),
                row.energy,
                row.quality,
                row.source,
            ]
        )
    scope = (Member(system.member), system.tenant.pk, plant.region_id, plant.pk)
    job, created = upload(*scope, SimpleUploadedFile(name, stream.getvalue().encode()))
    assert isinstance(job, ProductionImportJob)
    if created:

        def deliver() -> None:
            deliver_production_import(
                job.pk, admit_background=lambda *_: True, mark_served=lambda *_: None
            )
            job.refresh_from_db()

        deliver()
        assert job.status == "review", job.review
        review_action(*scope, job.pk, "confirm", {"review_version": job.review_version})
        deliver()
    assert job.status == "succeeded", job.review
    return job


class Screen:
    def __init__(self, monkeypatch: pytest.MonkeyPatch, label: str = "") -> None:
        self.system, self.plant = make_plant(monkeypatch, label=label)
        self.client = Client()
        self.client.force_login(self.system.member)
        self.root = imports_url(self.system, self.plant)
        self.job = ""

    def upload(self, data: bytes, name: str = "power.csv", status: int = 201) -> dict[str, Any]:
        response = self.client.post(self.root, {"file": SimpleUploadedFile(name, data)})
        assert response.status_code == status
        body: dict[str, Any] = response.json()
        if status == 201:
            self.job = f"{self.root}{body['id']}/"
        return body

    def deliver(self) -> Any:
        job_id = int(self.job.split("/")[-2])
        deliver_production_import(
            job_id, admit_background=lambda *_: True, mark_served=lambda *_: None
        )
        return ProductionImportJob.objects.get(pk=job_id)

    def post(self, action: str, version: int = 1, **answers: Any) -> None:
        result = self.client.post(
            self.job + action + "/",
            {"review_version": version, **answers},
            content_type="application/json",
        )
        assert result.status_code == 200, result.content

    def finish(self, version: int = 1) -> Any:
        self.post("confirm", version)
        job = self.deliver()
        while job.status == "queued":
            job = self.deliver()
        assert job.status == "succeeded"
        assert job.file_bytes is None
        return job


def imports_url(system: System, plant: Plant) -> str:
    return (
        f"/api/tenants/{system.tenant.pk}/regions/{system.region.pk}"
        f"/plants/{plant.pk}/production/imports/"
    )
