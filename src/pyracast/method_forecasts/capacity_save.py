from collections.abc import Collection, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import date, datetime
from decimal import Decimal
from math import isfinite
from typing import cast

from django.contrib.auth.models import User
from django.db import transaction
from django.db.models import Max
from django.utils import timezone
from django.utils.formats import date_format
from django.utils.translation import gettext_lazy as _

from pyracast.accounts.acting import ActingRole
from pyracast.accounts.authorization import ActedBy, WorkspaceAccess, authorize_change
from pyracast.accounts.models import WorkspaceRole
from pyracast.errors import DomainError, ErrorCode
from pyracast.incidents.capacity_in_service import check_capacity_change
from pyracast.incidents.operations import live_partial_outages
from pyracast.incidents.stop_decisions import capacity_behind_stops_changed
from pyracast.local_time import local_day_bounds
from pyracast.plants.capacity import (
    POSITIVE_CAPACITY,
    Add,
    CapacityConflictError,
    CapacityStation,
    Correct,
    DeclareLayout,
    Operation,
    Row,
    apply,
    assumed_array_for_mounting,
    capacity_origin,
    capacity_rows,
    check_rows,
    details,
    first_difference,
    in_force,
    local_day,
    reconcile_station_ac,
    record_capacity,
    station_count_is_valid,
    sync_stations,
)
from pyracast.plants.display_units import plant_display_units
from pyracast.plants.events import record_plant_event
from pyracast.plants.forecast_update_wakes import request_forward_forecast_update
from pyracast.plants.layout import simple_assumed_mounting
from pyracast.plants.models import (
    CapacityOrigin,
    MeasurementBasis,
    MountingType,
    Plant,
    PlantCapacity,
    PlantCapacityRow,
    PlantEventAction,
)
from pyracast.plants.operations import (
    EDIT_BLOCK_MESSAGES,
    PlantRevision,
    StaleParametersError,
    lock_plant_for_parameter_edit,
    plant_edit_block,
    save_locked_plant_parameters,
)
from pyracast.plants.parameters import (
    CAPACITY_REFUSED,
    MOUNTING_REQUIRED,
    PlantParameters,
    declaration,
    without_negative_zero,
)
from pyracast.plants.regime import RegimeRow, plant_regime
from pyracast.plants.stop_checks import check_open_losses_again
from pyracast.regions.models import Region

UNSET: object = object()
PLATFORM_MANAGED_LAYOUT = _(
    "This plant's layout is managed on the platform record and cannot be replaced from this form."
)

INVERTER_CAPACITY_REQUIRED = _(
    "Enter the inverter capacity; forecasts of the inverter output need it."
)
OTHER_INVERTER_CAPACITY_UNKNOWN = _(
    "The panel power or export limit from %(date)s is below this inverter capacity. "
    "Write to us so that we can record the inverter capacity of that time."
)
IMPLAUSIBLE_INVERTER_TOTAL = _(
    "Enter the total of all inverters. It cannot be below the export limit or above the panel "
    "capacity. Leave it blank if you do not know it."
)


def _load_capacity(plant: Plant, revision: int | None = None) -> PlantCapacity | None:
    query = PlantCapacity.objects.filter(plant=plant).prefetch_related(
        "rows__arrays", "rows__stations"
    )
    if revision is None:
        return query.latest("revision")
    return query.filter(revision=revision).first()


def _synced_stations(
    existing: tuple[CapacityStation, ...],
    count: int | None,
    inverter_capacity_mw: float | None,
) -> tuple[CapacityStation, ...]:
    if not station_count_is_valid(count):
        return existing
    return sync_stations(existing, count, inverter_capacity_mw)


def _with_corrections_since(row: Row, shown: Row | None, latest: Row) -> Row:
    """An untouched value of the form follows what was corrected after the form was opened. A day
    that has its own row by now is compared with it as the form sent it."""
    if shown is None or latest.first_day == row.first_day:
        return row
    return replace(
        row,
        **{
            name: getattr(latest, name)
            for name in ("dc_capacity_mw", "export_limit_mw", "inverter_station_count")
            if getattr(row, name) == getattr(shown, name)
        },
    )


