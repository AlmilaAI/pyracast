from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal
from itertools import pairwise
from math import isfinite
from operator import attrgetter
from typing import Literal, Protocol, TypedDict
from zoneinfo import ZoneInfo

from django.contrib.auth.models import User
from django.contrib.postgres.expressions import ArraySubquery
from django.db import transaction
from django.db.models import F, OuterRef, QuerySet, Subquery, TextField
from django.db.models.functions import Cast, JSONObject
from django.utils import timezone
from django.utils.formats import date_format
from django.utils.translation import gettext
from django.utils.translation import gettext_lazy as _

from pyracast.accounts.authorization import Platform, WorkspaceAccess
from pyracast.errors import UNEXPECTED, ConflictError, DomainError, ErrorCode
from pyracast.forecast_method.method import DEFAULT_TRACKER, DEFAULT_TRACKER_MOUNT
from pyracast.plants.models import (
    MOST_INVERTER_STATIONS,
    ArrayPlacement,
    CapacityOrigin,
    MountingType,
    MountKind,
    Plant,
    PlantCapacity,
    PlantCapacityArray,
    PlantCapacityRow,
    PlantCapacityStation,
    ThermalClass,
)
from pyracast.plants.parameters import CAPACITY_REFUSED, MOUNTING_REQUIRED, without_negative_zero
from pyracast.regions.models import Region

POSITIVE_CAPACITY = _("Enter a value above 0.")
NONNEGATIVE_CAPACITY = _("Enter 0 or a higher value.")
STATION_COUNT_RANGE = _("Enter a whole number from 1 to 100.")
STATION_NUMBERS_MATCH = _("Station numbers must match the inverter station count.")
EARLIER_DAY = _("Choose today or an earlier day.")
EARLIEST_PRODUCTION_START = date(2000, 1, 1)
BEFORE_PRODUCTION = _("Choose the production start date or a later day.")
DUPLICATE_DAY = _("There is already a change on this day.")
EQUAL_BEFORE = _("The values are the same as the period before. Change a value.")
EQUAL_AFTER = _("The values are the same as the period after. Change a value.")
DELETE_CURRENT = _("This change cannot be deleted because no current values would remain.")
ARRAY_SHARES_SUM = _("Array shares must sum to 1.")
CAPACITY_FIELDS = ("dc_capacity_mw", "export_limit_mw", "capacities_from")
SHARE_QUANTUM = Decimal("0.000001")
SHARE_ONE = Decimal("1.000000")
AC_MATCH_TOLERANCE = Decimal("0.000001")


class Dated(Protocol):
    @property
    def first_day(self) -> date: ...


@dataclass(frozen=True)
class CapacityArray:
    dc_share: Decimal
    placement: str
    mount: str
    tilt: float | None = None
    azimuth: float | None = None
    axis_azimuth: float | None = None
    gcr: float | None = None
    max_angle: float | None = None
    backtrack: bool | None = None
    other_description: str = ""
    bifacial: bool | None = None
    bifaciality: float | None = None
    gamma_pdc: float | None = None
    thermal_class: str | None = None
    provenance: Mapping[str, str] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(self, "dc_share", Decimal(self.dc_share).quantize(SHARE_QUANTUM))
        for attr in (
            "tilt",
            "azimuth",
            "axis_azimuth",
            "gcr",
            "max_angle",
            "bifaciality",
            "gamma_pdc",
        ):
            object.__setattr__(self, attr, without_negative_zero(getattr(self, attr)))
        object.__setattr__(self, "provenance", dict(sorted(self.provenance.items())))


@dataclass(frozen=True)
class CapacityStation:
    number: int
    name: str = ""
    ac_capacity_mw: float | None = None
    inverter_make: str = ""
    provenance: Mapping[str, str] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(self, "ac_capacity_mw", without_negative_zero(self.ac_capacity_mw))
        object.__setattr__(self, "provenance", dict(sorted(self.provenance.items())))


@dataclass(frozen=True)
class StorageSpec:
    present: bool | None = None
    power_mw: float | None = None
    energy_mwh: float | None = None
    coupling: str | None = None
    charges_from_grid: bool | None = None
    in_licence: bool | None = None
    in_market_unit: bool | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "power_mw", without_negative_zero(self.power_mw))
        object.__setattr__(self, "energy_mwh", without_negative_zero(self.energy_mwh))


@dataclass(frozen=True)
class OtherGenerationSpec:
    present: bool | None = None
    kind: str = ""
    power_mw: float | None = None
    in_licence: bool | None = None
    in_market_unit: bool | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "power_mw", without_negative_zero(self.power_mw))


