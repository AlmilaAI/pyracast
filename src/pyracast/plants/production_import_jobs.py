from datetime import date, datetime, timedelta
from hashlib import sha256
from typing import Any

from django.core.files.uploadedfile import UploadedFile
from django.db import transaction
from django.db.models import Exists, OuterRef, Q, QuerySet
from django.utils import timezone

from pyracast.accounts.authorization import WorkspaceAccess, authorize_change
from pyracast.accounts.models import WorkspaceRole
from pyracast.background.lease import release
from pyracast.errors import ConflictError, DomainError, ErrorCode
from pyracast.irradiance import local_day_bounds
from pyracast.plants.capacity import current_capacity
from pyracast.plants.events import record_plant_event
from pyracast.plants.models import (
    LEASED_IMPORT_STATUSES,
    OPEN_IMPORT_STATUSES,
    Plant,
    PlantEventAction,
    ProductionImport,
    ProductionImportJob,
)
from pyracast.plants.models import (
    ProductionImportJobStatus as Status,
)
from pyracast.plants.models import (
    ProductionImportStopReason as Reason,
)
from pyracast.plants.operations import configuration_is_current
from pyracast.plants.preparation import readings_changed
from pyracast.plants.production_import_reader import MAX_PRODUCTION_IMPORT_BYTES
from pyracast.regions.models import Region


def summaries() -> QuerySet[ProductionImportJob]:
    return ProductionImportJob.objects.defer("file_bytes", "refused_csv_gz")


def nothing_to_write() -> dict[str, Any]:
    return dict.fromkeys(
        ("days_total", "days_done", "written", "unchanged", "refused", "gap_intervals"), 0
    )


def _lock_plant(tenant_id: int, region_id: int, plant_id: int) -> Plant:
    region = Region.objects.active().select_for_update().get(pk=region_id, tenant_id=tenant_id)
    plant = Plant.objects.select_for_update().get(pk=plant_id, region=region)
    plant.region = region
    return plant


def lock_job(job_id: int) -> ProductionImportJob | None:
    identity = (
        ProductionImportJob.objects.filter(pk=job_id)
        .values_list("plant__region_id", "plant_id")
        .first()
    )
    if identity is None:
        return None
    region_id, plant_id = identity
    # A purge can remove the job or plant before it removes the region.
    if (
        not Region.objects.select_for_update()
        .filter(pk=region_id, purge_started_at__isnull=True)
        .exists()
    ):
        return None
    plant = Plant.objects.select_for_update().get(pk=plant_id)
    job = summaries().select_for_update().get(pk=job_id, plant=plant)
    job.plant = plant
    return job


def finish(
    job: ProductionImportJob,
    status: Status,
    now: datetime,
    reason: str = "",
    *,
    fence: bool = False,
) -> None:
    if fence and job.status in LEASED_IMPORT_STATUSES:
        job.fenced_token, job.fenced_until = job.lease_token, job.lease_expires_at
    job.status = status
    job.stop_reason = reason
    job.finished_at = now
    job.file_bytes = None
    job.progress.pop("fingerprints", None)
    job.dispatched_at = None
    release(job)
    job.save()
    written = job.progress.get("written", 0)
    if written or status == Status.SUCCEEDED:
        record_plant_event(
            PlantEventAction.PRODUCTION_IMPORTED,
            plant_id=job.plant_id,
            actor=job.actor,
            details={
                "configuration_id": job.configuration_id,
                "measurement_basis": job.measurement_basis,
                "code_run": job.code_run,
                "import_job_id": job.pk,
                "production_import_id": job.production_import_id,
                "file_name": job.file_name,
                "file_sha256": job.file_sha256,
                "file_unit": job.file_unit,
                "interval_minutes": job.interval_minutes,
                "written": written,
                "unchanged": job.progress.get("unchanged", 0),
                "status": status,
                "refused": job.progress.get("refused", 0),
            },
        )
    if written and reason != Reason.TRASHED:
        first_day = date.fromisoformat(job.review["period"]["first_day"])
        readings_changed(job.plant_id, local_day_bounds(first_day, job.configuration.timezone)[0])


def stop_if_changed(job: ProductionImportJob, now: datetime) -> bool:
    plant = job.plant
    if plant.region.deleted_at is not None:
        finish(job, Status.CANCELLED, now, Reason.TRASHED, fence=True)
        return True
    if job.expires_at <= now:
        finish(job, Status.EXPIRED, now, Reason.EXPIRED)
        return True
    current = plant.current_configuration
    if current and current.measurement_basis != job.measurement_basis:
        reason = Reason.BASIS_CHANGED
    elif current and current.code_run != job.code_run:
        reason = Reason.CODE_RUN_CHANGED
    elif (
        current is None
        or current.pk != job.configuration_id
        or not configuration_is_current(current)
    ):
        reason = Reason.CONFIGURATION_CHANGED
    elif current_capacity(plant.pk).revision != job.capacity_revision:
        reason = Reason.CAPACITY_CHANGED
    else:
        return False
    finish(job, Status.STOPPED, now, reason)
    return True


