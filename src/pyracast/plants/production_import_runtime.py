import csv
import gzip
from collections import Counter
from collections.abc import Callable
from datetime import datetime
from io import StringIO
from itertools import batched
from time import monotonic
from typing import cast
from uuid import UUID

from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Max
from django.utils import timezone

from pyracast.accounts.fairness import advance_turn, band
from pyracast.background.admission import lock_admission
from pyracast.background.claims import claim_unless_contended
from pyracast.background.deadlines import DATABASE_STATEMENT_SECONDS, LEASE, TIME_LIMIT
from pyracast.background.lease import expired, owns, release, take
from pyracast.background.retry_policy import PRODUCTION_IMPORT
from pyracast.db import read_snapshot
from pyracast.plants.capacity import plant_capacity
from pyracast.plants.models import (
    LEASED_IMPORT_STATUSES,
    Plant,
    PlantConfiguration,
    ProductionImportJob,
    ProductionObservation,
    SensorQuantity,
)
from pyracast.plants.models import (
    ProductionImportJobStatus as Status,
)
from pyracast.plants.models import (
    ProductionImportStopReason as Reason,
)
from pyracast.plants.production_import_analysis import (
    Analysis,
    Refusal,
    analyse_file,
    asks_nothing_new,
    named_days,
)
from pyracast.plants.production_import_jobs import (
    finish,
    lock_job,
    nothing_to_write,
    read_by_present_details,
    stop_if_changed,
)
from pyracast.plants.production_import_reader import FileRefused, read_file
from pyracast.plants.production_import_review import Progress, Review, Sample
from pyracast.plants.production_import_writes import (
    chunks,
    classify,
    commit_chunk,
    revisions_changed,
)
from pyracast.plants.sensor_readings import (
    LEVEL_HISTORY,
    SensorReading,
    SensorSeries,
    Site,
    mark_light_jumps,
)
from pyracast.plants.sensor_storage import replace_readings, sensor_readings
from pyracast.regions.models import Region

SENSOR_BATCH = 5000
WRITING_SECONDS = 60
# The last moment of a run at which it may start another day group.
LAST_GROUP_START_SECONDS = TIME_LIMIT.total_seconds() - DATABASE_STATEMENT_SECONDS

type Admit = Callable[[int, datetime], bool]
type Served = Callable[[int, datetime], None]


@transaction.atomic
def claim_import(
    job_id: int, admit_background: Admit, mark_served: Served | None = None
) -> UUID | None:
    lock_admission()
    job = lock_job(job_id)
    now = timezone.now()
    if not job or job.status not in (Status.UPLOADED, Status.QUEUED, *LEASED_IMPORT_STATUSES):
        return None
    job.dispatched_at = None
    if (
        not expired(job, now)
        or job.available_at > now
        or (job.fenced_until and job.fenced_until > now)
        or not admit_background(job_id, now)
    ):
        job.save(update_fields=["dispatched_at"])
        return None
    if stop_if_changed(job, now):
        return None
    if job.status in LEASED_IMPORT_STATUSES:
        job.failures += 1
        if PRODUCTION_IMPORT.exhausted(job.failures):
            finish(job, Status.STOPPED, now, Reason.ATTEMPTS_EXHAUSTED)
            return None
    read_as_confirmed = job.configuration_id is not None
    read_by_present_details(job, now)
    if job.status == Status.QUEUED and job.configuration_id is None:
        job.save(update_fields=["dispatched_at"])
        return None
    status = (
        Status.WRITING
        if read_as_confirmed and job.status in (Status.QUEUED, Status.WRITING)
        else Status.ANALYSING
    )
    token = take(job, status, now, LEASE)
    job.save()
    if mark_served:
        mark_served(job.plant_id, now)
    else:
        Plant.objects.filter(pk=job.plant_id).update(last_background_served_at=now)
    tenant = job.plant.region.tenant
    advance_turn(
        band("production_import", tenant.is_internal),
        workspace_id=tenant.pk,
        item_id=job.plant_id,
        is_internal=tenant.is_internal,
        now=now,
    )
    return token