def assumed_array_for_mounting(mounting_type: str) -> CapacityArray:
    if mounting_type == MountingType.DUAL_AXIS:
        return CapacityArray(
            dc_share=SHARE_ONE,
            placement=ArrayPlacement.GROUND,
            mount=MountKind.DUAL_AXIS,
            gamma_pdc=DEFAULT_TRACKER.gamma_pdc,
            thermal_class=ThermalClass.FREESTANDING,
            provenance={"placement": "assumed", "gamma_pdc": "assumed", "thermal_class": "assumed"},
        )
    if mounting_type == MountingType.TRACKING:
        mount = DEFAULT_TRACKER_MOUNT
        return CapacityArray(
            dc_share=SHARE_ONE,
            placement=ArrayPlacement.GROUND,
            mount=MountKind.SINGLE_AXIS,
            axis_azimuth=mount.axis_azimuth,
            gcr=mount.gcr,
            max_angle=mount.max_angle,
            backtrack=mount.backtrack,
            gamma_pdc=DEFAULT_TRACKER.gamma_pdc,
            thermal_class=ThermalClass.FREESTANDING,
            provenance={
                "placement": "assumed",
                "axis_azimuth": "assumed",
                "gcr": "assumed",
                "max_angle": "assumed",
                "backtrack": "assumed",
                "gamma_pdc": "assumed",
                "thermal_class": "assumed",
            },
        )
    if mounting_type == MountingType.FIXED:
        return CapacityArray(
            dc_share=SHARE_ONE,
            placement=ArrayPlacement.GROUND,
            mount=MountKind.FIXED,
            tilt=30.0,
            azimuth=180.0,
            gamma_pdc=DEFAULT_TRACKER.gamma_pdc,
            thermal_class=ThermalClass.FREESTANDING,
            provenance={
                "placement": "assumed",
                "tilt": "assumed",
                "azimuth": "assumed",
                "gamma_pdc": "assumed",
                "thermal_class": "assumed",
            },
        )
    raise DomainError(ErrorCode.INVALID_REQUEST, MOUNTING_REQUIRED, field="mounting_type")


def reconcile_station_ac(
    stations: tuple[CapacityStation, ...], inverter_capacity_mw: float | None
) -> tuple[CapacityStation, ...]:
    """Clear every station's AC to unknown when all stations hold AC whose sum disagrees with
    the row's declared total AC, keeping names, makes and the declared total."""
    if not stations or inverter_capacity_mw is None:
        return stations
    if not all(station.ac_capacity_mw is not None for station in stations):
        return stations
    total = sum(
        (Decimal(str(station.ac_capacity_mw)) for station in stations),
        Decimal(0),
    )
    declared = Decimal(str(inverter_capacity_mw))
    if abs(total - declared) <= AC_MATCH_TOLERANCE:
        return stations
    return tuple(
        CapacityStation(
            number=station.number,
            name=station.name,
            ac_capacity_mw=None,
            inverter_make=station.inverter_make,
            provenance={k: v for k, v in station.provenance.items() if k != "ac_capacity_mw"},
        )
        for station in stations
    )


def sync_stations(
    existing: tuple[CapacityStation, ...],
    count: int | None,
    inverter_capacity_mw: float | None,
) -> tuple[CapacityStation, ...]:
    if count is None:
        return ()
    by_number = {station.number: station for station in existing}
    synced = tuple(
        by_number.get(number, CapacityStation(number=number)) for number in range(1, count + 1)
    )
    return reconcile_station_ac(synced, inverter_capacity_mw)


@dataclass(frozen=True)
class Values:
    export_limit_mw: float | None
    dc_capacity_mw: float
    first_day: date | None = None
    mounting_type: str | None = MountingType.FIXED
    inverter_capacity_mw: float | None = None
    arrays: tuple[CapacityArray, ...] | None = None
    storage_present: bool | None = None
    other_generation_present: bool | None = None
    row_provenance: Mapping[str, str] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if self.arrays is None:
            if self.mounting_type not in MountingType.values:
                raise DomainError(
                    ErrorCode.INVALID_REQUEST, MOUNTING_REQUIRED, field="mounting_type"
                )
        elif not self.arrays:
            raise DomainError(ErrorCode.INVALID_REQUEST, ARRAY_SHARES_SUM, field="arrays")
        inverter = self.inverter_capacity_mw
        if inverter is not None and (
            isinstance(inverter, bool)
            or not isinstance(inverter, int | float)
            or not isfinite(inverter)
            or inverter <= 0
        ):
            raise DomainError(
                ErrorCode.INVALID_REQUEST, CAPACITY_REFUSED, field="inverter_capacity_mw"
            )
        object.__setattr__(self, "export_limit_mw", without_negative_zero(self.export_limit_mw))
        object.__setattr__(self, "dc_capacity_mw", without_negative_zero(self.dc_capacity_mw))
        object.__setattr__(self, "inverter_capacity_mw", without_negative_zero(inverter))
        object.__setattr__(self, "row_provenance", dict(sorted(self.row_provenance.items())))