def upload(
    access: WorkspaceAccess, tenant_id: int, region_id: int, plant_id: int, file: UploadedFile[Any]
) -> tuple[ProductionImportJob | ProductionImport, bool]:
    name = (file.name or "").strip()
    kind = name.rpartition(".")[2].lower()
    if kind not in ("csv", "xlsx") or not file.size:
        raise DomainError(ErrorCode.UNSUPPORTED_IMPORT_FORMAT)
    digest = sha256()
    data = bytearray()
    for chunk in file.chunks():
        if len(data) + len(chunk) > MAX_PRODUCTION_IMPORT_BYTES:
            raise DomainError(ErrorCode.IMPORT_FILE_TOO_LARGE)
        data.extend(chunk)
        digest.update(chunk)
    fingerprint = digest.hexdigest()
    with transaction.atomic():
        actor = authorize_change(access, tenant_id, role=WorkspaceRole.ADMIN).user
        plant = _lock_plant(tenant_id, region_id, plant_id)
        config = plant.current_configuration
        if not config or not configuration_is_current(config):
            raise ConflictError(ErrorCode.CONFIGURATION_UNAVAILABLE)
        jobs = summaries().filter(plant=plant)
        if current := jobs.filter(status__in=OPEN_IMPORT_STATUSES).first():
            if current.file_sha256 == fingerprint:
                return current, False
            raise ConflictError(ErrorCode.PRODUCTION_IMPORT_IN_PROGRESS)
        finished = jobs.filter(status=Status.SUCCEEDED, file_sha256=fingerprint)
        saved = finished.filter(sensors_only=False).first()
        if saved and ("sensors" in saved.review or finished.filter(sensors_only=True).exists()):
            return saved, False
        legacy = (
            ProductionImport.objects.filter(plant=plant, file_sha256=fingerprint)
            .filter(
                ~Exists(ProductionImportJob.objects.filter(production_import_id=OuterRef("pk")))
            )
            .first()
        )
        if legacy and not saved:
            return legacy, False
        now = timezone.now()
        return ProductionImportJob.objects.create(
            plant=plant,
            actor=actor,
            configuration=config,
            code_run=config.code_run,
            measurement_basis=config.measurement_basis,
            capacity_revision=current_capacity(plant.pk).revision,
            file_name=name,
            file_format=kind,
            file_sha256=fingerprint,
            file_size=len(data),
            file_bytes=bytes(data),
            # Files saved before sensor columns were read are read again for those alone.
            sensors_only=saved is not None,
            answers=saved.answers if saved else {},
            cutoff_at=now,
            expires_at=now + timedelta(days=1),
            available_at=now,
        ), True


def review_action(
    access: WorkspaceAccess,
    tenant_id: int,
    region_id: int,
    plant_id: int,
    job_id: int,
    action: str,
    values: dict[str, Any],
) -> ProductionImportJob:
    with transaction.atomic():
        authorize_change(access, tenant_id, role=WorkspaceRole.ADMIN)
        plant = _lock_plant(tenant_id, region_id, plant_id)
        job = summaries().select_for_update().get(plant=plant, pk=job_id)
        job.plant = plant
        now = timezone.now()
        if action == "cancel":
            if job.status in OPEN_IMPORT_STATUSES:
                finish(job, Status.CANCELLED, now, Reason.CANCELLED, fence=True)
            if job.status == Status.CANCELLED:
                return job
        elif job.review_version == values["review_version"]:
            if action == "confirm" and job.status in (
                Status.QUEUED,
                Status.WRITING,
                Status.SUCCEEDED,
            ):
                return job
            if job.status == Status.REVIEW and not stop_if_changed(job, now):
                if action == "answers":
                    answers = {k: v for k, v in values.items() if k != "review_version"}
                    if (
                        not answers
                        or (
                            "column" in answers
                            and answers["column"]
                            not in {o["column"] for o in job.review["column_options"]}
                        )
                        or (
                            "light_column" in answers
                            and answers["light_column"] not in job.review.get("light_options", [])
                        )
                    ):
                        raise DomainError(ErrorCode.INVALID_REQUEST)
                    job.answers = job.answers | answers
                    job.review_version += 1
                    job.status = Status.UPLOADED
                    job.refused_csv_gz = None
                    job.review = {}
                elif not job.review["questions"] and not job.review.get("refusal_code"):
                    if values.get("sensors_only") and not job.sensors_only:
                        if not job.review.get("sensors"):
                            raise DomainError(ErrorCode.INVALID_REQUEST)
                        job.sensors_only = True
                        job.progress = nothing_to_write()
                        job.refused_csv_gz = None
                    job.confirmed_at = now
                    job.status = Status.QUEUED
                else:
                    raise ConflictError(ErrorCode.PRODUCTION_IMPORT_STALE_REVIEW)
                job.available_at = now
                job.save()
                return job
    # A stale configuration must remain terminal after the conflict is returned.
    raise ConflictError(ErrorCode.PRODUCTION_IMPORT_STALE_REVIEW)


def expire_abandoned_production_imports(now: datetime, limit: int) -> int:
    due = (
        summaries()
        .filter(status__in=OPEN_IMPORT_STATUSES, expires_at__lte=now)
        .filter(Q(lease_expires_at__isnull=True) | Q(lease_expires_at__lte=now))
    )
    count = 0
    for job_id in list(due.order_by("expires_at", "pk").values_list("pk", flat=True)[:limit]):
        with transaction.atomic():
            if (job := lock_job(job_id)) and due.filter(pk=job_id).exists():
                finish(job, Status.EXPIRED, now, Reason.EXPIRED)
                count += 1
    return count


def cancel_region_imports(region_id: int, now: datetime) -> None:
    for job in (
        summaries()
        .filter(plant__region_id=region_id, status__in=OPEN_IMPORT_STATUSES)
        .select_for_update(of=("self",))
        .order_by("pk")
    ):
        finish(job, Status.CANCELLED, now, Reason.TRASHED, fence=True)
