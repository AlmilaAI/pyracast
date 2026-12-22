from bisect import bisect_left, bisect_right
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from itertools import pairwise
from typing import Any, Literal, TypedDict, cast
from uuid import UUID
from zoneinfo import ZoneInfo

from django.contrib.auth.models import User
from django.core.exceptions import ValidationError
from django.db import transaction
from django.utils import timezone
from django.utils.translation import gettext, gettext_lazy, ngettext

from pyracast.accounts.authorization import WorkspaceAccess, authorize, authorize_change
from pyracast.accounts.models import WorkspaceRole
from pyracast.db import read_snapshot
from pyracast.energy import (
    ENERGY_MAX_MWH,
    ZERO_ENERGY_MWH,
    EnergyInputUnit,
    interval_energy_to_mwh,
    quantize_energy_mwh,
)
from pyracast.errors import UNEXPECTED, ConflictError, DomainError, ErrorCode
from pyracast.plants.capacity import capacity_rows, current_capacity, in_force, local_day
from pyracast.plants.display_units import DisplayUnits, plant_display_units
from pyracast.plants.events import record_plant_event
from pyracast.plants.forecasting import power_ceiling_mw
from pyracast.plants.intervals import (
    EDITABLE_INTERVAL_MINUTES,
    Interval,
    sum_tiled_energy,
    tile_exact,
    validate_interval_bounds,
)
from pyracast.plants.measurements import (
    Measurement,
    combine_with_incidents,
    revert_outcome,
    select_production_measurements,
    select_provider_measurements,
    unbound_observation_floor,
)
from pyracast.plants.models import (
    ObservationQuality,
    Plant,
    PlantConfiguration,
    PlantEventAction,
    ProductionImport,
    ProductionObservation,
)
from pyracast.plants.observations import (
    boundary_overlap_filter,
    manual_observation_scope,
    observation_heads,
    run_values,
)
from pyracast.plants.operations import configuration_is_current
from pyracast.plants.preparation import readings_changed
from pyracast.regions.models import Region

PRODUCTION_BATCH_LIMIT = 2000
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
type ProductionOrigin = Literal["editor", "change_request", "reading_check"]


@dataclass(frozen=True)
class ObservationInput:
    starts_at: datetime
    ends_at: datetime
    energy: Decimal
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
    energy: Decimal = ZERO_ENERGY_MWH
    quality: str = ObservationQuality.VALID
    source: str = "operator"
    expected_revert_token: str | None = None


@dataclass(frozen=True)
class PreparedChange:
    starts_at: datetime
    ends_at: datetime
    energy_mwh: Decimal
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


@dataclass(frozen=True)
class ProductionImportMetadata:
    import_key: UUID
    file_sha256: str
    file_name: str
    unit: str


def validate_batch(unit: str, count: int) -> None:
    if unit not in {"MWh", "kWh"}:
        raise ValidationError(UNEXPECTED)
    if not 1 <= count <= PRODUCTION_BATCH_LIMIT:
        raise ValidationError(gettext("Save 1 to 2,000 values at a time."))


def canonical_energy_mwh(value: Decimal, unit: str) -> tuple[Decimal, Decimal]:
    if unit not in {"MWh", "kWh"}:
        raise ValidationError(UNEXPECTED)
    if not isinstance(value, Decimal) or not value.is_finite() or value < 0:
        raise ValidationError(gettext("Enter zero or a positive number."))
    try:
        raw_mwh = interval_energy_to_mwh(value, cast(EnergyInputUnit, unit))
        quantized_mwh = quantize_energy_mwh(raw_mwh)
    except ValueError as exc:
        raise ValidationError(gettext("This value is too large.")) from exc
    return raw_mwh, quantized_mwh


def _normalize_with_raw(
    observation: ObservationInput,
    unit: str,
    zone: ZoneInfo,
    now: datetime,
    *,
    allowed_intervals: tuple[int, ...] = EDITABLE_INTERVAL_MINUTES,
    check_alignment: bool = True,
) -> tuple[datetime, datetime, Decimal, Decimal, str, str]:
    start, end = validate_interval_bounds(
        observation.starts_at,
        observation.ends_at,
        zone,
        now=now,
        allowed_minutes=allowed_intervals,
        check_alignment=check_alignment,
    )
    raw_mwh, quantized_mwh = canonical_energy_mwh(observation.energy, unit)
    if observation.quality not in ObservationQuality.values:
        raise ValidationError(UNEXPECTED)
    source = observation.source.strip()
    if not source or len(source) > 200:
        raise ValidationError(UNEXPECTED)
    return start, end, raw_mwh, quantized_mwh, observation.quality, source