@dataclass(frozen=True)
class Row:
    entry: int
    first_day: date
    export_limit_mw: float | None
    dc_capacity_mw: float
    inverter_station_count: int | None = None
    inverter_capacity_mw: float | None = None
    arrays: tuple[CapacityArray, ...] = ()
    stations: tuple[CapacityStation, ...] = ()
    storage: StorageSpec = field(default_factory=StorageSpec)
    other_generation: OtherGenerationSpec = field(default_factory=OtherGenerationSpec)
    provenance: Mapping[str, str] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(self, "export_limit_mw", without_negative_zero(self.export_limit_mw))
        object.__setattr__(self, "dc_capacity_mw", without_negative_zero(self.dc_capacity_mw))
        object.__setattr__(
            self, "inverter_capacity_mw", without_negative_zero(self.inverter_capacity_mw)
        )
        object.__setattr__(self, "provenance", dict(sorted(self.provenance.items())))

    @property
    def limits(self) -> tuple[float | None, float, float | None]:
        return self.export_limit_mw, self.dc_capacity_mw, self.inverter_capacity_mw

    @property
    def values(self) -> tuple[object, ...]:
        return (
            *self.limits,
            self.inverter_station_count,
            self.arrays,
            self.stations,
            self.storage,
            self.other_generation,
            self.provenance,
        )


@dataclass(frozen=True)
class Add:
    row: Row


@dataclass(frozen=True)
class Correct:
    row: Row


@dataclass(frozen=True)
class Delete:
    entry: int


@dataclass(frozen=True)
class DeclareLayout:
    entry: int
    export_limit_mw: float | None
    inverter_capacity_mw: float | None
    arrays: tuple[CapacityArray, ...]
    stations: tuple[CapacityStation, ...]
    storage: StorageSpec
    other_generation: OtherGenerationSpec
    provenance: Mapping[str, str] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(self, "export_limit_mw", without_negative_zero(self.export_limit_mw))
        object.__setattr__(
            self, "inverter_capacity_mw", without_negative_zero(self.inverter_capacity_mw)
        )
        object.__setattr__(self, "provenance", dict(sorted(self.provenance.items())))


type Operation = Add | Correct | Delete | DeclareLayout


class ArrayDetails(TypedDict):
    position: int
    dc_share: str
    placement: str
    mount: str
    tilt: float | None
    azimuth: float | None
    axis_azimuth: float | None
    gcr: float | None
    max_angle: float | None
    backtrack: bool | None
    other_description: str
    bifacial: bool | None
    bifaciality: float | None
    gamma_pdc: float | None
    thermal_class: str | None
    provenance: dict[str, str]


class StationDetails(TypedDict):
    number: int
    name: str
    ac_capacity_mw: float | None
    inverter_make: str
    provenance: dict[str, str]


class StorageDetails(TypedDict):
    present: bool | None
    power_mw: float | None
    energy_mwh: float | None
    coupling: str | None
    charges_from_grid: bool | None
    in_licence: bool | None
    in_market_unit: bool | None


class OtherGenerationDetails(TypedDict):
    present: bool | None
    kind: str
    power_mw: float | None
    in_licence: bool | None
    in_market_unit: bool | None


class RowDetails(TypedDict):
    first_day: str
    export_limit_mw: float | None
    dc_capacity_mw: float
    inverter_station_count: int | None
    inverter_capacity_mw: float | None
    arrays: list[ArrayDetails]
    stations: list[StationDetails]
    storage: StorageDetails
    other_generation: OtherGenerationDetails
    provenance: dict[str, str]


class CapacityRowJSON(TypedDict):
    entry: int
    first_day: str
    export_limit_mw: float | None
    dc_capacity_mw: float
    inverter_station_count: int | None
    inverter_capacity_mw: float | None
    storage_present: bool | None
    storage_power_mw: float | None
    storage_energy_mwh: float | None
    storage_coupling: str | None
    storage_charges_from_grid: bool | None
    storage_in_licence: bool | None
    storage_in_market_unit: bool | None
    other_generation_present: bool | None
    other_generation_kind: str
    other_generation_power_mw: float | None
    other_generation_in_licence: bool | None
    other_generation_in_market_unit: bool | None
    provenance: dict[str, str]
    arrays: list[ArrayDetails]
    stations: list[StationDetails]


class CapacityConflictError(ConflictError):
    def __init__(self, plant: Plant) -> None:
        super().__init__(ErrorCode.CAPACITY_ENTRY_CHANGED)
        self.current = plant


def in_force[T: Dated](rows: Sequence[T], day: date) -> T | None:
    return next((row for row in reversed(rows) if row.first_day <= day), None)


def meters_only_panels(installed: Row) -> bool:
    """A battery or another source can feed the meter while the panels stand still."""
    return not installed.storage.present and not installed.other_generation.present


def begun_by[T: Dated](rows: Sequence[T], day: date) -> tuple[T, ...]:
    return tuple(row for row in rows if row.first_day <= day)


