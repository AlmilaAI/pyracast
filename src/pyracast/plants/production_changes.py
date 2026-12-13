import re
from bisect import bisect_left, bisect_right
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from itertools import pairwise
from math import isfinite
from typing import Any, Literal, TypedDict, cast
from uuid import UUID
from zoneinfo import ZoneInfo

from django.contrib.auth.models import User
from django.core.exceptions import ValidationError
from django.db import transaction
from django.utils import timezone
from django.utils.translation import gettext, gettext_lazy

from pyracast.accounts.authorization import WorkspaceAccess, authorize, authorize_change
from pyracast.accounts.models import WorkspaceRole
from pyracast.db import read_snapshot
from pyracast.errors import UNEXPECTED, ConflictError, DomainError, ErrorCode
from pyracast.plants.availability import interval_is_covered, reference_intervals
from pyracast.plants.capacity import capacity_rows, current_capacity, in_force, local_day
from pyracast.plants.events import record_plant_event
from pyracast.plants.forecasting import power_ceiling_mw
from pyracast.plants.measurements import (
    Measurement,
    combine_with_incidents,
    revert_outcome,
    select_measurements,
    select_provider_measurements,
)
from pyracast.plants.models import (
    ObservationQuality,
    Plant,
    PlantConfiguration,
    PlantEventAction,
    ProductionImport,
    ProductionObservation,
)
from pyracast.plants.numerics import PowerInterval
from pyracast.plants.observations import (
    boundary_overlap_filter,
    manual_observation_scope,
    observation_heads,
    run_values,
)
from pyracast.plants.operations import configuration_is_current
from pyracast.plants.preparation import request_preparation
from pyracast.regions.models import Region

PRODUCTION_BATCH_LIMIT = 2000
ROW_TIME_INVALID = gettext_lazy("Row %(row)s: the date or time is not valid.")
OVERLAPPING = gettext_lazy(
    "Some values overlap in time with each other or with saved values. "
    "Enter one value per interval."
)
DETAILS_CHANGED = gettext_lazy(
    "The plant's technical details changed after these values were entered, "
    "so they cannot be saved."
)
# Mean power above this multiple of the plant's power ceiling is implausible; the margin admits
# cold, clear over-irradiance.
PLAUSIBLE_CAPACITY_FACTOR = 1.25

type ProductionUnit = Literal["MWh", "kWh"]
type ProductionAction = Literal["set", "revert"]
type ProductionOrigin = Literal["editor", "csv_import", "change_request"]


@dataclass(frozen=True)
class ObservationInput:
    starts_at: datetime
    ends_at: datetime
    energy: float
    quality: str = ObservationQuality.VALID
    source: str = "operator"


class ObservationImportResult(TypedDict):
    created: int
    existing: int
    count: int
    ids: list[int]


@dataclass(frozen=True)
class ProductionChange:
    starts_at: datetime
    ends_at: datetime
    expected_revision_id: int | None
    action: ProductionAction
    energy: float = 0
    quality: str = ObservationQuality.VALID
    source: str = "operator"
    expected_revert_token: str | None = None


@dataclass(frozen=True)
class PreparedChange:
    starts_at: datetime
    ends_at: datetime
    energy_mwh: float
    quality: str
    source: str
    reverted: bool
    previous: ProductionObservation | None
    replayed: bool = False

    @property
    def unchanged(self) -> bool:
        previous = self.previous
        return (
            not self.replayed
            and previous is not None
            and (previous.energy_mwh, previous.quality, previous.source, previous.is_reverted)
            == (self.energy_mwh, self.quality, self.source, self.reverted)
        )

    @property
    def writes(self) -> bool:
        return not self.replayed and not self.unchanged


@dataclass(frozen=True)
class AuditContext:
    origin: ProductionOrigin = "editor"
    file_name: str = ""
    file_sha256: str = ""
    import_key: UUID | None = None


@dataclass(frozen=True)
class ProductionImportMetadata:
    import_key: UUID
    file_sha256: str
    file_name: str
    unit: str


_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")


def validate_batch(unit: str, count: int) -> None:
    if unit not in {"MWh", "kWh"}:
        raise ValidationError(UNEXPECTED)
    if not 1 <= count <= PRODUCTION_BATCH_LIMIT:
        raise ValidationError(gettext("Save 1 to 2,000 values at a time."))