def _keeping_layout(
    row: Row,
    source: Row,
    stations: tuple[CapacityStation, ...],
    *,
    agreement_power_mw: float | None,
) -> Row:
    """What the capacity form does not show stays as in the source row. An assumed inverter power
    is the agreement power, or a higher grid limit for as long as that limit is recorded."""
    permitted, inverter = row.export_limit_mw, source.inverter_capacity_mw
    provenance = dict(source.provenance)
    if permitted != source.export_limit_mw:
        provenance.pop("export_limit_mw", None)
    if provenance.get("inverter_capacity_mw") == "assumed":
        inverter = max(agreement_power_mw or inverter or 0, permitted or 0) or None
    return replace(
        row,
        inverter_capacity_mw=inverter,
        arrays=source.arrays,
        stations=_synced_stations(stations, row.inverter_station_count, inverter),
        storage=source.storage,
        other_generation=source.other_generation,
        provenance=provenance,
    )


def _check_export_limit(
    limit: float | None, held: Collection[float | None], *, clearable: bool
) -> None:
    """Zero belongs to a device only Pyracast records or removes."""
    if limit in held:
        return
    if 0 in held:
        raise DomainError(
            ErrorCode.INVALID_REQUEST, PLATFORM_MANAGED_LAYOUT, field="export_limit_mw"
        )
    if limit is None and clearable:
        return
    if limit is None or limit <= 0:
        raise DomainError(ErrorCode.INVALID_REQUEST, POSITIVE_CAPACITY, field="export_limit_mw")


def _regime_on(plant: Plant, day: date) -> RegimeRow | None:
    regime = plant_regime(plant)
    return (in_force(regime[1], day) or regime[1][0]) if regime else None


def _needs_no_export_limit(regime: RegimeRow | None, measurement_basis: str) -> bool:
    """Elsewhere the limit is the licence or agreement power, which is recorded nowhere else."""
    return (
        measurement_basis == MeasurementBasis.AC_GENERATION
        and regime is not None
        and regime.feeds_consumer_at_connection_point is True
    )


def _prepare_workspace_operation(
    operation: Operation,
    base: tuple[Row, ...],
    before: tuple[Row, ...],
    plant: Plant,
    measurement_basis: str,
) -> Operation:
    if isinstance(operation, DeclareLayout):
        raise DomainError(ErrorCode.INVALID_REQUEST)
    if not isinstance(operation, Add | Correct):
        return operation
    regime = _regime_on(plant, operation.row.first_day)
    agreement_power_mw = regime.connection_power_mw if regime else None
    clearable = _needs_no_export_limit(regime, measurement_basis)
    if isinstance(operation, Add):
        inherited = in_force(before, operation.row.first_day) or before[0]
        row = _with_corrections_since(
            operation.row, in_force(base, operation.row.first_day), inherited
        )
        _check_export_limit(row.export_limit_mw, (inherited.export_limit_mw,), clearable=clearable)
        highest = PlantCapacityRow.objects.filter(capacity__plant=plant).aggregate(
            last=Max("entry")
        )["last"]
        if not row.arrays:
            row = _keeping_layout(
                replace(row, entry=highest + 1),
                inherited,
                (),
                agreement_power_mw=agreement_power_mw,
            )
        else:
            row = replace(
                row,
                entry=highest + 1,
                stations=_synced_stations(
                    row.stations, row.inverter_station_count, row.inverter_capacity_mw
                ),
            )
        return Add(row)
    correction = operation.row
    target = next((row for row in before if row.entry == correction.entry), None)
    base_target = next((row for row in base if row.entry == correction.entry), None)
    if target is None:
        return operation
    _check_export_limit(
        correction.export_limit_mw,
        [row.export_limit_mw for row in (target, base_target) if row is not None],
        clearable=clearable,
    )
    if not correction.arrays:
        return Correct(
            _keeping_layout(
                correction, target, target.stations, agreement_power_mw=agreement_power_mw
            )
        )
    return Correct(
        replace(
            correction,
            stations=_synced_stations(
                correction.stations,
                correction.inverter_station_count,
                correction.inverter_capacity_mw,
            ),
        )
    )


