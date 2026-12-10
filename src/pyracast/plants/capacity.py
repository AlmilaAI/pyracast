from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import date, datetime
from itertools import groupby, pairwise
from math import isfinite
from operator import attrgetter
from typing import Literal, Protocol, TypedDict
from zoneinfo import ZoneInfo

from django.contrib.auth.models import User
from django.contrib.postgres.expressions import ArraySubquery
from django.db.models import F, OuterRef, QuerySet, Subquery
from django.db.models.functions import JSONObject
from django.utils import timezone
from django.utils.translation import gettext_lazy as _

from pyracast.accounts.authorization import Platform, WorkspaceAccess
from pyracast.errors import ConflictError, DomainError, ErrorCode
from pyracast.plants.models import (
    MOST_INVERTER_STATIONS,
    CapacityOrigin,
    Plant,
    PlantCapacity,
    PlantCapacityRow,
)
from pyracast.regions.models import Region

POSITIVE_CAPACITY = _("Enter a value above 0.")
STATION_COUNT_RANGE = _("Enter a whole number from 1 to 100.")
EARLIER_DAY = _("Choose today or an earlier day.")
BEFORE_PRODUCTION = _("Choose the production start date or a later day.")
DUPLICATE_DAY = _("There is already a change on this day.")
EQUAL_BEFORE = _("The values are the same as the period before. Change a value.")
EQUAL_AFTER = _("The values are the same as the period after. Change a value.")
DELETE_CURRENT = _("This change cannot be deleted because no current values would remain.")
CAPACITY_FIELDS = ("dc_capacity_mw", "export_limit_mw", "capacities_from")


class Dated(Protocol):
    @property
    def first_day(self) -> date: ...


@dataclass(frozen=True)
class Values:
    export_limit_mw: float
    dc_capacity_mw: float
    first_day: date | None = None


@dataclass(frozen=True)
class Row:
    entry: int
    first_day: date
    export_limit_mw: float
    dc_capacity_mw: float
    inverter_station_count: int | None = None

    @property
    def limits(self) -> tuple[float, float]:
        return self.export_limit_mw, self.dc_capacity_mw

    @property
    def values(self) -> tuple[float, float, int | None]:
        return *self.limits, self.inverter_station_count


@dataclass(frozen=True)
class Add:
    row: Row


@dataclass(frozen=True)
class Correct:
    row: Row


@dataclass(frozen=True)
class Delete:
    entry: int


type Operation = Add | Correct | Delete


class RowDetails(TypedDict):
    first_day: str
    export_limit_mw: float
    dc_capacity_mw: float
    inverter_station_count: int | None


class CapacityRowJSON(RowDetails):
    entry: int


class CapacityConflictError(ConflictError):
    def __init__(self, plant: Plant) -> None:
        super().__init__(ErrorCode.CAPACITY_ENTRY_CHANGED)
        self.current = plant


def in_force[T: Dated](rows: Sequence[T], day: date) -> T | None:
    return next((row for row in reversed(rows) if row.first_day <= day), None)


def covering[T: Dated](rows: Sequence[T], day: date) -> T:
    """The row in force on a day the caller's own bounds keep on or after the earliest row."""
    if (row := in_force(rows, day)) is None:
        raise ValueError(f"The capacity list starts after {day.isoformat()}.")
    return row


def history_start(history_from: date, capacity: PlantCapacity) -> date:
    return max(history_from, capacity_rows(capacity)[0].first_day)


def limit_changes(rows: Sequence[Row]) -> tuple[Row, ...]:
    """The first row of each run of consecutive rows with equal limits: the dated limits."""
    return tuple(next(run) for _, run in groupby(rows, key=lambda row: row.limits))


def first_difference[T: Dated](
    before: Sequence[T],
    after: Sequence[T],
    *,
    key: Callable[[T], object] = attrgetter("limits"),
    since: date | None = None,
) -> date | None:
    """The first day, on or after `since`, on which the values in force differ."""
    dates = {row.first_day for row in (*before, *after)}
    if since is not None:
        dates = {day for day in dates if day > since} | {since}
    for day in sorted(dates):
        old, new = in_force(before, day), in_force(after, day)
        if (key(old) if old else None) != (key(new) if new else None):
            return day
    return None


def station_count_is_valid(count: int | None) -> bool:
    return count is None or (type(count) is int and 1 <= count <= MOST_INVERTER_STATIONS)


def check_rows(
    rows: Sequence[Row],
    today: date,
    production_start: date,
    changed_entry: int | None = None,
    *,
    day_field: str = "first_day",
) -> None:
    """Field errors in one fixed order: a row in force today, no row before the production start,
    positive values and a station count in range, distinct days, then differing neighbours, which
    exist only once every day is distinct."""
    ordered = sorted(rows, key=lambda entry: entry.first_day)
    if not ordered or ordered[0].first_day > today:
        raise DomainError(ErrorCode.INVALID_REQUEST, EARLIER_DAY, field=day_field)
    if ordered[0].first_day < production_start:
        raise DomainError(ErrorCode.INVALID_REQUEST, BEFORE_PRODUCTION, field=day_field)
    for row in ordered:
        for field in ("export_limit_mw", "dc_capacity_mw"):
            value = getattr(row, field)
            if isinstance(value, bool) or not isfinite(value) or value <= 0:
                raise DomainError(ErrorCode.INVALID_REQUEST, POSITIVE_CAPACITY, field=field)
        if not station_count_is_valid(row.inverter_station_count):
            raise DomainError(
                ErrorCode.INVALID_REQUEST, STATION_COUNT_RANGE, field="inverter_station_count"
            )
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


def apply(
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
        revisions = revisions.filter(recorded_at__lte=as_of).order_by("-recorded_at", "-revision")
    else:
        revisions = revisions.order_by("-revision")
    return revisions.prefetch_related("rows").first()


def current_capacity(plant_id: int) -> PlantCapacity:
    """Every plant has a list from its creation (decision 2), so none is a broken invariant."""
    return (
        PlantCapacity.objects.filter(plant_id=plant_id).prefetch_related("rows").latest("revision")
    )


def capacity_rows_subquery(capacity_id: OuterRef) -> ArraySubquery:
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
            )
        )
    )
    return ArraySubquery(rows)


def decode_capacity_rows(rows: Sequence[CapacityRowJSON]) -> tuple[Row, ...]:
    return tuple(
        Row(
            row["entry"],
            date.fromisoformat(row["first_day"]),
            row["export_limit_mw"],
            row["dc_capacity_mw"],
            row["inverter_station_count"],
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
    return tuple(
        Row(
            row.entry,
            row.first_day,
            row.export_limit_mw,
            row.dc_capacity_mw,
            row.inverter_station_count,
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
        "export_limit_mw": row.export_limit_mw,
        "dc_capacity_mw": row.dc_capacity_mw,
        "inverter_station_count": row.inverter_station_count,
    }


def row_state(row: Row, current: Row | None, today: date) -> Literal["current", "planned", "past"]:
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
    capacity = PlantCapacity.objects.create(
        plant=plant, revision=revision, recorded_at=recorded_at, actor=actor, origin=origin
    )
    PlantCapacityRow.objects.bulk_create(
        PlantCapacityRow(
            capacity=capacity,
            entry=row.entry,
            first_day=row.first_day,
            export_limit_mw=row.export_limit_mw,
            dc_capacity_mw=row.dc_capacity_mw,
            inverter_station_count=row.inverter_station_count,
        )
        for row in rows
    )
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
    rows = [
        Row(1, values.first_day or production_start, values.export_limit_mw, values.dc_capacity_mw)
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