def covering[T: Dated](rows: Sequence[T], day: date) -> T:
    """The row in force on a day the caller's own bounds keep on or after the earliest row."""
    if (row := in_force(rows, day)) is None:
        raise ValueError(f"The capacity list starts after {day.isoformat()}.")
    return row


def history_start(
    history_from: date, capacity: PlantCapacity, *, rows: Sequence[Row] | None = None
) -> date:
    held = capacity_rows(capacity) if rows is None else rows
    return usable_history_start(history_from, held[0].first_day)


def usable_history_start(history_from: date, capacity_from: date) -> date:
    return max(history_from, capacity_from)


def first_difference[T: Dated](
    before: Sequence[T],
    after: Sequence[T],
    *,
    key: Callable[[T], object] = attrgetter("limits"),
) -> date | None:
    """The first day on which the values in force differ."""
    for day in sorted({row.first_day for row in (*before, *after)}):
        old, new = in_force(before, day), in_force(after, day)
        if (key(old) if old else None) != (key(new) if new else None):
            return day
    return None


def station_count_is_valid(count: int | None) -> bool:
    return count is None or (type(count) is int and 1 <= count <= MOST_INVERTER_STATIONS)


def check_production_start(day: date, today: date) -> None:
    if day > today:
        raise DomainError(ErrorCode.INVALID_REQUEST, EARLIER_DAY, field="production_start")
    if day < EARLIEST_PRODUCTION_START:
        raise DomainError(
            ErrorCode.INVALID_REQUEST,
            gettext("Choose %(date)s or a later day.")
            % {"date": date_format(EARLIEST_PRODUCTION_START, "j F Y")},
            field="production_start",
        )


def check_rows(
    rows: Sequence[Row],
    today: date,
    production_start: date,
    changed_entry: int | None = None,
    *,
    day_field: str = "first_day",
) -> None:
    """Field errors in one fixed order: a row in force today, no row before the production start,
    valid capacities/limits/station counts/arrays/stations, distinct days, then differing
    neighbours, which exist only once every day is distinct."""
    ordered = sorted(rows, key=lambda entry: entry.first_day)
    if not ordered or ordered[0].first_day > today:
        raise DomainError(ErrorCode.INVALID_REQUEST, EARLIER_DAY, field=day_field)
    if ordered[0].first_day < production_start:
        raise DomainError(ErrorCode.INVALID_REQUEST, BEFORE_PRODUCTION, field=day_field)
    if ordered[-1].first_day == date.max:
        raise DomainError(ErrorCode.INVALID_REQUEST, UNEXPECTED, field=day_field)
    for row in ordered:
        export_limit = row.export_limit_mw
        if export_limit is not None and (
            isinstance(export_limit, bool) or not isfinite(export_limit) or export_limit < 0
        ):
            raise DomainError(
                ErrorCode.INVALID_REQUEST, NONNEGATIVE_CAPACITY, field="export_limit_mw"
            )
        dc = row.dc_capacity_mw
        if isinstance(dc, bool) or not isfinite(dc) or dc <= 0:
            raise DomainError(ErrorCode.INVALID_REQUEST, POSITIVE_CAPACITY, field="dc_capacity_mw")
        ac = row.inverter_capacity_mw
        if ac is not None and (isinstance(ac, bool) or not isfinite(ac) or ac <= 0):
            raise DomainError(
                ErrorCode.INVALID_REQUEST, POSITIVE_CAPACITY, field="inverter_capacity_mw"
            )
        if not station_count_is_valid(row.inverter_station_count):
            raise DomainError(
                ErrorCode.INVALID_REQUEST, STATION_COUNT_RANGE, field="inverter_station_count"
            )
        if (
            not row.arrays
            or any(array.dc_share <= Decimal(0) for array in row.arrays)
            or sum((a.dc_share for a in row.arrays), Decimal(0)) != SHARE_ONE
        ):
            raise DomainError(ErrorCode.INVALID_REQUEST, ARRAY_SHARES_SUM, field="arrays")
        expected_numbers = (
            ()
            if row.inverter_station_count is None
            else tuple(range(1, row.inverter_station_count + 1))
        )
        if tuple(s.number for s in row.stations) != expected_numbers:
            raise DomainError(ErrorCode.INVALID_REQUEST, STATION_NUMBERS_MATCH, field="stations")
    for previous, row in pairwise(ordered):
        if previous.first_day == row.first_day:
            conflicting_entry = row.entry if previous.entry == changed_entry else previous.entry
            raise DomainError(
                ErrorCode.INVALID_REQUEST,
                DUPLICATE_DAY,
                field="first_day",
                details={"entry": conflicting_entry},
            )
    for previous, row in pairwise(ordered):
        if previous.values == row.values:
            message = EQUAL_AFTER if previous.entry == changed_entry else EQUAL_BEFORE
            raise DomainError(ErrorCode.INVALID_REQUEST, message, field="export_limit_mw")