def _locked_for_edit(
    access: WorkspaceAccess, tenant_id: int, region_id: int, plant_id: int
) -> tuple[User, Plant]:
    actor = authorize_change(access, tenant_id, role=WorkspaceRole.ADMIN).user
    region = Region.objects.active().select_for_update().get(pk=region_id, tenant_id=tenant_id)
    plant = lock_plant_for_parameter_edit(plant_id, region)
    plant.region = region
    if block := plant_edit_block(region):
        raise DomainError(ErrorCode.PLANT_EDIT_BLOCKED, EDIT_BLOCK_MESSAGES[block])
    return actor, plant


def save_capacity(
    access: WorkspaceAccess,
    tenant_id: int,
    region_id: int,
    plant_id: int,
    revision: int,
    operation: Operation,
) -> Plant:
    origin = capacity_origin(access)
    with transaction.atomic():
        actor, plant = _locked_for_edit(access, tenant_id, region_id, plant_id)
        region = plant.region
        record = declaration(plant)
        if record is None:
            raise DomainError(ErrorCode.CONFIGURATION_UNAVAILABLE)
        latest = cast(PlantCapacity, _load_capacity(plant))
        before = capacity_rows(latest)
        if origin == CapacityOrigin.PLATFORM and not isinstance(operation, DeclareLayout):
            raise DomainError(ErrorCode.INVALID_REQUEST)
        if revision == latest.revision:
            base = before
        else:
            original = _load_capacity(plant, revision)
            if original is None:
                raise DomainError(ErrorCode.INVALID_REQUEST, field="revision")
            base = capacity_rows(original)
        if origin == CapacityOrigin.WORKSPACE:
            operation = _prepare_workspace_operation(
                operation, base, before, plant, record.measurement_basis
            )
        now = timezone.now()
        after = apply(
            operation,
            base,
            before,
            today=local_day(now, region.timezone),
            production_start=record.production_start,
            plant=plant,
        )
        if after is not None:
            _advance_changed_form(plant, before, after, now)
            record_capacity_change(
                actor, plant, latest.revision + 1, operation, before, after, now, origin=origin
            )
        return plant


@dataclass(frozen=True, slots=True)
class StatedStations:
    count: int
    inverter_capacity_mw: float | None = None


@contextmanager
def with_stated_stations(
    access: WorkspaceAccess,
    tenant_id: int,
    region_id: int,
    plant_id: int,
    stated: StatedStations | None,
    starts_at: datetime,
    ends_at: datetime | None,
) -> Iterator[tuple[Row, ...] | None]:
    """The number of stations is kept only together with the outage that names some of them."""
    with transaction.atomic():
        before = (
            _record_stations(
                access,
                tenant_id,
                region_id,
                plant_id,
                stated,
                starts_at=starts_at,
                ends_at=ends_at,
            )
            if stated is not None
            else None
        )
        yield before


def _record_stations(
    access: WorkspaceAccess,
    tenant_id: int,
    region_id: int,
    plant_id: int,
    stated: StatedStations,
    *,
    starts_at: datetime,
    ends_at: datetime | None,
) -> tuple[Row, ...] | None:
    """The stations stood there before one of them failed: the number belongs to the whole of
    each capacity period the outage touches, and an answer already recorded stands."""
    actor, plant = _locked_for_edit(access, tenant_id, region_id, plant_id)
    zone = plant.region.timezone
    first = local_day(starts_at, zone)
    latest = cast(PlantCapacity, _load_capacity(plant))
    before = capacity_rows(latest)
    if (asked := in_force(before, first)) is None:
        return None
    if _contradicts(asked, stated):
        raise CapacityConflictError(plant)
    if stated.inverter_capacity_mw is not None and not _within_limits(
        asked, stated.inverter_capacity_mw
    ):
        raise DomainError(
            ErrorCode.INVALID_REQUEST, IMPLAUSIBLE_INVERTER_TOTAL, field="inverter_capacity_mw"
        )
    after = _without_repeats(
        [
            _with_stations(row, stated)
            if row == asked
            or (
                first < row.first_day
                and (ends_at is None or local_day_bounds(row.first_day, zone)[0] < ends_at)
            )
            else row
            for row in before
        ]
    )
    if tuple(after) == before:
        return None
    now = timezone.now()
    _advance_changed_form(plant, before, after, now)
    record_capacity_change(
        actor,
        plant,
        latest.revision + 1,
        Correct(asked),
        before,
        after,
        now,
        origin=capacity_origin(access),
    )
    return before