def normalize_observation(
    observation: ObservationInput, unit: str, zone: ZoneInfo, now: datetime
) -> tuple[datetime, datetime, float, str, str]:
    start, end = observation.starts_at, observation.ends_at
    if start.utcoffset() is None or end.utcoffset() is None:
        raise ValidationError(UNEXPECTED)
    start, end = start.astimezone(UTC), end.astimezone(UTC)
    if end - start not in {timedelta(minutes=30), timedelta(minutes=60)} or end > now:
        raise ValidationError(
            gettext("Enter values only for half hours or hours that have already ended.")
        )
    local = start.astimezone(zone)
    for stamp in (local, end.astimezone(zone)):
        if stamp.minute not in (0, 30) or stamp.second or stamp.microsecond:
            raise ValidationError(
                gettext("Start and end each value on the hour or half hour in plant time.")
            )
    midnight = datetime.combine(local.date() + timedelta(days=1), datetime.min.time(), zone)
    if end > midnight.astimezone(UTC):
        raise ValidationError(gettext("A value cannot run past midnight in plant time."))
    value = observation.energy
    if isinstance(value, bool) or not isfinite(value) or value < 0:
        raise ValidationError(gettext("Enter zero or a positive number."))
    if observation.quality not in ObservationQuality.values:
        raise ValidationError(UNEXPECTED)
    source = observation.source.strip()
    if not source or len(source) > 200:
        raise ValidationError(UNEXPECTED)
    if unit == "kWh":
        # Shift the decimal text, not the binary value, so 1234.56 kWh is stored as 1.23456 MWh.
        value = float(Decimal(repr(value)).scaleb(-3))
    return start, end, value, observation.quality, source


def lock_production_configuration(
    tenant_id: int, region_id: int, plant_id: int, configuration_id: int, *, lock: bool = True
) -> PlantConfiguration:
    regions = Region.objects.active()
    plants = Plant.objects.all()
    if lock:
        regions = regions.select_for_update()
        plants = plants.select_for_update()
    region = regions.get(pk=region_id, tenant_id=tenant_id)
    plant = plants.get(pk=plant_id, region=region)
    submitted = PlantConfiguration.objects.get(pk=configuration_id, plant=plant)
    current = (
        submitted if plant.current_configuration_id == submitted.pk else plant.current_configuration
    )
    if (
        current is None
        or not configuration_is_current(current)
        or (submitted.measurement_basis, submitted.code_run)
        != (current.measurement_basis, current.code_run)
    ):
        raise ValidationError(DETAILS_CHANGED)
    return current


def _replays(
    change: ProductionChange,
    head: ProductionObservation | None,
    configuration: PlantConfiguration,
    values: tuple[float, str, str],
) -> bool:
    if (
        head is None
        or head.supersedes_id != change.expected_revision_id
        or (head.measurement_basis, head.code_run)
        != (configuration.measurement_basis, configuration.code_run)
    ):
        return False
    if change.action == "revert":
        return head.is_reverted
    return not head.is_reverted and (head.energy_mwh, head.quality, head.source) == values