def normalize_observation(
    observation: ObservationInput,
    unit: str,
    zone: ZoneInfo,
    now: datetime,
    *,
    allowed_intervals: tuple[int, ...] = EDITABLE_INTERVAL_MINUTES,
    check_alignment: bool = True,
) -> tuple[datetime, datetime, Decimal, str, str]:
    start, end, _, quantized_mwh, quality, source = _normalize_with_raw(
        observation,
        unit,
        zone,
        now,
        allowed_intervals=allowed_intervals,
        check_alignment=check_alignment,
    )
    return start, end, quantized_mwh, quality, source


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
    values: tuple[Decimal, str, str],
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


def _step_error(hourly_units: DisplayUnits) -> str:
    if hourly_units.hourly_decimals == 0:
        return gettext("Enter a whole number.")
    return ngettext(
        "Enter up to %(decimals)d decimal place.",
        "Enter up to %(decimals)d decimal places.",
        hourly_units.hourly_decimals,
    ) % {"decimals": hourly_units.hourly_decimals}


def _effective_energy_mwh(
    effective: list[Measurement], start: datetime, end: datetime
) -> Decimal | None:
    contained = [row for row in effective if row.starts_at >= start and row.ends_at <= end]
    if tile_exact(contained, start, end) is None or any(
        row.quality == "invalid" for row in contained
    ):
        return None
    total = sum_tiled_energy(row.energy_mwh for row in contained)
    if total >= float(ENERGY_MAX_MWH):
        return None
    return quantize_energy_mwh(Decimal(repr(total)))


def _enforce_hourly_step(
    configuration: PlantConfiguration,
    hourly_units: DisplayUnits,
    pairs: list[tuple[Decimal, PreparedChange]],
    now: datetime,
) -> None:
    needs_effective: list[tuple[Decimal, PreparedChange]] = []
    for raw_mwh, row in pairs:
        if row.replayed or row.reverted or hourly_units.fits_hourly_step(raw_mwh):
            continue
        if row.previous is not None and not row.previous.is_reverted:
            if raw_mwh == row.previous.energy_mwh:
                continue
            raise ValidationError(_step_error(hourly_units))
        needs_effective.append((raw_mwh, row))
    if not needs_effective:
        return
    effective = select_production_measurements(
        configuration.plant,
        configuration,
        min(row.starts_at for _, row in needs_effective),
        max(row.ends_at for _, row in needs_effective),
        now,
    ).selection.effective
    for raw_mwh, row in needs_effective:
        if raw_mwh != _effective_energy_mwh(effective, row.starts_at, row.ends_at):
            raise ValidationError(_step_error(hourly_units))