def _contradicts(row: Row, stated: StatedStations) -> bool:
    return row.inverter_station_count not in (None, stated.count) or (
        stated.inverter_capacity_mw is not None
        and row.inverter_capacity_mw not in (None, stated.inverter_capacity_mw)
    )


def _within_limits(row: Row, inverter_capacity_mw: float) -> bool:
    return (row.export_limit_mw or 0) <= inverter_capacity_mw <= row.dc_capacity_mw


def _with_stations(row: Row, stated: StatedStations) -> Row:
    other_station_count = (
        row.inverter_station_count is not None and row.inverter_station_count != stated.count
    )
    if other_station_count:
        return row
    stations_already_sized = len(row.stations) == stated.count and _station_total(row) is not None
    can_record_power = (
        row.inverter_capacity_mw is None
        and stated.inverter_capacity_mw is not None
        and not stations_already_sized
        and _within_limits(row, stated.inverter_capacity_mw)
    )
    power = stated.inverter_capacity_mw if can_record_power else row.inverter_capacity_mw
    nothing_missing = row.inverter_station_count is not None and power == row.inverter_capacity_mw
    if nothing_missing:
        return row
    return replace(
        row,
        inverter_station_count=stated.count,
        inverter_capacity_mw=power,
        stations=sync_stations(row.stations, stated.count, power),
    )


def _without_repeats(rows: Sequence[Row]) -> list[Row]:
    kept: list[Row] = []
    for row in rows:
        if not kept or kept[-1].values != row.values:
            kept.append(row)
    return kept


def _advance_changed_form(
    plant: Plant, before: Sequence[Row], after: Sequence[Row], now: datetime
) -> None:
    """An open Technical details form that shows a value this save changed is out of date."""
    today = local_day(now, plant.region.timezone)
    if _technical_details(before, today) != _technical_details(after, today):
        plant.parameters_revision += 1
        plant.save(update_fields=("parameters_revision",))


def _technical_details(rows: Sequence[Row], today: date) -> tuple[float | None, str | None]:
    return (in_force(rows, today) or rows[-1]).inverter_capacity_mw, simple_assumed_mounting(rows)


def _lacks_inverter_capacity(measurement_basis: str, rows: Sequence[Row], today: date) -> bool:
    return (
        measurement_basis == MeasurementBasis.AC_GENERATION
        and (in_force(rows, today) or rows[-1]).inverter_capacity_mw is None
    )


def _with_inverter_capacity_in_every_row(
    rows: Sequence[Row], today: date, measurement_basis: str, *, restated: bool
) -> list[Row]:
    """Inverter output is forecast from every row, but the form asks for one inverter capacity.
    A row that was given none takes that of its neighbour towards the present one, marked derived.
    A derived one is only taken anew when the capacity or the meter point is restated."""
    present = in_force(rows, today) or rows[-1]
    position = rows.index(present)
    earlier, later = rows[:position][::-1], rows[position + 1 :]
    if measurement_basis != MeasurementBasis.AC_GENERATION:
        return [
            row
            if row == present or not _has_derived_inverter_capacity(row)
            else _without_inverter_capacity(row)
            for row in rows
        ]
    power = present.inverter_capacity_mw
    return [
        *reversed(_filled_outwards(earlier, power, restated=restated)),
        present,
        *_filled_outwards(later, power, restated=restated),
    ]


def _filled_outwards(rows: Sequence[Row], power: float | None, *, restated: bool) -> list[Row]:
    filled = []
    for row in rows:
        if row.inverter_capacity_mw is None or (restated and _has_derived_inverter_capacity(row)):
            row = _with_derived_inverter_capacity(row, power)
        power = row.inverter_capacity_mw or power
        filled.append(row)
    return filled


def _has_derived_inverter_capacity(row: Row) -> bool:
    return row.provenance.get("inverter_capacity_mw") == "derived"


def _without_inverter_capacity(row: Row) -> Row:
    provenance = {k: v for k, v in row.provenance.items() if k != "inverter_capacity_mw"}
    return replace(row, inverter_capacity_mw=None, provenance=provenance)