def valid_rows(
    rows: Sequence[Row], today: date, production_start: date, changed_entry: int
) -> bool:
    try:
        check_rows(rows, today, production_start, changed_entry)
    except DomainError:
        return False
    return True


def neighbours(rows: Sequence[Row], entry: int) -> tuple[Row | None, Row | None]:
    """The rows on either side of an entry in a list ordered by first day."""
    index = next(index for index, row in enumerate(rows) if row.entry == entry)
    before = rows[index - 1] if index else None
    after = rows[index + 1] if index + 1 < len(rows) else None
    return before, after


def joins_equal_rows(before: Row | None, after: Row | None, moved: Row) -> bool:
    return (
        before is not None
        and after is not None
        and before.values == after.values
        and not before.first_day < moved.first_day < after.first_day
    )


def apply(  # noqa: C901
    operation: Operation,
    base: Sequence[Row],
    latest: Sequence[Row],
    *,
    today: date,
    production_start: date,
    plant: Plant,
) -> list[Row] | None:
    """The new list, or None when the latest list already holds the request.

    The one order of checks: the targeted entry (unknown, already as requested, changed since);
    for a delete, its neighbours as shown; for a move, the rows it leaves now being equal, a
    conflict only when the move was valid on the shown list, as only a reload resolves it; then
    the field errors of `check_rows` on the latest list.
    """
    if isinstance(operation, Add):
        request = operation.row
        existing = next((row for row in latest if row.first_day == request.first_day), None)
        if (
            existing
            and existing.values == request.values
            and all(row.first_day != request.first_day for row in base)
        ):
            return None
        result = [*latest, request]
        entry = request.entry
    elif isinstance(operation, DeclareLayout):
        entry = operation.entry
        original = next((row for row in base if row.entry == entry), None)
        current = next((row for row in latest if row.entry == entry), None)
        if original is None:
            raise DomainError(ErrorCode.INVALID_REQUEST, field="entry")
        if current is None:
            raise CapacityConflictError(plant)
        target = Row(
            entry=current.entry,
            first_day=current.first_day,
            export_limit_mw=operation.export_limit_mw,
            dc_capacity_mw=current.dc_capacity_mw,
            inverter_station_count=len(operation.stations) or None,
            inverter_capacity_mw=operation.inverter_capacity_mw,
            arrays=operation.arrays,
            stations=operation.stations,
            storage=operation.storage,
            other_generation=operation.other_generation,
            provenance=operation.provenance,
        )
        if current == target:
            return None
        if current != original:
            raise CapacityConflictError(plant)
        result = [target if row.entry == entry else row for row in latest]
    else:
        entry = operation.entry if isinstance(operation, Delete) else operation.row.entry
        original = next((row for row in base if row.entry == entry), None)
        current = next((row for row in latest if row.entry == entry), None)
        if original is None:
            raise DomainError(ErrorCode.INVALID_REQUEST, field="entry")
        if current == (None if isinstance(operation, Delete) else operation.row):
            return None
        if current != original:
            raise CapacityConflictError(plant)
        result = [row for row in latest if row.entry != entry]
        before, after = neighbours(latest, entry)
        shown = neighbours(base, entry)
        if isinstance(operation, Delete):
            # A delete lets the row before run on and may merge the row after away, so it holds
            # only on the neighbours its confirmation showed.
            if (before, after) != shown:
                raise CapacityConflictError(plant)
            if in_force(result, today) is None:
                raise DomainError(ErrorCode.INVALID_REQUEST, DELETE_CURRENT, field="entry")
            if before and after and before.values == after.values:
                result.remove(after)
        else:
            if joins_equal_rows(before, after, operation.row) and valid_rows(
                [*(row for row in base if row.entry != entry), operation.row],
                today,
                production_start,
                entry,
            ):
                raise CapacityConflictError(plant)
            result.append(operation.row)
    check_rows(result, today, production_start, entry)
    return sorted(result, key=lambda row: row.first_day)


def latest_capacity(plant_id: int, *, as_of: datetime | None = None) -> PlantCapacity | None:
    revisions = PlantCapacity.objects.filter(plant_id=plant_id)
    if as_of is not None:
        revisions = revisions.filter(recorded_at__lte=as_of)
    return (
        revisions.order_by("-revision")
        .annotate(snapshot_rows=capacity_rows_subquery(OuterRef("pk")))
        .first()
    )


def current_capacity(plant_id: int) -> PlantCapacity:
    """Every plant has a list from its creation (decision 2), so none is a broken invariant."""
    return (
        PlantCapacity.objects.filter(plant_id=plant_id)
        .prefetch_related("rows__arrays", "rows__stations")
        .latest("revision")
    )