def prepare_production_changes(
    configuration: PlantConfiguration,
    unit: str,
    changes: list[ProductionChange],
    *,
    capture_revisions: bool = False,
    allow_replay: bool = True,
) -> list[PreparedChange]:
    """Validate a batch against the current heads. When `allow_replay` holds, a change whose
    token was already superseded by the identical value it asks for is a replay of an applied
    change, not a conflict; a batch is replayed whole or not at all."""
    validate_batch(unit, len(changes))
    if any(change.action not in {"set", "revert"} for change in changes):
        raise ValidationError(UNEXPECTED)
    now, zone = timezone.now(), ZoneInfo(configuration.timezone)
    normalized = [
        normalize_observation(
            ObservationInput(
                change.starts_at, change.ends_at, change.energy, change.quality, change.source
            ),
            unit,
            zone,
            now,
        )
        for change in changes
    ]
    spans = sorted((row[0], row[1]) for row in normalized)
    first = spans[0][0].astimezone(zone).date()
    last = (max(end for _, end in spans) - timedelta(microseconds=1)).astimezone(zone).date()
    if (last - first).days >= 31:
        raise ValidationError(gettext("Save values for at most 31 days at a time."))
    if any(following[0] < previous[1] for previous, following in pairwise(spans)):
        raise ValidationError(OVERLAPPING)
    heads = list(
        ProductionObservation.objects.filter(
            plant_id=configuration.plant_id,
            measurement_basis=configuration.measurement_basis,
            code_run=configuration.code_run,
            is_current=True,
            starts_at__lt=max(end for _, end in spans),
            ends_at__gt=spans[0][0],
        ).order_by("starts_at")
    )
    indexed = {(row.starts_at, row.ends_at): row for row in heads}
    live = [row for row in heads if not row.is_reverted]
    live_starts, live_ends = [row.starts_at for row in live], [row.ends_at for row in live]
    result: list[PreparedChange] = []
    for change, (start, end, value, quality, source) in zip(changes, normalized, strict=True):
        previous = indexed.get((start, end))
        replayed = False
        if not capture_revisions and (previous.pk if previous else None) != (
            change.expected_revision_id
        ):
            if not allow_replay or not _replays(
                change, previous, configuration, (value, quality, source)
            ):
                raise ConflictError(ErrorCode.PRODUCTION_REVISION_CHANGED)
            replayed = True
        if change.action == "revert" and (
            previous is None or (not allow_replay and previous.is_reverted)
        ):
            raise ValidationError(gettext("There is no entered value to remove."))
        overlapping = live[bisect_right(live_ends, start) : bisect_left(live_starts, end)]
        if any(row is not previous for row in overlapping):
            raise ValidationError(OVERLAPPING)
        if change.action == "revert" and previous is not None:
            value, quality, source = previous.energy_mwh, previous.quality, previous.source
        result.append(
            PreparedChange(
                start, end, value, quality, source, change.action == "revert", previous, replayed
            )
        )
    if any(row.replayed for row in result) and any(row.writes for row in result):
        raise ConflictError(ErrorCode.PRODUCTION_REVISION_CHANGED)
    return result


def capacity_warnings(
    configuration: PlantConfiguration, rows: list[PreparedChange]
) -> list[dict[str, Any]]:
    installed = capacity_rows(current_capacity(configuration.plant_id))
    warnings = []
    for row in rows:
        if row.reverted:
            continue
        capacity = in_force(installed, local_day(row.starts_at, configuration.timezone))
        if capacity is None:
            continue
        hours = (row.ends_at - row.starts_at) / timedelta(hours=1)
        if row.energy_mwh / hours > PLAUSIBLE_CAPACITY_FACTOR * power_ceiling_mw(
            configuration, capacity
        ):
            warnings.append(
                {
                    "code": "energy_exceeds_capacity",
                    "starts_at": row.starts_at,
                    "ends_at": row.ends_at,
                }
            )
    return warnings