def _with_derived_inverter_capacity(row: Row, neighbour_power: float | None) -> Row:
    """The recorded powers of all its stations say more about a period than its neighbour does."""
    power = _station_total(row) or neighbour_power
    limits = (row.dc_capacity_mw, row.export_limit_mw)
    if power is None or any(limit is not None and limit < power for limit in limits):
        return _without_inverter_capacity(row)
    return replace(
        row,
        inverter_capacity_mw=power,
        provenance={**row.provenance, "inverter_capacity_mw": "derived"},
    )


def _station_total(row: Row) -> float | None:
    powers = [station.ac_capacity_mw for station in row.stations]
    if any(power is None for power in powers):
        return None
    return float(sum(Decimal(str(power)) for power in powers))


def _row_lacking_inverter_capacity(measurement_basis: str, rows: Sequence[Row]) -> Row | None:
    if measurement_basis != MeasurementBasis.AC_GENERATION:
        return None
    return next((row for row in rows if row.inverter_capacity_mw is None), None)


def revise_plant_declaration(
    access: WorkspaceAccess,
    tenant_id: int,
    region_id: int,
    plant_id: int,
    parameters: PlantParameters,
    *,
    expected_revision: int | None = None,
    mounting_type: str | object | None = UNSET,
    inverter_capacity_mw: float | object | None = UNSET,
) -> PlantRevision:
    """Updates plant parameters and simple assumed mount/AC layout in one locked transaction."""
    with transaction.atomic():
        actor, plant = _locked_for_edit(access, tenant_id, region_id, plant_id)
        region = plant.region
        before_revision = plant.parameters_revision
        latest = cast(PlantCapacity, _load_capacity(plant))
        before_rows = capacity_rows(latest)
        current_simple = simple_assumed_mounting(before_rows)

        if mounting_type is not UNSET and mounting_type is not None:
            if mounting_type not in MountingType.values:
                raise DomainError(
                    ErrorCode.INVALID_REQUEST, MOUNTING_REQUIRED, field="mounting_type"
                )
            if current_simple is None:
                raise DomainError(
                    ErrorCode.INVALID_REQUEST, PLATFORM_MANAGED_LAYOUT, field="mounting_type"
                )

        if (
            inverter_capacity_mw is not UNSET
            and inverter_capacity_mw is not None
            and (
                isinstance(inverter_capacity_mw, bool)
                or not isinstance(inverter_capacity_mw, int | float)
                or not isfinite(inverter_capacity_mw)
                or inverter_capacity_mw <= 0
            )
        ):
            raise DomainError(
                ErrorCode.INVALID_REQUEST, CAPACITY_REFUSED, field="inverter_capacity_mw"
            )

        now = timezone.now()
        today = local_day(now, region.timezone)
        updated_rows = list(before_rows)

        if (
            mounting_type is not UNSET
            and mounting_type is not None
            and current_simple is not None
            and mounting_type != current_simple
        ):
            replacement = (assumed_array_for_mounting(cast(str, mounting_type)),)
            updated_rows = [replace(row, arrays=replacement) for row in updated_rows]

        record = declaration(plant)
        restated = record is None or record.measurement_basis != parameters.measurement_basis
        if inverter_capacity_mw is not UNSET:
            new_ac = without_negative_zero(cast(float | None, inverter_capacity_mw))
            current_row = in_force(before_rows, today) or before_rows[-1]
            previous_ac = current_row.inverter_capacity_mw
            if new_ac != previous_ac:
                restated = True
                updated_rows = [
                    replace(
                        row,
                        inverter_capacity_mw=new_ac,
                        stations=reconcile_station_ac(row.stations, new_ac),
                        provenance={
                            k: v for k, v in row.provenance.items() if k != "inverter_capacity_mw"
                        },
                    )
                    if row.first_day >= current_row.first_day
                    and row.inverter_capacity_mw == previous_ac
                    else row
                    for row in updated_rows
                ]

        updated_rows = _with_inverter_capacity_in_every_row(
            updated_rows, today, parameters.measurement_basis, restated=restated
        )

        updated_rows = _without_repeats(updated_rows)

        lacked_inverter_capacity = record is not None and _lacks_inverter_capacity(
            record.measurement_basis, before_rows, today
        )
        layout_changed = tuple(updated_rows) != before_rows
        if layout_changed and expected_revision not in (None, plant.parameters_revision):
            raise StaleParametersError(plant)

        saved_params = save_locked_plant_parameters(
            ActedBy.of(access),
            plant,
            region,
            parameters,
            expected_revision,
            earliest_day=before_rows[0].first_day,
        )
        if not lacked_inverter_capacity and _lacks_inverter_capacity(
            parameters.measurement_basis, updated_rows, today
        ):
            raise DomainError(
                ErrorCode.INVALID_REQUEST, INVERTER_CAPACITY_REQUIRED, field="inverter_capacity_mw"
            )
        lacking = _row_lacking_inverter_capacity(parameters.measurement_basis, updated_rows)
        if lacking is not None and restated:
            raise DomainError(
                ErrorCode.INVALID_REQUEST,
                OTHER_INVERTER_CAPACITY_UNKNOWN % {"date": date_format(lacking.first_day, "j F Y")},
                field="inverter_capacity_mw",
            )
        if layout_changed:
            check_rows(updated_rows, today, parameters.production_start)
            if plant.parameters_revision == before_revision:
                plant.parameters_revision += 1
                plant.save(update_fields=("parameters_revision",))
            record_capacity_change(
                actor,
                plant,
                latest.revision + 1,
                Correct(updated_rows[0]),
                before_rows,
                updated_rows,
                now,
                origin=capacity_origin(access),
            )
        return PlantRevision(plant, before_revision, saved_params or layout_changed)