def capacity_rows_subquery(capacity_id: OuterRef) -> ArraySubquery:
    arrays = (
        PlantCapacityArray.objects.filter(row_id=OuterRef("pk"))
        .order_by("position")
        .values(
            item=JSONObject(
                position=F("position"),
                dc_share=Cast("dc_share", TextField()),
                placement=F("placement"),
                mount=F("mount"),
                tilt=F("tilt"),
                azimuth=F("azimuth"),
                axis_azimuth=F("axis_azimuth"),
                gcr=F("gcr"),
                max_angle=F("max_angle"),
                backtrack=F("backtrack"),
                other_description=F("other_description"),
                bifacial=F("bifacial"),
                bifaciality=F("bifaciality"),
                gamma_pdc=F("gamma_pdc"),
                thermal_class=F("thermal_class"),
                provenance=F("provenance"),
            )
        )
    )
    stations = (
        PlantCapacityStation.objects.filter(row_id=OuterRef("pk"))
        .order_by("number")
        .values(
            item=JSONObject(
                number=F("number"),
                name=F("name"),
                ac_capacity_mw=F("ac_capacity_mw"),
                inverter_make=F("inverter_make"),
                provenance=F("provenance"),
            )
        )
    )
    rows = (
        PlantCapacityRow.objects.filter(capacity_id=capacity_id)
        .order_by("first_day")
        .values(
            item=JSONObject(
                entry=F("entry"),
                first_day=F("first_day"),
                export_limit_mw=F("export_limit_mw"),
                dc_capacity_mw=F("dc_capacity_mw"),
                inverter_station_count=F("inverter_station_count"),
                inverter_capacity_mw=F("inverter_capacity_mw"),
                storage_present=F("storage_present"),
                storage_power_mw=F("storage_power_mw"),
                storage_energy_mwh=F("storage_energy_mwh"),
                storage_coupling=F("storage_coupling"),
                storage_charges_from_grid=F("storage_charges_from_grid"),
                storage_in_licence=F("storage_in_licence"),
                storage_in_market_unit=F("storage_in_market_unit"),
                other_generation_present=F("other_generation_present"),
                other_generation_kind=F("other_generation_kind"),
                other_generation_power_mw=F("other_generation_power_mw"),
                other_generation_in_licence=F("other_generation_in_licence"),
                other_generation_in_market_unit=F("other_generation_in_market_unit"),
                provenance=F("provenance"),
                arrays=ArraySubquery(arrays),
                stations=ArraySubquery(stations),
            )
        )
    )
    return ArraySubquery(rows)


def decode_capacity_rows(rows: Sequence[CapacityRowJSON]) -> tuple[Row, ...]:
    return tuple(
        Row(
            entry=row["entry"],
            first_day=date.fromisoformat(row["first_day"]),
            export_limit_mw=row["export_limit_mw"],
            dc_capacity_mw=row["dc_capacity_mw"],
            inverter_station_count=row["inverter_station_count"],
            inverter_capacity_mw=row["inverter_capacity_mw"],
            arrays=tuple(
                CapacityArray(
                    dc_share=Decimal(item["dc_share"]).quantize(SHARE_QUANTUM),
                    placement=item["placement"],
                    mount=item["mount"],
                    tilt=item["tilt"],
                    azimuth=item["azimuth"],
                    axis_azimuth=item["axis_azimuth"],
                    gcr=item["gcr"],
                    max_angle=item["max_angle"],
                    backtrack=item["backtrack"],
                    other_description=item["other_description"],
                    bifacial=item["bifacial"],
                    bifaciality=item["bifaciality"],
                    gamma_pdc=item["gamma_pdc"],
                    thermal_class=item["thermal_class"],
                    provenance=item["provenance"],
                )
                for item in row["arrays"]
            ),
            stations=tuple(
                CapacityStation(
                    number=item["number"],
                    name=item["name"],
                    ac_capacity_mw=item["ac_capacity_mw"],
                    inverter_make=item["inverter_make"],
                    provenance=item["provenance"],
                )
                for item in row["stations"]
            ),
            storage=StorageSpec(
                present=row["storage_present"],
                power_mw=row["storage_power_mw"],
                energy_mwh=row["storage_energy_mwh"],
                coupling=row["storage_coupling"],
                charges_from_grid=row["storage_charges_from_grid"],
                in_licence=row["storage_in_licence"],
                in_market_unit=row["storage_in_market_unit"],
            ),
            other_generation=OtherGenerationSpec(
                present=row["other_generation_present"],
                kind=row["other_generation_kind"],
                power_mw=row["other_generation_power_mw"],
                in_licence=row["other_generation_in_licence"],
                in_market_unit=row["other_generation_in_market_unit"],
            ),
            provenance=row["provenance"],
        )
        for row in rows
    )


def with_latest_capacity(plants: QuerySet[Plant]) -> QuerySet[Plant]:
    rows = capacity_rows_subquery(OuterRef("pk"))
    revision = (
        PlantCapacity.objects.filter(plant_id=OuterRef("pk"))
        .order_by("-revision")
        .values(item=JSONObject(revision=F("revision"), rows=rows))[:1]
    )
    return plants.annotate(capacity_version=Subquery(revision))