def _refused_csv(rows: list[Refusal]) -> bytes | None:
    if not rows:
        return None
    output = StringIO(newline="")
    writer = csv.writer(output)
    for r in rows:
        writer.writerow(
            (
                r.record.sheet,
                r.record.number,
                r.stamp,
                r.value,
                r.reason,
            )
        )
    data = gzip.compress(output.getvalue().encode("utf-8"))
    if len(data) > 2 * 1024 * 1024:
        raise FileRefused("file_limits")
    return data


def _review(job: ProductionImportJob, result: Analysis) -> Progress:
    review = result.review
    if review.get("refusal_code") or review.get("questions"):
        return {}
    stats: Counter[str] = Counter()
    fingerprints = {}
    days = 0
    samples: list[Sample] = []
    with read_snapshot():
        job.reviewed_at = timezone.now()
        job.reviewed_observation_id = (
            ProductionObservation.objects.filter(
                plant_id=job.plant_id,
                measurement_basis=job.measurement_basis,
                code_run=job.code_run,
            ).aggregate(maximum=Max("pk"))["maximum"]
            or 0
        )
        for chunk in chunks(result.rows):
            changes = classify(job, chunk, job.reviewed_at)
            result.refused.extend(changes.refused)
            stats.update(changes.counts)
            fingerprints[chunk.key] = changes.fingerprint
            days += chunk.days
            if not samples:
                rejected = {r.record for r in changes.refused}
                examples = [
                    row
                    for row in chunk.rows
                    if row.quality == "valid" and row.record not in rejected
                ]
                for row in sorted(examples, key=lambda r: -r.energy_mwh)[:2]:
                    samples.append(
                        {
                            "raw": row.value,
                            "start": row.starts_at.isoformat(),
                            "end": row.ends_at.isoformat(),
                            "energy_mwh": float(row.energy_mwh),
                        }
                    )
    review.update(cast(Review, dict(stats)))
    review.update(
        {"samples": samples, "unchanged": stats["unchanged"], "writable": stats["writable"]}
    )
    result.count_refusals()
    if not stats["unchanged"] and not stats["writable"]:
        review["refusal_code"] = "no_valid_rows"
    return {
        "fingerprints": fingerprints,
        "days_total": days,
        "days_done": 0,
        "written": 0,
        "unchanged": 0,
        "refused": review["refused"],
        "refused_by_reason": review["refused_by_reason"],
        "gap_intervals": review.get("gap_intervals", 0),
    }


def _active(job_id: int, token: UUID, status: str) -> ProductionImportJob | None:
    job = lock_job(job_id)
    now = timezone.now()
    if (
        job
        and owns(job, token, status, now)
        and not job.fenced_token
        and not stop_if_changed(job, now)
    ):
        return job
    return None


def _place(job: ProductionImportJob) -> PlantConfiguration | Region:
    return job.configuration or job.plant.region


def _analyse(job: ProductionImportJob) -> Analysis:
    place = _place(job)
    _, capacities = plant_capacity(job.plant)
    data = bytes(job.file_bytes or b"")
    result = analyse_file(
        read_file(data, job.file_format),
        job.answers,
        zone=place.timezone,
        latitude=place.latitude,
        longitude=place.longitude,
        basis=job.measurement_basis,
        capacities=capacities,
        cutoff=job.cutoff_at,
    )
    if job.sensors_only and job.status == Status.WRITING:
        result.rows.clear()
        result.refused.clear()
        result.count_refusals()
    return result


def _publish(job: ProductionImportJob, token: UUID, result: Analysis) -> None:
    progress = _review(job, result)
    refused = _refused_csv(result.refused)
    with transaction.atomic():
        current = _active(job.pk, token, Status.ANALYSING)
        if not current:
            return
        # Only a file confirmed before its plant's approval is read again after its confirmation.
        confirmed = current.confirmed_at is not None
        goes_on = confirmed and asks_nothing_new(current.review, result.review)
        current.review = result.review
        current.progress = nothing_to_write() if current.sensors_only and goes_on else progress
        current.refused_csv_gz = None if current.sensors_only and goes_on else refused
        current.file_unit = result.review.get("file_unit", "")
        current.interval_minutes = result.review.get("interval_minutes")
        current.reviewed_at = job.reviewed_at
        current.reviewed_observation_id = job.reviewed_observation_id
        if code := result.review.get("refusal_code"):
            reason = Reason.NO_VALID_ROWS if code == "no_valid_rows" else Reason.FILE_REFUSED
            finish(current, Status.REFUSED, timezone.now(), reason)
            return
        if goes_on:
            current.status = Status.QUEUED
            current.available_at = timezone.now()
        else:
            current.status = Status.REVIEW
        if confirmed and not goes_on:
            current.confirmed_at = None
            current.sensors_only = False
            current.review_version += 1
        release(current)
        current.save()


