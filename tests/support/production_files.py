import csv
from io import StringIO
from zoneinfo import ZoneInfo

from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import transaction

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
