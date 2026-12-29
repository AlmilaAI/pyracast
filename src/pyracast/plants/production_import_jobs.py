from datetime import datetime, timedelta
from hashlib import sha256
from typing import Any

from django.core.files.uploadedfile import UploadedFile
from django.db import transaction
from django.db.models import Min, Q, QuerySet
from django.utils import timezone

from pyracast.accounts.authorization import WorkspaceAccess, authorize_change
from pyracast.accounts.models import WorkspaceRole
from pyracast.background.lease import release
from pyracast.errors import ConflictError, DomainError, ErrorCode
from pyracast.plants.capacity import current_capacity
from pyracast.plants.events import record_plant_event
from pyracast.plants.models import (
    LEASED_IMPORT_STATUSES,
    OPEN_IMPORT_STATUSES,
    Plant,
    PlantConfiguration,
    PlantEventAction,
    ProductionImportFormat,
    ProductionImportJob,
    ProductionObservation,
)
from pyracast.plants.models import (
    ProductionImportJobStatus as Status,
)
from pyracast.plants.models import (
    ProductionImportStopReason as Reason,
)
from pyracast.plants.operations import configuration_is_current
from pyracast.plants.parameters import declaration
from pyracast.plants.production_import_reader import MAX_PRODUCTION_IMPORT_BYTES
from pyracast.plants.production_import_review import Progress
from pyracast.plants.stop_checks import readings_arrived
from pyracast.regions.models import Region, RegionStatus

# How long an upload waits for its confirmation, and a confirmed one for its writing.
OPEN_FOR = timedelta(days=1)
# How long a confirmed file waits for its plant's approval: the owner's decision.
WAITS_FOR_APPROVAL = timedelta(days=30)
MOST_WAITING_FILES = 5
FORMAT_BY_EXTENSION = {
    "csv": ProductionImportFormat.CSV,
    # Excel gives this extension to its tab-separated and Unicode text files.
    "txt": ProductionImportFormat.CSV,
    "xlsx": ProductionImportFormat.XLSX,
}


def summaries() -> QuerySet[ProductionImportJob]:
    return ProductionImportJob.objects.defer("file_bytes", "refused_csv_gz")


def nothing_to_write() -> Progress:
    return {
        "days_total": 0,
        "days_done": 0,
        "written": 0,
        "unchanged": 0,
        "refused": 0,
        "gap_intervals": 0,
    }


def _lock_plant(tenant_id: int, region_id: int, plant_id: int) -> Plant:
    region = Region.objects.active().select_for_update().get(pk=region_id, tenant_id=tenant_id)
    plant = Plant.objects.select_for_update().get(pk=plant_id, region=region)
    plant.region = region
    return plant


def lock_job(job_id: int, *, nowait: bool = False) -> ProductionImportJob | None:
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
        not Region.objects.select_for_update(nowait=nowait)
        .filter(pk=region_id, purge_started_at__isnull=True)
        .exists()
    ):
        return None
    plant = Plant.objects.select_for_update(nowait=nowait).get(pk=plant_id)
    job = summaries().select_for_update(nowait=nowait).filter(pk=job_id, plant=plant).first()
    if job is not None:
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
    if first_written := _first_written(job):
        readings_arrived(job.plant_id, first_written, timezone.now())


def _first_written(job: ProductionImportJob) -> datetime | None:
    """The first moment the import changed; the file itself may begin with unchanged days."""
    rows = ProductionObservation.objects.filter(production_import__jobs=job)
    first: datetime | None = rows.aggregate(first=Min("starts_at"))["first"]
    return first


def stop_if_changed(job: ProductionImportJob, now: datetime) -> bool:
    plant = job.plant
    if plant.region.deleted_at is not None:
        finish(job, Status.CANCELLED, now, Reason.TRASHED, fence=True)
        return True
    if job.expires_at <= now:
        finish(job, Status.EXPIRED, now, Reason.EXPIRED)
        return True
    if job.configuration_id is None:
        return False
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


def _approved_details(plant: Plant) -> PlantConfiguration | None:
    current = plant.current_configuration
    return current if current is not None and configuration_is_current(current) else None


def read_by_present_details(job: ProductionImportJob, now: datetime) -> None:
    """Until an approval gives a job its technical details, each reading follows the plant's own."""
    if job.configuration_id is not None:
        return
    approved = _approved_details(job.plant)
    details = approved or declaration(job.plant)
    if details is None:
        raise ConflictError(ErrorCode.CONFIGURATION_UNAVAILABLE)
    job.measurement_basis = details.measurement_basis
    job.capacity_revision = current_capacity(job.plant_id).revision
    if approved is None:
        return
    job.configuration = approved
    job.code_run = approved.code_run
    if job.confirmed_at is not None:
        job.expires_at = max(job.expires_at, now + OPEN_FOR)


def _in_first_review(plant: Plant) -> bool:
    return plant.region.status == RegionStatus.PENDING and plant.current_configuration_id is None


def _require_room_before_approval(plant: Plant) -> None:
    """The caller holds the workspace lock."""
    waiting = ProductionImportJob.objects.filter(
        plant__region__tenant_id=plant.region.tenant_id,
        configuration__isnull=True,
        status__in=OPEN_IMPORT_STATUSES,
    )
    if waiting.count() >= MOST_WAITING_FILES:
        raise ConflictError(ErrorCode.PRODUCTION_IMPORT_WAITING_LIMIT)


def upload(
    access: WorkspaceAccess, tenant_id: int, region_id: int, plant_id: int, file: UploadedFile[Any]
) -> tuple[ProductionImportJob, bool]:
    """Open an import, or answer with the open one of the same file. A finished file is read again:
    what it once saved, or the plant details it was judged by, may have changed since."""
    name = (file.name or "").strip()
    file_format = FORMAT_BY_EXTENSION.get(name.rpartition(".")[2].lower())
    if file_format is None or not file.size:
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
        approved = _approved_details(plant)
        if approved is None and not _in_first_review(plant):
            raise ConflictError(ErrorCode.CONFIGURATION_UNAVAILABLE)
        if current := summaries().filter(plant=plant, status__in=OPEN_IMPORT_STATUSES).first():
            if current.file_sha256 == fingerprint:
                return current, False
            raise ConflictError(ErrorCode.PRODUCTION_IMPORT_IN_PROGRESS)
        if approved is None:
            _require_room_before_approval(plant)
        now = timezone.now()
        job = ProductionImportJob(
            plant=plant,
            actor=actor,
            code_run=0,
            file_name=name,
            file_format=file_format,
            file_sha256=fingerprint,
            file_size=len(data),
            file_bytes=bytes(data),
            cutoff_at=now,
            expires_at=now + OPEN_FOR,
            available_at=now,
        )
        read_by_present_details(job, now)
        job.save()
        return job, True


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
            if action == "confirm" and (
                job.status in (Status.QUEUED, Status.WRITING, Status.SUCCEEDED)
                or (
                    job.status in (Status.UPLOADED, Status.ANALYSING)
                    and job.confirmed_at is not None
                )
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
                    job.expires_at = now + (
                        WAITS_FOR_APPROVAL if job.configuration_id is None else OPEN_FOR
                    )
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