def _interval_minutes(spans: list[tuple[datetime, datetime]]) -> int | None:
    durations = {int((end - start).total_seconds() // 60) for start, end in spans}
    return next(iter(durations)) if len(durations) == 1 else None


def _validate_import_metadata(
    metadata: ProductionImportMetadata, unit: str
) -> ProductionImportMetadata:
    file_name = metadata.file_name.strip()
    if (
        not file_name
        or len(file_name) > 255
        or not _SHA256_RE.fullmatch(metadata.file_sha256)
        or metadata.unit != unit
    ):
        raise ValidationError(UNEXPECTED)
    return ProductionImportMetadata(metadata.import_key, metadata.file_sha256, file_name, unit)


def _validate_audit(audit: AuditContext, unit: str) -> ProductionImportMetadata | None:
    if audit.origin == "csv_import":
        if audit.import_key is None:
            raise ValidationError(UNEXPECTED)
        return _validate_import_metadata(
            ProductionImportMetadata(audit.import_key, audit.file_sha256, audit.file_name, unit),
            unit,
        )
    if audit.import_key is not None:
        raise ValidationError(UNEXPECTED)
    return None


def _resolve_production_import(
    plant: Plant,
    actor: User,
    measurement_basis: str,
    metadata: ProductionImportMetadata,
    interval_minutes: int | None,
) -> ProductionImport:
    existing = ProductionImport.objects.filter(plant=plant, import_key=metadata.import_key).first()
    if existing is not None:
        if (
            existing.file_sha256 != metadata.file_sha256
            or existing.file_name != metadata.file_name
            or existing.unit != metadata.unit
            or existing.measurement_basis != measurement_basis
            or existing.imported_by_id != actor.pk
            or (
                existing.interval_minutes is not None
                and existing.interval_minutes != interval_minutes
            )
        ):
            raise ConflictError(ErrorCode.PRODUCTION_REVISION_CHANGED)
        return existing
    return ProductionImport.objects.create(
        plant=plant,
        import_key=metadata.import_key,
        file_sha256=metadata.file_sha256,
        file_name=metadata.file_name,
        unit=metadata.unit,
        interval_minutes=interval_minutes,
        measurement_basis=measurement_basis,
        imported_by=actor,
    )


def _commit(
    actor: User,
    configuration: PlantConfiguration,
    writes: list[PreparedChange],
    *,
    production_import: ProductionImport | None = None,
) -> dict[tuple[datetime, datetime], int]:
    retired = [row.previous.pk for row in writes if row.previous is not None]
    if retired:
        ProductionObservation.objects.filter(pk__in=retired).update(is_current=False)
    saved = ProductionObservation.objects.bulk_create(
        ProductionObservation(
            plant_id=configuration.plant_id,
            configuration=configuration,
            measurement_basis=configuration.measurement_basis,
            code_run=configuration.code_run,
            production_import=production_import,
            starts_at=row.starts_at,
            ends_at=row.ends_at,
            energy_mwh=row.energy_mwh,
            quality=row.quality,
            source=row.source,
            recorded_by=actor,
            supersedes=row.previous,
            is_reverted=row.reverted,
        )
        for row in writes
    )
    return {(row.starts_at, row.ends_at): row.pk for row in saved}


def _audit(
    audit: AuditContext,
    configuration_id: int,
    created_ids: list[int],
    unchanged: int,
) -> dict[str, object]:
    return {
        "origin": audit.origin,
        "configuration_id": configuration_id,
        "created_ids": created_ids,
        "unchanged": unchanged,
        "file_name": audit.file_name or None,
        "file_sha256": audit.file_sha256 or None,
    }


def batch_revert_outcomes(
    configuration: PlantConfiguration,
    prepared: list[PreparedChange],
) -> dict[tuple[datetime, datetime], dict[str, Any]]:
    """Post-undo outcome for every writing revert under the whole submitted batch."""
    reverts = [row for row in prepared if row.reverted and row.writes]
    if not reverts:
        return {}
    now = timezone.now()
    start, end = _hour_span(prepared)
    manual_after = effective_manual_after_changes(configuration, start, end, now, prepared)
    providers = select_provider_measurements(configuration, start, end, now)[0]
    effective_after = combine_with_incidents(
        configuration, start, end, now, manual_after, providers
    )
    return {
        (row.starts_at, row.ends_at): revert_outcome(
            [
                value
                for value in effective_after
                if value.starts_at < row.ends_at and value.ends_at > row.starts_at
            ]
        )
        for row in reverts
    }


def verify_revert_outcomes(
    configuration: PlantConfiguration,
    prepared: list[PreparedChange],
    changes: list[ProductionChange],
) -> None:
    """Confirm each writing revert matches the current post-undo outcome for the submitted batch."""
    outcomes = batch_revert_outcomes(configuration, prepared)
    for change, row in zip(changes, prepared, strict=True):
        if not (row.reverted and row.writes):
            continue
        if change.expected_revert_token is None:
            raise ValidationError(UNEXPECTED)
        if change.expected_revert_token != outcomes[(row.starts_at, row.ends_at)]["token"]:
            raise ConflictError(ErrorCode.PRODUCTION_REVISION_CHANGED)


def preview_production_changes(
    access: WorkspaceAccess,
    tenant_id: int,
    region_id: int,
    plant_id: int,
    *,
    configuration_id: int,
    unit: str,
    changes: list[ProductionChange],
) -> dict[str, Any]:
    """Read-only batch preview: computes post-undo outcomes and tokens for the whole batch."""
    with read_snapshot():
        authorize(access, tenant_id)
        configuration = lock_production_configuration(
            tenant_id, region_id, plant_id, configuration_id, lock=False
        )
        prepared = prepare_production_changes(configuration, unit, changes, allow_replay=False)
        outcomes = batch_revert_outcomes(configuration, prepared)
        return {
            "changes": [
                {
                    "starts_at": row.starts_at,
                    "ends_at": row.ends_at,
                    "revert_effective": outcomes[(row.starts_at, row.ends_at)]
                    if row.reverted
                    else None,
                }
                for row in prepared
            ]
        }


def change_production(
    access: WorkspaceAccess,
    tenant_id: int,
    region_id: int,
    plant_id: int,
    *,
    configuration_id: int,
    unit: str,
    changes: list[ProductionChange],
    audit: AuditContext | None = None,
    confirm_implausible: bool = False,
) -> ObservationImportResult:
    """Apply a batch atomically. A replayed batch answers with the body of its first application
    and changes nothing; values above the plant's capacity need `confirm_implausible`."""
    with transaction.atomic():
        actor = authorize_change(access, tenant_id, role=WorkspaceRole.ADMIN).user
        effective_audit = audit or AuditContext()
        import_metadata = _validate_audit(effective_audit, unit)
        configuration = lock_production_configuration(
            tenant_id, region_id, plant_id, configuration_id
        )
        prepared = prepare_production_changes(configuration, unit, changes)
        verify_revert_outcomes(configuration, prepared, changes)
        writes = [row for row in prepared if row.writes]
        if not confirm_implausible and capacity_warnings(configuration, writes):
            raise DomainError(ErrorCode.PRODUCTION_IMPLAUSIBLE, field="changes")
        batch = (
            _resolve_production_import(
                configuration.plant,
                actor,
                configuration.measurement_basis,
                import_metadata,
                _interval_minutes([(row.starts_at, row.ends_at) for row in writes]),
            )
            if writes and import_metadata is not None
            else None
        )
        saved = _commit(actor, configuration, writes, production_import=batch)
        ids = [
            saved[(row.starts_at, row.ends_at)]
            if row.writes
            else cast(ProductionObservation, row.previous).pk
            for row in prepared
        ]
        unchanged = sum(row.unchanged for row in prepared)
        if writes:
            record_plant_event(
                plant_id=plant_id,
                actor=actor,
                action=PlantEventAction.PRODUCTION_CHANGED,
                details=_audit(effective_audit, configuration.pk, list(saved.values()), unchanged),
            )
            request_preparation([plant_id])
        return {
            "created": len(prepared) - unchanged,
            "existing": unchanged,
            "count": len(ids),
            "ids": ids,
        }


def _hour_span(rows: list[PreparedChange]) -> tuple[datetime, datetime]:
    start = min(row.starts_at for row in rows).replace(minute=0, second=0, microsecond=0)
    last = max(row.ends_at for row in rows)
    end = last.replace(minute=0, second=0, microsecond=0)
    return start, end + timedelta(hours=1) if end < last else end


def effective_manual_after_changes(
    configuration: PlantConfiguration,
    start: datetime,
    end: datetime,
    now: datetime,
    prepared: list[PreparedChange],
) -> list[ProductionObservation]:
    replaced = {row.previous.pk for row in prepared if row.previous is not None}
    heads = observation_heads(cutoff=now)
    existing = [
        row
        for row in heads.filter(
            manual_observation_scope(
                configuration.plant_id, configuration.measurement_basis, configuration.code_run
            ),
            is_reverted=False,
            starts_at__lt=end,
            ends_at__gt=start,
            ends_at__lte=now,
        )
        if row.pk not in replaced
    ]
    boundary_active: list[ProductionObservation] = []
    if configuration.code_run > 0:
        bounds = boundary_overlap_filter([row for row in existing if row.code_run == 0], start, end)
        if bounds is not None:
            boundary_active = list(
                heads.filter(
                    bounds,
                    plant_id=configuration.plant_id,
                    measurement_basis=configuration.measurement_basis,
                    code_run=configuration.code_run,
                    is_reverted=False,
                    ends_at__lte=now,
                )
            )
    pending = [
        ProductionObservation(
            measurement_basis=configuration.measurement_basis,
            code_run=configuration.code_run,
            starts_at=row.starts_at,
            ends_at=row.ends_at,
            energy_mwh=row.energy_mwh,
            quality=row.quality,
            source=row.source,
            is_reverted=False,
            created_at=now,
        )
        for row in prepared
        if not row.reverted
    ]
    effective = run_values([*existing, *boundary_active, *pending], configuration.code_run)
    return [row for row in effective if row.starts_at < end and row.ends_at > start]


def production_change_warnings(
    configuration: PlantConfiguration,
    prepared: list[PreparedChange],
    *,
    providers: list[Measurement] | None = None,
    manual: list[ProductionObservation] | None = None,
) -> list[dict[str, Any]]:
    now = timezone.now()
    start, end = _hour_span(prepared)
    provider_rows = (
        providers
        if providers is not None
        else select_provider_measurements(configuration, start, end, now)[0]
    )
    effective = (
        manual
        if manual is not None
        else effective_manual_after_changes(configuration, start, end, now, prepared)
    )
    manual_spans = sorted((row.starts_at, row.ends_at) for row in effective)
    changed = sorted((row.starts_at, row.ends_at) for row in prepared)
    return [
        {"code": "provider_hour_incomplete", "starts_at": row.starts_at, "ends_at": row.ends_at}
        for row in provider_rows
        if _overlaps(changed, row.starts_at, row.ends_at)
        and _overlaps(manual_spans, row.starts_at, row.ends_at)
        and not _covers(manual_spans, row.starts_at, row.ends_at)
    ]


def _overlaps(spans: list[tuple[datetime, datetime]], start: datetime, end: datetime) -> bool:
    # `spans` are sorted and disjoint, so only the last one starting before `end` can overlap.
    index = bisect_left(spans, (end,))
    return index > 0 and spans[index - 1][1] > start


def _covers(spans: list[tuple[datetime, datetime]], start: datetime, end: datetime) -> bool:
    cursor = start
    for begin, finish in spans:
        if finish <= cursor:
            continue
        if begin > cursor:
            return False
        cursor = finish
        if cursor >= end:
            return True
    return False


def _repeats_provider_value(
    row: PreparedChange, shown: Measurement | None, original: Measurement | None
) -> bool:
    return (
        shown is not None
        and shown.snapshot is not None
        and original is not None
        and (row.energy_mwh, row.quality) == (original.energy_mwh, original.quality)
    )


def preview_production(
    access: WorkspaceAccess,
    tenant_id: int,
    region_id: int,
    plant_id: int,
    *,
    configuration_id: int,
    unit: str,
    observations: list[ObservationInput],
) -> dict[str, Any]:
    """Read-only: takes no row lock; the commit revalidates every token it returns."""
    with read_snapshot():
        authorize(access, tenant_id, role=WorkspaceRole.ADMIN)
        configuration = lock_production_configuration(
            tenant_id, region_id, plant_id, configuration_id, lock=False
        )
        changes = [
            ProductionChange(
                item.starts_at, item.ends_at, None, "set", item.energy, item.quality, item.source
            )
            for item in observations
        ]
        prepared = prepare_production_changes(configuration, unit, changes, capture_revisions=True)
        start, end = _hour_span(prepared)
        now = timezone.now()
        current = {
            (row.starts_at, row.ends_at): row
            for row in select_measurements(configuration, start, end, now)[0]
        }
        current_values = {key: row.energy_mwh for key, row in current.items()}
        originals = {
            (row.starts_at, row.ends_at): row
            for row in select_provider_measurements(configuration, start, end, now)[0]
        }
        kept = [
            (change, row)
            for change, row in zip(changes, prepared, strict=True)
            if not _repeats_provider_value(
                row,
                current.get((row.starts_at, row.ends_at)),
                originals.get((row.starts_at, row.ends_at)),
            )
        ]
        if not kept:
            raise ValidationError(gettext("This file changes no value."))
        rows = [row for _, row in kept]
        return {
            "changes": [
                {
                    "starts_at": change.starts_at,
                    "ends_at": change.ends_at,
                    "expected_revision_id": row.previous.pk if row.previous else None,
                    "action": change.action,
                    "energy": change.energy,
                    "quality": change.quality,
                    "source": change.source,
                }
                for change, row in kept
            ],
            "preview": [
                {
                    "starts_at": row.starts_at,
                    "ends_at": row.ends_at,
                    "current_energy_mwh": current_values.get((row.starts_at, row.ends_at)),
                    "new_energy_mwh": row.energy_mwh,
                    "corrected": row.previous is not None and not row.previous.is_reverted,
                }
                for row in rows
            ],
            "warnings": production_change_warnings(configuration, rows)
            + capacity_warnings(configuration, rows),
        }


def import_observations(
    access: WorkspaceAccess,
    tenant_id: int,
    region_id: int,
    plant_id: int,
    *,
    configuration_id: int,
    unit: str,
    observations: list[ObservationInput],
    import_metadata: ProductionImportMetadata | None = None,
) -> ObservationImportResult:
    validate_batch(unit, len(observations))
    validated_metadata = (
        _validate_import_metadata(import_metadata, unit) if import_metadata is not None else None
    )
    with transaction.atomic():
        actor = authorize_change(access, tenant_id, role=WorkspaceRole.ADMIN).user
        configuration = lock_production_configuration(
            tenant_id, region_id, plant_id, configuration_id
        )
        plant = configuration.plant
        now, zone = timezone.now(), ZoneInfo(configuration.timezone)
        references: dict[date, tuple[PowerInterval, ...]] = {}
        to_create: list[tuple[datetime, datetime, float, str, str]] = []
        slots: list[tuple[Literal["existing", "new"], int]] = []
        for item in observations:
            start, end, value, quality, source = normalize_observation(item, unit, zone, now)
            overlap = (
                ProductionObservation.objects.filter(
                    plant=plant,
                    measurement_basis=configuration.measurement_basis,
                    code_run=configuration.code_run,
                    starts_at__lt=end,
                    ends_at__gt=start,
                    is_current=True,
                )
                .order_by("is_reverted", "pk")
                .first()
            )
            if overlap is not None:
                if (
                    overlap.starts_at != start
                    or overlap.ends_at != end
                    or overlap.energy_mwh != value
                    or overlap.quality != quality
                    or overlap.source != source
                    or overlap.is_reverted
                ):
                    raise ValidationError(OVERLAPPING)
                slots.append(("existing", overlap.pk))
                continue
            batch_match: int | None = None
            for index, pending in enumerate(to_create):
                if pending[0] < end and pending[1] > start:
                    if pending != (start, end, value, quality, source):
                        raise ValidationError(OVERLAPPING)
                    batch_match = index
                    break
            if batch_match is not None:
                slots.append(("new", batch_match))
                continue
            day = start.astimezone(zone).date()
            if day not in references:
                references[day] = reference_intervals(configuration, day, now)
            if not interval_is_covered(references[day], start, end):
                raise DomainError(ErrorCode.ESTIMATED_ACTUALS_UNAVAILABLE)
            slots.append(("new", len(to_create)))
            to_create.append((start, end, value, quality, source))
        created_rows: list[ProductionObservation] = []
        if to_create:
            batch = (
                _resolve_production_import(
                    plant,
                    actor,
                    configuration.measurement_basis,
                    validated_metadata,
                    _interval_minutes([(row[0], row[1]) for row in to_create]),
                )
                if validated_metadata is not None
                else None
            )
            created_rows = ProductionObservation.objects.bulk_create(
                ProductionObservation(
                    plant=plant,
                    configuration=configuration,
                    measurement_basis=configuration.measurement_basis,
                    code_run=configuration.code_run,
                    production_import=batch,
                    starts_at=start,
                    ends_at=end,
                    energy_mwh=value,
                    quality=quality,
                    source=source,
                    recorded_by=actor,
                )
                for start, end, value, quality, source in to_create
            )
        ids = [created_rows[index].pk if kind == "new" else index for kind, index in slots]
        created = len(created_rows)
        if created:
            record_plant_event(
                plant_id=plant.pk,
                actor=actor,
                action=PlantEventAction.OBSERVATIONS_IMPORTED,
                details={"configuration_id": configuration.pk, "created": created, "ids": ids},
            )
            request_preparation([plant.pk])
        return {"created": created, "existing": len(ids) - created, "count": len(ids), "ids": ids}