def revise_pending_declaration(
    actor: User,
    plant: Plant,
    region: Region,
    parameters: PlantParameters,
    capacity: tuple[int, tuple[Row, ...]],
    first_row: Row,
) -> bool:
    """Saves a declaration awaiting its first approval and its first capacity row together; the
    caller holds the tenant, region and plant locks."""
    revision, before = capacity
    operation = Correct(first_row)
    now = timezone.now()
    form_revision = plant.parameters_revision
    after = apply(
        operation,
        before,
        before,
        today=local_day(now, region.timezone),
        production_start=parameters.production_start,
        plant=plant,
    )
    changed = save_locked_plant_parameters(
        ActedBy(actor, ActingRole.PLATFORM),
        plant,
        region,
        parameters,
        expected_revision=form_revision,
        earliest_day=(after or before)[0].first_day,
    )
    if after is not None:
        if plant.parameters_revision == form_revision:
            _advance_changed_form(plant, before, after, now)
        record_capacity_change(
            actor,
            plant,
            revision + 1,
            operation,
            before,
            after,
            now,
            origin=CapacityOrigin.PLATFORM,
        )
    return changed or after is not None


def record_capacity_change(
    actor: User,
    plant: Plant,
    revision: int,
    operation: Operation,
    before: Sequence[Row],
    after: Sequence[Row],
    now: datetime,
    *,
    origin: CapacityOrigin,
) -> None:
    """The caller holds the plant lock that outage writes take too."""
    outages = live_partial_outages(plant.pk)
    check_capacity_change(
        before,
        after,
        outages,
        plant.region.timezone,
        units=plant_display_units(plant),
    )
    stored = record_capacity(
        plant, after, actor=actor, revision=revision, recorded_at=now, origin=origin
    )
    record_plant_event(
        PlantEventAction.CAPACITY_CHANGED,
        plant_id=plant.pk,
        actor=actor,
        details={
            "revision": stored.revision,
            "operation": type(operation).__name__.lower(),
            "before": [details(row) for row in before],
            "after": [details(row) for row in after],
        },
    )
    Plant.objects.filter(pk=plant.pk, forecast_updates_dirty_since__isnull=True).update(
        forecast_updates_dirty_since=now
    )
    if plant.forecast_updates_dirty_since is None:
        plant.forecast_updates_dirty_since = now
    request_forward_forecast_update(plant.pk)
    metered_differently = first_difference(before, after, key=_shown_by_the_meter)
    if metered_differently is not None:
        since = local_day_bounds(metered_differently, plant.region.timezone)[0]
        capacity_behind_stops_changed(plant.pk, since, now)
    check_open_losses_again(plant.pk, now)


def _shown_by_the_meter(row: Row) -> tuple[object, ...]:
    """What decides how a reading of the whole plant is told from a standstill."""
    return *row.limits, row.storage.present, row.other_generation.present