def prepare_production_changes(
    configuration: PlantConfiguration,
    unit: str,
    changes: list[ProductionChange],
    *,
    allowed_intervals: tuple[int, ...] = EDITABLE_INTERVAL_MINUTES,
    capture_revisions: bool = False,
    allow_replay: bool = True,
    hourly_units: DisplayUnits | None = None,
    check_coverage: bool = True,
) -> list[PreparedChange]:
    """Validate a batch against the current heads. When `allow_replay` holds, a change whose
    token was already superseded by the identical value it asks for is a replay of an applied
    change, not a conflict; a batch is replayed whole or not at all."""
    validate_batch(unit, len(changes))
    if any(change.action not in {"set", "revert"} for change in changes):
        raise ValidationError(UNEXPECTED)
    now, zone = timezone.now(), ZoneInfo(configuration.timezone)
    normalized = [
        _normalize_with_raw(
            ObservationInput(
                change.starts_at, change.ends_at, change.energy, change.quality, change.source
            ),
            unit,
            zone,
            now,
            allowed_intervals=allowed_intervals,
            check_alignment=(change.action == "set"),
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
    step_pairs: list[tuple[Decimal, PreparedChange]] = []
    for change, (start, end, raw_mwh, value, quality, source) in zip(
        changes, normalized, strict=True
    ):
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
        prepared = PreparedChange(
            start, end, value, quality, source, change.action == "revert", previous, replayed
        )
        result.append(prepared)
        step_pairs.append((raw_mwh, prepared))
    if any(row.replayed for row in result) and any(row.writes for row in result):
        raise ConflictError(ErrorCode.PRODUCTION_REVISION_CHANGED)
    if hourly_units is not None:
        _enforce_hourly_step(configuration, hourly_units, step_pairs, now)
    if check_coverage:
        verify_coverage(configuration, result, now=now)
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
        if float(row.energy_mwh) / hours > PLAUSIBLE_CAPACITY_FACTOR * power_ceiling_mw(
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
        "file_name": None,
        "file_sha256": None,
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
    start, end = local_hour_span(prepared, ZoneInfo(configuration.timezone))
    manual_after = effective_manual_after_changes(configuration, start, end, now, prepared)
    prov_start, prov_end = utc_hour_bounds(start, end)
    providers = select_provider_measurements(configuration, prov_start, prov_end, now)[0]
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
        configuration = lock_production_configuration(
            tenant_id, region_id, plant_id, configuration_id
        )
        hourly_units = (
            plant_display_units(configuration.plant) if effective_audit.origin == "editor" else None
        )
        prepared = prepare_production_changes(
            configuration, unit, changes, hourly_units=hourly_units
        )
        verify_revert_outcomes(configuration, prepared, changes)
        writes = [row for row in prepared if row.writes]
        if not confirm_implausible and capacity_warnings(configuration, writes):
            raise DomainError(ErrorCode.PRODUCTION_IMPLAUSIBLE, field="changes")
        saved = _commit(actor, configuration, writes)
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
            readings_changed(plant_id, min(row.starts_at for row in writes))
        return {
            "created": len(prepared) - unchanged,
            "existing": unchanged,
            "count": len(ids),
            "ids": ids,
        }


def local_hour_span(rows: Sequence[Interval], zone: ZoneInfo) -> tuple[datetime, datetime]:
    starts: list[datetime] = []
    ends: list[datetime] = []
    for row in rows:
        local_start = row.starts_at.astimezone(zone)
        h_start = local_start.replace(minute=0, second=0, microsecond=0).astimezone(UTC)
        last_local = (row.ends_at - timedelta(microseconds=1)).astimezone(zone)
        h_end = max(
            last_local.replace(minute=0, second=0, microsecond=0).astimezone(UTC)
            + timedelta(hours=1),
            row.ends_at,
        )
        starts.append(h_start)
        ends.append(h_end)
    return min(starts), max(ends)


def utc_hour_bounds(start: datetime, end: datetime) -> tuple[datetime, datetime]:
    aligned_start = start.astimezone(UTC).replace(minute=0, second=0, microsecond=0)
    end_utc = end.astimezone(UTC)
    floored_end = end_utc.replace(minute=0, second=0, microsecond=0)
    aligned_end = floored_end + timedelta(hours=1) if floored_end < end_utc else floored_end
    return aligned_start, aligned_end


def _merge_spans(spans: Sequence[tuple[datetime, datetime]]) -> list[tuple[datetime, datetime]]:
    merged: list[tuple[datetime, datetime]] = []
    for begin, finish in sorted(spans):
        if merged and begin <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], finish))
        else:
            merged.append((begin, finish))
    return merged


def _coverage_violations(
    touched_spans: Sequence[tuple[datetime, datetime]],
    eligible_run0: Sequence[Interval],
    providers: Sequence[Interval],
    post_active_spans: list[tuple[datetime, datetime]],
    post_manual_spans: list[tuple[datetime, datetime]],
) -> list[tuple[Interval, list[tuple[datetime, datetime]]]]:
    merged_touched = _merge_spans(touched_spans)
    touched_r0 = [r for r in eligible_run0 if _overlaps(merged_touched, r.starts_at, r.ends_at)]
    touched_providers = [
        p
        for p in providers
        if _overlaps(merged_touched, p.starts_at, p.ends_at)
        or any(p.starts_at < r.ends_at and p.ends_at > r.starts_at for r in touched_r0)
    ]
    violations: list[tuple[Interval, list[tuple[datetime, datetime]]]] = []
    for r0 in sorted(touched_r0, key=lambda row: (row.starts_at, row.ends_at)):
        if _overlaps(post_active_spans, r0.starts_at, r0.ends_at) and not _covers(
            post_active_spans, r0.starts_at, r0.ends_at
        ):
            violations.append((r0, post_active_spans))
    for provider in sorted(touched_providers, key=lambda row: (row.starts_at, row.ends_at)):
        if _overlaps(post_manual_spans, provider.starts_at, provider.ends_at) and not _covers(
            post_manual_spans, provider.starts_at, provider.ends_at
        ):
            violations.append((provider, post_manual_spans))
    violations.sort(key=lambda item: (item[0].starts_at, item[0].ends_at))
    return violations


