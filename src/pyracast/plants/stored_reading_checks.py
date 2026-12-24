from collections import Counter, defaultdict
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from zoneinfo import ZoneInfo

from django.db import transaction
from django.utils import timezone

from pyracast.accounts.authorization import Platform, platform_actor
from pyracast.plants.capacity import in_force, plant_capacity
from pyracast.plants.events import record_plant_event
from pyracast.plants.intervals import SUPPORTED_INTERVAL_MINUTES
from pyracast.plants.models import (
    ObservationQuality,
    PlantConfiguration,
    PlantEventAction,
    ProductionObservation,
)
from pyracast.plants.production_changes import (
    PRODUCTION_BATCH_LIMIT,
    AuditContext,
    ProductionChange,
    _audit,
    _commit,
    lock_production_configuration,
    prepare_production_changes,
)
from pyracast.plants.reading_checks import (
    Fault,
    day_conditions,
    held_by_logger,
    judge_readings,
)
from pyracast.plants.stop_checks import readings_arrived

MOST_BATCH_DAYS = 31


@dataclass(frozen=True, slots=True)
class StoredReading:
    observation: ProductionObservation
    day: date

    @property
    def starts_at(self) -> datetime:
        return self.observation.starts_at

    @property
    def ends_at(self) -> datetime:
        return self.observation.ends_at

    @property
    def energy_mwh(self) -> Decimal:
        return self.observation.energy_mwh

    @property
    def quality(self) -> str:
        return self.observation.quality


type FaultyReading = tuple[StoredReading, Fault]


def faulty_uploads(configuration: PlantConfiguration) -> list[FaultyReading]:
    """Uploaded valid readings of the current code run that the import would mark invalid today.

    Entered values are read as neighbours but never judged: a person decided on them.
    """
    zone = ZoneInfo(configuration.timezone)
    _, capacities = plant_capacity(configuration.plant)
    stored: dict[date, list[StoredReading]] = defaultdict(list)
    for row in (
        ProductionObservation.objects.filter(
            plant=configuration.plant_id,
            measurement_basis=configuration.measurement_basis,
            code_run=configuration.code_run,
            is_current=True,
            is_reverted=False,
        )
        .select_related("production_import")
        .order_by("starts_at")
    ):
        day = row.starts_at.astimezone(zone).date()
        stored[day].append(StoredReading(row, day))
    dated = {day: capacity for day in stored if (capacity := in_force(capacities, day)) is not None}
    days = {day: stored[day] for day in dated}
    conditions = day_conditions(
        configuration,
        dated,
        configuration.timezone,
        configuration.latitude,
        configuration.longitude,
    )
    faults = judge_readings(days, conditions, held_by_logger(days, conditions)).faults
    return [
        (row, faults[row.starts_at])
        for rows in days.values()
        for row in rows
        if row.starts_at in faults and row.observation.production_import_id is not None
    ]


def _batches(rows: list[StoredReading]) -> Iterator[list[StoredReading]]:
    batch: list[StoredReading] = []
    for row in rows:
        if batch and (
            len(batch) == PRODUCTION_BATCH_LIMIT or (row.day - batch[0].day).days >= MOST_BATCH_DAYS
        ):
            yield batch
            batch = []
        batch.append(row)
    yield batch


@transaction.atomic
def mark_faulty_uploads(access: Platform, approved: PlantConfiguration) -> list[FaultyReading]:
    actor = platform_actor(access)
    plant = approved.plant
    configuration = lock_production_configuration(
        plant.region.tenant_id, plant.region_id, plant.pk, approved.pk
    )
    faulty = faulty_uploads(configuration)
    uploads = defaultdict(list)
    for row, _ in faulty:
        uploads[row.observation.production_import].append(row)
    for upload, rows in uploads.items():
        for batch in _batches(rows):
            writes = prepare_production_changes(
                configuration,
                "MWh",
                [
                    ProductionChange(
                        row.starts_at,
                        row.ends_at,
                        row.observation.pk,
                        "set",
                        row.energy_mwh,
                        ObservationQuality.INVALID,
                        row.observation.source,
                    )
                    for row in batch
                ],
                allowed_intervals=SUPPORTED_INTERVAL_MINUTES,
                check_coverage=False,
            )
            saved = _commit(actor, configuration, writes, production_import=upload)
            record_plant_event(
                PlantEventAction.PRODUCTION_CHANGED,
                plant_id=plant.pk,
                actor=actor,
                details=_audit(
                    AuditContext("reading_check"), configuration.pk, list(saved.values()), 0
                ),
            )
    if faulty:
        readings_arrived(plant.pk, faulty[0][0].starts_at, timezone.now())
    return faulty


def fault_days(faulty: list[FaultyReading]) -> dict[Fault, Counter[date]]:
    found: dict[Fault, Counter[date]] = defaultdict(Counter)
    for row, fault in faulty:
        found[fault][row.day] += 1
    return found