def plant_capacity(plant: Plant) -> tuple[int, tuple[Row, ...]]:
    if (version := getattr(plant, "capacity_version", None)) is not None:
        return version["revision"], decode_capacity_rows(version["rows"])
    capacity = current_capacity(plant.pk)
    return capacity.revision, capacity_rows(capacity)


def capacity_rows(capacity: PlantCapacity) -> tuple[Row, ...]:
    if (stored := getattr(capacity, "snapshot_rows", None)) is not None:
        return decode_capacity_rows(stored)
    return tuple(
        Row(
            entry=row.entry,
            first_day=row.first_day,
            export_limit_mw=row.export_limit_mw,
            dc_capacity_mw=row.dc_capacity_mw,
            inverter_station_count=row.inverter_station_count,
            inverter_capacity_mw=row.inverter_capacity_mw,
            arrays=tuple(
                CapacityArray(
                    dc_share=array.dc_share,
                    placement=array.placement,
                    mount=array.mount,
                    tilt=array.tilt,
                    azimuth=array.azimuth,
                    axis_azimuth=array.axis_azimuth,
                    gcr=array.gcr,
                    max_angle=array.max_angle,
                    backtrack=array.backtrack,
                    other_description=array.other_description,
                    bifacial=array.bifacial,
                    bifaciality=array.bifaciality,
                    gamma_pdc=array.gamma_pdc,
                    thermal_class=array.thermal_class,
                    provenance=array.provenance,
                )
                for array in row.arrays.all()
            ),
            stations=tuple(
                CapacityStation(
                    number=station.number,
                    name=station.name,
                    ac_capacity_mw=station.ac_capacity_mw,
                    inverter_make=station.inverter_make,
                    provenance=station.provenance,
                )
                for station in row.stations.all()
            ),
            storage=StorageSpec(
                present=row.storage_present,
                power_mw=row.storage_power_mw,
                energy_mwh=row.storage_energy_mwh,
                coupling=row.storage_coupling,
                charges_from_grid=row.storage_charges_from_grid,
                in_licence=row.storage_in_licence,
                in_market_unit=row.storage_in_market_unit,
            ),
            other_generation=OtherGenerationSpec(
                present=row.other_generation_present,
                kind=row.other_generation_kind,
                power_mw=row.other_generation_power_mw,
                in_licence=row.other_generation_in_licence,
                in_market_unit=row.other_generation_in_market_unit,
            ),
            provenance=row.provenance,
        )
        for row in capacity.rows.all()
    )


def first_capacity_day(plant_id: int) -> date | None:
    latest = PlantCapacity.objects.filter(plant_id=plant_id).order_by("-revision").values("pk")[:1]
    return (
        PlantCapacityRow.objects.filter(capacity_id=Subquery(latest))
        .order_by("first_day")
        .values_list("first_day", flat=True)
        .first()
    )


def local_day(at: datetime, zone: str) -> date:
    return at.astimezone(ZoneInfo(zone)).date()


def details(row: Row) -> RowDetails:
    return {
        "first_day": row.first_day.isoformat(),
        "export_limit_mw": without_negative_zero(row.export_limit_mw),
        "dc_capacity_mw": without_negative_zero(row.dc_capacity_mw),
        "inverter_station_count": row.inverter_station_count,
        "inverter_capacity_mw": without_negative_zero(row.inverter_capacity_mw),
        "arrays": [
            {
                "position": position,
                "dc_share": f"{array.dc_share:.6f}",
                "placement": array.placement,
                "mount": array.mount,
                "tilt": without_negative_zero(array.tilt),
                "azimuth": without_negative_zero(array.azimuth),
                "axis_azimuth": without_negative_zero(array.axis_azimuth),
                "gcr": without_negative_zero(array.gcr),
                "max_angle": without_negative_zero(array.max_angle),
                "backtrack": array.backtrack,
                "other_description": array.other_description,
                "bifacial": array.bifacial,
                "bifaciality": without_negative_zero(array.bifaciality),
                "gamma_pdc": without_negative_zero(array.gamma_pdc),
                "thermal_class": array.thermal_class,
                "provenance": dict(array.provenance),
            }
            for position, array in enumerate(row.arrays, start=1)
        ],
        "stations": [
            {
                "number": station.number,
                "name": station.name,
                "ac_capacity_mw": without_negative_zero(station.ac_capacity_mw),
                "inverter_make": station.inverter_make,
                "provenance": dict(station.provenance),
            }
            for station in row.stations
        ],
        "storage": {
            "present": row.storage.present,
            "power_mw": without_negative_zero(row.storage.power_mw),
            "energy_mwh": without_negative_zero(row.storage.energy_mwh),
            "coupling": row.storage.coupling,
            "charges_from_grid": row.storage.charges_from_grid,
            "in_licence": row.storage.in_licence,
            "in_market_unit": row.storage.in_market_unit,
        },
        "other_generation": {
            "present": row.other_generation.present,
            "kind": row.other_generation.kind,
            "power_mw": without_negative_zero(row.other_generation.power_mw),
            "in_licence": row.other_generation.in_licence,
            "in_market_unit": row.other_generation.in_market_unit,
        },
        "provenance": dict(row.provenance),
    }