def verify_coverage(
    configuration: PlantConfiguration,
    prepared: list[PreparedChange],
    *,
    now: datetime,
) -> None:
    writing_changes = [row for row in prepared if row.writes]
    if not writing_changes:
        return
    touched_spans = sorted((row.starts_at, row.ends_at) for row in writing_changes)
    merged_touched = _merge_spans(touched_spans)
    local_start, local_end = local_hour_span(writing_changes, ZoneInfo(configuration.timezone))
    floor = (
        unbound_observation_floor(configuration.plant_id, now) if configuration.code_run else None
    )
    eligible_run0: list[ProductionObservation] = []
    if configuration.code_run > 0:
        run0_qs = observation_heads(cutoff=now).filter(
            plant_id=configuration.plant_id,
            measurement_basis=configuration.measurement_basis,
            code_run=0,
            is_reverted=False,
            starts_at__lt=local_end,
            ends_at__gt=local_start,
            ends_at__lte=now,
        )
        if floor is not None:
            run0_qs = run0_qs.filter(starts_at__gte=floor)
        eligible_run0 = list(run0_qs.order_by("starts_at", "pk"))
    touched_r0 = [r for r in eligible_run0 if _overlaps(merged_touched, r.starts_at, r.ends_at)]
    prov_start, prov_end = utc_hour_bounds(
        min((local_start, *(r.starts_at for r in touched_r0))),
        max((local_end, *(r.ends_at for r in touched_r0))),
    )
    providers = select_provider_measurements(configuration, prov_start, prov_end, now)[0]
    touched_providers = [
        p
        for p in providers
        if _overlaps(merged_touched, p.starts_at, p.ends_at)
        or any(p.starts_at < r.ends_at and p.ends_at > r.starts_at for r in touched_r0)
    ]
    if not touched_r0 and not touched_providers:
        return
    eval_start = min(
        (
            prov_start,
            *(p.starts_at for p in touched_providers),
            *(r.starts_at for r in prepared),
        )
    )
    eval_end = max(
        (
            prov_end,
            *(p.ends_at for p in touched_providers),
            *(r.ends_at for r in prepared),
        )
    )
    post_active, proj_run0, post_effective_manual = _project_manual_state(
        configuration, eval_start, eval_end, now, prepared
    )
    post_active_spans = sorted((row.starts_at, row.ends_at) for row in post_active)
    post_manual_spans = sorted((row.starts_at, row.ends_at) for row in post_effective_manual)
    violations = _coverage_violations(
        touched_spans, proj_run0, providers, post_active_spans, post_manual_spans
    )
    if not violations:
        return
    target, spans = violations[0]
    durations = {
        target.ends_at - target.starts_at,
        *(
            finish - begin
            for begin, finish in touched_spans
            if begin < target.ends_at and finish > target.starts_at
        ),
        *(
            finish - begin
            for begin, finish in spans
            if begin < target.ends_at and finish > target.starts_at
        ),
    }
    if timedelta(minutes=15) in durations:
        raise DomainError(
            ErrorCode.PRODUCTION_PARTIAL_HOUR_COVERAGE,
            gettext("Change all four quarters of this hour together."),
            field="changes",
        )
    if timedelta(minutes=30) in durations:
        raise DomainError(
            ErrorCode.PRODUCTION_PARTIAL_HOUR_COVERAGE,
            gettext("Change both halves of this hour together."),
            field="changes",
        )
    raise ValidationError(OVERLAPPING)


def _project_manual_state(
    configuration: PlantConfiguration,
    start: datetime,
    end: datetime,
    now: datetime,
    prepared: list[PreparedChange],
) -> tuple[list[ProductionObservation], list[ProductionObservation], list[ProductionObservation]]:
    floor = unbound_observation_floor(configuration.plant_id, now)
    replaced = {row.previous.pk for row in prepared if row.previous is not None}
    heads = observation_heads(cutoff=now)
    existing = [
        row
        for row in heads.filter(
            manual_observation_scope(
                configuration.plant_id,
                configuration.measurement_basis,
                configuration.code_run,
                unbound_floor=floor,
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
    all_rows = [*existing, *boundary_active, *pending]
    post_active = sorted(
        (row for row in all_rows if row.code_run == configuration.code_run and not row.is_reverted),
        key=lambda row: (row.starts_at, row.pk or 0),
    )
    eligible_run0 = (
        sorted(
            (
                row
                for row in existing
                if row.code_run == 0
                and (floor is None or row.starts_at >= floor)
                and not row.is_reverted
            ),
            key=lambda row: (row.starts_at, row.pk or 0),
        )
        if configuration.code_run > 0
        else []
    )
    post_effective_manual = run_values(all_rows, configuration.code_run, unbound_floor=floor)
    return post_active, eligible_run0, post_effective_manual


def effective_manual_after_changes(
    configuration: PlantConfiguration,
    start: datetime,
    end: datetime,
    now: datetime,
    prepared: list[PreparedChange],
) -> list[ProductionObservation]:
    _, _, post_effective_manual = _project_manual_state(configuration, start, end, now, prepared)
    return [row for row in post_effective_manual if row.starts_at < end and row.ends_at > start]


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