def _write(
    job: ProductionImportJob,
    token: UUID,
    result: Analysis,
    admit: Admit,
    started: float,
) -> None:
    write_until = min(monotonic() + WRITING_SECONDS, started + LAST_GROUP_START_SECONDS)
    for chunk in chunks(result.rows):
        if job.day_cursor and chunk.rows[-1].day <= job.day_cursor:
            continue
        try:
            with transaction.atomic():
                current = _active(job.pk, token, Status.WRITING)
                if not current:
                    return
                now = timezone.now()
                changes = classify(current, chunk, now)
                if revisions_changed(current, chunk) or changes.fingerprint != current.progress[
                    "fingerprints"
                ].get(chunk.key):
                    finish(current, Status.STOPPED, now, Reason.REVISIONS_CHANGED)
                    return
                commit_chunk(current, chunk, changes)
                if current.progress["days_done"] == current.progress["days_total"]:
                    if not result.sensors:
                        finish(current, Status.SUCCEEDED, now)
                        return
                elif monotonic() >= write_until or not admit(job.pk, now):
                    current.status = Status.QUEUED
                    current.available_at = now
                    release(current)
                    current.save()
                    return
                current.lease_expires_at = now + LEASE
                current.save()
        except ValidationError:
            with transaction.atomic():
                if current := _active(job.pk, token, Status.WRITING):
                    finish(current, Status.STOPPED, timezone.now(), Reason.REVISIONS_CHANGED)
            return
    _write_sensors(job, token, result.sensors)


def _write_sensors(job: ProductionImportJob, token: UUID, sensors: list[SensorSeries]) -> None:
    """Runs after the last production day; an interrupted run starts over and replaces its rows."""
    for series in sensors:
        if series.column.quantity == SensorQuantity.LIGHT:
            start = series.readings[0].starts_at
            earlier = [
                SensorReading(saved.starts_at, saved.interval_minutes, saved.value, saved.mark)
                for saved in sensor_readings(
                    job.plant_id, SensorQuantity.LIGHT, start - LEVEL_HISTORY, start
                )
            ]
            place = _place(job)
            site = Site(place.timezone, place.latitude, place.longitude)
            mark_light_jumps(series, earlier, site)
    for series in sensors:
        for batch in batched(series.readings, SENSOR_BATCH, strict=False):
            with transaction.atomic():
                current = _active(job.pk, token, Status.WRITING)
                if not current or not _production_saved(current):
                    break
                replace_readings(current, series, batch)
                current.lease_expires_at = timezone.now() + LEASE
                current.save()
    with transaction.atomic():
        if current := _active(job.pk, token, Status.WRITING):
            if _production_saved(current):
                current.progress["sensor_readings"] = sum(len(s.readings) for s in sensors)
                finish(current, Status.SUCCEEDED, timezone.now())
            else:
                finish(current, Status.STOPPED, timezone.now(), Reason.REVISIONS_CHANGED)


def _production_saved(job: ProductionImportJob) -> bool:
    return bool(job.progress["days_done"] == job.progress["days_total"])


def deliver_production_import(job_id: int, *, admit_background: Admit, mark_served: Served) -> None:
    started = monotonic()
    token = claim_unless_contended(
        "production_import", job_id, lambda: claim_import(job_id, admit_background, mark_served)
    )
    if not token:
        return
    job = (
        ProductionImportJob.objects.select_related("plant__region", "configuration")
        .filter(pk=job_id, lease_token=token)
        .first()
    )
    if not job:
        return
    try:
        result = _analyse(job)
        if job.status == Status.ANALYSING:
            _publish(job, token, result)
        else:
            _write(job, token, result, admit_background, started)
    except FileRefused as error:
        with transaction.atomic():
            if current := _active(job_id, token, job.status):
                review: Review = {"refusal_code": error.code}
                if error.mixed_days:
                    review["mixed_days"] = named_days(error.mixed_days)
                current.review = review
                finish(current, Status.REFUSED, timezone.now(), Reason.FILE_REFUSED)