def row_state[T: Dated](
    row: T, current: T | None, today: date
) -> Literal["current", "planned", "past"]:
    if row == current:
        return "current"
    return "planned" if row.first_day > today else "past"


def capacity_origin(access: WorkspaceAccess) -> CapacityOrigin:
    return CapacityOrigin.PLATFORM if isinstance(access, Platform) else CapacityOrigin.WORKSPACE


def record_capacity(
    plant: Plant,
    rows: Sequence[Row],
    *,
    actor: User,
    origin: CapacityOrigin,
    revision: int,
    recorded_at: datetime,
) -> PlantCapacity:
    with transaction.atomic():
        capacity = PlantCapacity.objects.create(
            plant=plant, revision=revision, recorded_at=recorded_at, actor=actor, origin=origin
        )
        stored_rows = PlantCapacityRow.objects.bulk_create(
            PlantCapacityRow(
                capacity=capacity,
                entry=row.entry,
                first_day=row.first_day,
                export_limit_mw=row.export_limit_mw,
                dc_capacity_mw=row.dc_capacity_mw,
                inverter_station_count=row.inverter_station_count,
                inverter_capacity_mw=row.inverter_capacity_mw,
                storage_present=row.storage.present,
                storage_power_mw=row.storage.power_mw,
                storage_energy_mwh=row.storage.energy_mwh,
                storage_coupling=row.storage.coupling,
                storage_charges_from_grid=row.storage.charges_from_grid,
                storage_in_licence=row.storage.in_licence,
                storage_in_market_unit=row.storage.in_market_unit,
                other_generation_present=row.other_generation.present,
                other_generation_kind=row.other_generation.kind,
                other_generation_power_mw=row.other_generation.power_mw,
                other_generation_in_licence=row.other_generation.in_licence,
                other_generation_in_market_unit=row.other_generation.in_market_unit,
                provenance=dict(row.provenance),
            )
            for row in rows
        )
        arrays = [
            PlantCapacityArray(
                row=stored_row,
                position=position,
                dc_share=array.dc_share,
                placement=array.placement,
                mount=array.mount,
                tilt=array.tilt,
                azimuth=array.azimuth,
                axis_azimuth=array.axis_azimuth,
                gcr=array.gcr,
                max_angle=array.max_angle,
                backtrack=array.backtrack,
                other_description=array.other_description,
                bifacial=array.bifacial,
                bifaciality=array.bifaciality,
                gamma_pdc=array.gamma_pdc,
                thermal_class=array.thermal_class,
                provenance=dict(array.provenance),
            )
            for stored_row, row in zip(stored_rows, rows, strict=True)
            for position, array in enumerate(row.arrays, start=1)
        ]
        PlantCapacityArray.objects.bulk_create(arrays)
        stations = [
            PlantCapacityStation(
                row=stored_row,
                number=station.number,
                name=station.name,
                ac_capacity_mw=station.ac_capacity_mw,
                inverter_make=station.inverter_make,
                provenance=dict(station.provenance),
            )
            for stored_row, row in zip(stored_rows, rows, strict=True)
            for station in row.stations
        ]
        if stations:
            PlantCapacityStation.objects.bulk_create(stations)
    return capacity


def declare_capacity(
    actor: User,
    plant: Plant,
    region: Region,
    values: Values,
    production_start: date,
    *,
    origin: CapacityOrigin,
) -> None:
    now = timezone.now()
    today = local_day(now, region.timezone)
    if values.arrays is None:
        if (
            values.export_limit_mw is None
            or isinstance(values.export_limit_mw, bool)
            or not isfinite(values.export_limit_mw)
            or values.export_limit_mw <= 0
        ):
            raise DomainError(ErrorCode.INVALID_REQUEST, POSITIVE_CAPACITY, field="export_limit_mw")
        arrays: tuple[CapacityArray, ...] = (
            assumed_array_for_mounting(values.mounting_type or MountingType.FIXED),
        )
    else:
        arrays = values.arrays
    rows = [
        Row(
            entry=1,
            first_day=values.first_day or production_start,
            export_limit_mw=values.export_limit_mw,
            dc_capacity_mw=values.dc_capacity_mw,
            inverter_capacity_mw=values.inverter_capacity_mw,
            arrays=arrays,
            storage=StorageSpec(present=values.storage_present),
            other_generation=OtherGenerationSpec(present=values.other_generation_present),
            provenance=dict(values.row_provenance),
        )
    ]
    check_rows(rows, today, production_start, day_field="capacities_from")
    record_capacity(
        plant,
        rows,
        actor=actor,
        revision=1,
        recorded_at=now,
        origin=origin,
    )
