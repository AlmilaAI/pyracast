from collections import defaultdict
from collections.abc import Callable, Collection, Iterable
from dataclasses import dataclass, field
from datetime import date, datetime
from functools import lru_cache, reduce
from operator import and_

from django.db.models import BooleanField, Case, Max, OuterRef, Q, QuerySet, Subquery, Value, When
from django.db.models.expressions import RawSQL

from pyracast.forecast_method.contract import Member, Site
from pyracast.forecast_method.weather_selection import (
    RunSummary,
    daylight_by_day,
    daylight_starts,
    newest_complete,
)
from pyracast.openmeteo.access import Mode
from pyracast.openmeteo.series import HOUR, REQUIRED_VARIABLES, Model, ModelSeries, Point

from .completeness import LEADING_GAP, can_complete
from .contracts import (
    CONTRACT_VERSION,
    STORED_COLUMNS,
    VALUE_ARRAYS,
    contract_sha256,
    feed_contract_sha256,
)
from .models import HostedRun, HostedRunRecheck, WeatherFeed, WeatherPurchaseAttempt
from .plan import KINDS, HistoryItem
from .points import coordinate_decimal

type ItemKey = tuple[str, str, datetime]


def current_point_feeds() -> QuerySet[WeatherFeed]:
    newest = (
        WeatherFeed.objects.filter(
            latitude=OuterRef("latitude"), longitude=OuterRef("longitude"), mode=Mode.PAID
        )
        .alias(
            priority=Case(
                When(contract_sha256=feed_contract_sha256(Mode.PAID), then=Value(0)),
                default=Value(1),
            )
        )
        .order_by("priority", "-pk")
        .values("pk")[:1]
    )
    return WeatherFeed.objects.filter(mode=Mode.PAID, pk=Subquery(newest))


def active_contracts(mode: Mode, prefix: str = "evidence__") -> Q:
    match = Q()
    for model in Model:
        for kind in KINDS:
            match |= Q(
                model=model,
                kind=kind,
                **{prefix + "contract_sha256": contract_sha256(mode, model, kind)},
            )
    return match


MIN_ELEVATION_M = -12000
MAX_ELEVATION_M = 44331


def _eligible_runs(
    mode: Mode,
    cutoff: datetime,
    *,
    earliest: datetime | None = None,
    published: bool = True,
    named: Collection[tuple[Model, datetime]] = (),
) -> QuerySet[HostedRun]:
    if named:
        contracts = Q()
        for model, hour in named:
            contracts |= Q(
                model=model,
                first_hour=hour,
                kind="single_run",
                evidence__contract_sha256=contract_sha256(mode, model, "single_run"),
            )
    else:
        contracts = active_contracts(mode)
    rows = HostedRun.objects.filter(
        contracts,
        Q(withdrawal__isnull=True) | Q(withdrawal__withdrawn_at__gt=earliest or cutoff),
        Q(evidence__legacy=True)
        | Q(
            cell_latitude__range=(-90, 90),
            cell_longitude__range=(-180, 180),
            elevation_m__gte=MIN_ELEVATION_M,
            elevation_m__lt=MAX_ELEVATION_M,
        ),
        mode=mode,
        evidence__contract_version=CONTRACT_VERSION,
    )
    if published:
        return rows.filter(availability__available_at__lte=cutoff)
    return rows.filter(availability__isnull=True)


def admissible_runs(
    mode: Mode, cutoff: datetime, *, earliest: datetime | None = None
) -> QuerySet[HostedRun]:
    return _eligible_runs(mode, cutoff, earliest=earliest, published=True)


def at_point(rows: QuerySet[HostedRun], point: Point) -> QuerySet[HostedRun]:
    return rows.filter(
        latitude=coordinate_decimal(point.latitude), longitude=coordinate_decimal(point.longitude)
    )


def summaries(rows: QuerySet[HostedRun]) -> QuerySet[HostedRun]:
    return rows.select_related("availability", "evidence", "withdrawal").only(
        "withdrawal__withdrawn_at",
        "id",
        "mode",
        "model",
        "kind",
        "first_hour",
        "hour_count",
        "version",
        "fetched_at",
        "elevation_m",
        "sha256",
        "latitude",
        "longitude",
        "availability__available_at",
        "evidence__contract_sha256",
        "evidence__contract_version",
        "evidence__legacy",
        "cell_latitude",
        "cell_longitude",
        *(f"evidence__{field}_mask" for field in VALUE_ARRAYS),
    )


REQUIRED_MASKS = tuple(f"{STORED_COLUMNS[variable]}_mask" for variable in REQUIRED_VARIABLES)


def usable_hours(masks: Iterable[str]) -> int:
    return reduce(and_, (int(mask, 16) for mask in masks))


def summary(row: HostedRun) -> RunSummary:
    mask = usable_hours(getattr(row.evidence, name) for name in REQUIRED_MASKS)
    return RunSummary(
        row.pk,
        Member(row.model),
        row.kind,
        row.first_hour,
        row.hour_count,
        row.version,
        row.fetched_at,
        row.availability.available_at,
        row.elevation_m,
        row.sha256,
        mask,
    )


@dataclass(frozen=True, slots=True)
class DaySelection:
    selected: RunSummary | None
    repairable: bool


@dataclass(frozen=True, slots=True)
class HeldItem:
    versions: tuple[RunSummary, ...]
    days: dict[date, DaySelection]
    next_version: int
    awaiting_publication: bool
    slot_blocked: bool
    invalid_fetched_at: datetime | None
    coordination: HostedRunRecheck | None
    effective_fetched_at: datetime | None
    publication_at: datetime | None = None
    withdrawn_at: datetime | None = None

    @property
    def ready(self) -> bool:
        return bool(self.days) and all(d.selected for d in self.days.values())

    @property
    def latest(self) -> RunSummary | None:
        return max(self.versions, key=lambda row: row.version, default=None)

    def buyable(self, before: datetime) -> bool:
        if (
            self.withdrawn_at
            or self.awaiting_publication
            or self.slot_blocked
            or self.invalid_fetched_at is not None
        ):
            return False
        return self.effective_fetched_at is None or (
            self.effective_fetched_at < before and any(d.repairable for d in self.days.values())
        )


@dataclass(frozen=True)
class WeatherInventory:
    versions: dict[ItemKey, list[RunSummary]]
    physical: dict[ItemKey, int]
    pending: set[ItemKey]
    blocked: set[ItemKey]
    withdrawn: dict[ItemKey, datetime] = field(default_factory=dict)
    publication: dict[ItemKey, datetime] = field(default_factory=dict)
    invalid: dict[ItemKey, tuple[int, datetime]] = field(default_factory=dict)


_INVENTORY_FIELDS = (
    "id",
    "model",
    "kind",
    "first_hour",
    "hour_count",
    "version",
    "fetched_at",
    "elevation_m",
    "sha256",
    "cell_latitude",
    "cell_longitude",
    "withdrawal__withdrawn_at",
    "evidence__contract_version",
    "evidence__contract_sha256",
    "evidence__legacy",
    "availability__available_at",
    *(f"evidence__{name}" for name in REQUIRED_MASKS),
)


def _inventory(
    point: Point, mode: Mode, plan: tuple[HistoryItem, ...], cutoff: datetime
) -> WeatherInventory:
    keys = {(item.model, item.kind, item.window.start) for item in plan}
    hours = sorted({item.window.start for item in plan})
    rows = at_point(HostedRun.objects.filter(mode=mode, first_hour__in=hours), point).values_list(
        *_INVENTORY_FIELDS
    )
    inventory = WeatherInventory(defaultdict(list), {}, set(), set())
    for (
        run_id,
        model,
        kind,
        first_hour,
        hour_count,
        version,
        fetched_at,
        elevation_m,
        sha256,
        cell_latitude,
        cell_longitude,
        withdrawn_at,
        contract_version,
        evidence_sha256,
        legacy,
        available_at,
        *masks,
    ) in rows:
        key = (model, kind, first_hour)
        if key not in keys:
            continue
        inventory.physical[key] = max(version, inventory.physical.get(key, 0))
        if withdrawn_at is not None and withdrawn_at <= cutoff:
            inventory.withdrawn[key] = max(withdrawn_at, inventory.withdrawn.get(key, withdrawn_at))
            if kind != "single_run":
                inventory.blocked.add(key)
            continue
        if contract_version != CONTRACT_VERSION or evidence_sha256 != contract_sha256(
            mode, model, kind
        ):
            if kind != "single_run":
                inventory.blocked.add(key)
            continue
        if available_at is None or available_at > cutoff:
            inventory.pending.add(key)
            if available_at is not None:
                inventory.publication[key] = min(
                    available_at, inventory.publication.get(key, available_at)
                )
            continue
        if not legacy and not metadata_valid(cell_latitude, cell_longitude, elevation_m):
            if kind == "single_run":
                invalid = (version, fetched_at)
                inventory.invalid[key] = max(invalid, inventory.invalid.get(key, invalid))
            else:
                inventory.blocked.add(key)
            continue
        inventory.versions[key].append(
            RunSummary(
                run_id,
                Member(model),
                kind,
                first_hour,
                hour_count,
                version,
                fetched_at,
                available_at,
                elevation_m,
                sha256,
                usable_hours(masks),
            )
        )
    return inventory


def metadata_valid(latitude: float, longitude: float, elevation_m: float) -> bool:
    return (
        -90 <= latitude <= 90
        and -180 <= longitude <= 180
        and MIN_ELEVATION_M <= elevation_m < MAX_ELEVATION_M
    )


def _day_selection(
    item: HistoryItem,
    rows: tuple[RunSummary, ...],
    day: date,
    light: dict[float, dict[date, frozenset[datetime]]],
    confirmed: datetime | None,
) -> DaySelection:
    def needed(row: RunSummary) -> frozenset[datetime]:
        hours = light[row.elevation_m][day]
        if item.run_time is None:
            return frozenset(t for t in hours if item.window.start <= t < item.window.end)
        return hours

    selected = newest_complete(rows, needed)
    if selected or not rows or item.run_time is None:
        return DaySelection(selected, False)
    latest = max(rows, key=lambda row: row.version)
    missing = latest.missing(needed(latest))
    return DaySelection(
        None, can_complete(item.model, item.run_time, confirmed or latest.fetched_at, missing)
    )


def evaluate_held_weather(
    point: Point,
    mode: Mode,
    required: dict[HistoryItem, tuple[date, ...]],
    *,
    cutoff: datetime,
    zone: str,
    calculate: Callable[[Site, tuple[datetime, ...]], frozenset[datetime]] = daylight_starts,
    snapshot: Iterable[RunSummary] | None = None,
) -> dict[HistoryItem, HeldItem]:
    if not required:
        return {}
    if snapshot is None:
        inventory = _inventory(point, mode, tuple(required), cutoff)
    else:
        inventory = WeatherInventory(defaultdict(list), {}, set(), set())
        for row in snapshot:
            inventory.versions[row.member.value, row.kind, row.first_hour].append(row)
    groups = {item: (item.model, item.kind, item.window.start) for item in required}
    geometries: dict[float, set[date]] = defaultdict(set)
    for item, key in groups.items():
        for row in inventory.versions[key]:
            geometries[row.elevation_m].update(required[item])
    light = {
        altitude: daylight_by_day(
            Site(point.latitude, point.longitude, altitude), days, zone, calculate=calculate
        )
        for altitude, days in geometries.items()
    }
    state = {
        (r.model, r.kind, r.first_hour): r
        for r in HostedRunRecheck.objects.filter(
            active_contracts(mode, ""),
            latitude=coordinate_decimal(point.latitude),
            longitude=coordinate_decimal(point.longitude),
            mode=mode,
            first_hour__in={item.window.start for item in required},
        )
    }
    confirmed = {}
    if snapshot is not None:
        # A mutable receipt may already describe a confirmation from a later check.
        ids = [row.id for key in groups.values() for row in inventory.versions[key]]
        confirmed = {
            (entry["item__model"], entry["item__kind"], entry["item__first_hour"]): entry["at"]
            for entry in WeatherPurchaseAttempt.objects.filter(
                stored_run_id__in=ids,
                settled_at__lte=cutoff,
                received_at__lte=cutoff,
            )
            .values("item__model", "item__kind", "item__first_hour")
            .annotate(at=Max("armed_at"))
        }
    held = {}
    for item, key in groups.items():
        versions = tuple(inventory.versions[key])
        receipt = state.get(key)
        latest = max(versions, key=lambda row: row.version, default=None)
        effective = latest.fetched_at if latest else None
        confirmation = (
            confirmed.get(key)
            if snapshot is not None
            else (receipt.last_confirmed_fetched_at if receipt else None)
        )
        if effective and confirmation:
            effective = max(effective, confirmation)
        days = {
            day: _day_selection(item, versions, day, light, effective) for day in required[item]
        }
        invalid = inventory.invalid.get(key)
        held[item] = HeldItem(
            versions,
            days,
            inventory.physical.get(key, 0) + 1,
            key in inventory.pending,
            key in inventory.blocked,
            invalid[1] if invalid and all(row.version < invalid[0] for row in versions) else None,
            receipt,
            effective,
            inventory.publication.get(key),
            inventory.withdrawn.get(key),
        )
    return held


def usable_response(point: Point, series: ModelSeries) -> bool:
    if not metadata_valid(series.cell.latitude, series.cell.longitude, series.cell.elevation_m):
        return False
    site = Site(point.latitude, point.longitude, series.cell.elevation_m)
    daylight = daylight_starts(site, tuple(hour.start for hour in series.hours))
    return any(
        hour.start in daylight and all(hour.values[name] is not None for name in REQUIRED_VARIABLES)
        for hour in series.hours
    )


def complete_store_response(point: Point, item: HistoryItem, series: ModelSeries) -> bool:
    """Whether an open-file run has every expected daylight hour; holes fall through to the host."""
    if not metadata_valid(series.cell.latitude, series.cell.longitude, series.cell.elevation_m):
        return False
    site = Site(point.latitude, point.longitude, series.cell.elevation_m)
    daylight = daylight_starts(site, tuple(hour.start for hour in series.hours))
    first = item.window.start + LEADING_GAP[item.model]
    expected = [hour for hour in series.hours if hour.start in daylight and hour.start >= first]
    return bool(expected) and all(
        all(hour.values[name] is not None for name in REQUIRED_VARIABLES) for hour in expected
    )


@lru_cache(maxsize=4096)
def _expected_daylight_mask(
    point: tuple[float, float],
    model: Model,
    first_hour: datetime,
    hour_count: int,
    elevation_m: float,
) -> int:
    hours = tuple(first_hour + index * HOUR for index in range(hour_count))
    daylight = daylight_starts(Site(point[0], point[1], elevation_m), hours)
    first = first_hour + LEADING_GAP[model]
    return sum(1 << index for index, at in enumerate(hours) if at in daylight and at >= first)


def hosted_mask_complete(
    point: tuple[float, float],
    model: Model,
    first_hour: datetime,
    hour_count: int,
    elevation_m: float,
    masks: Iterable[str],
) -> bool:
    needed = _expected_daylight_mask(point, model, first_hour, hour_count, elevation_m)
    return bool(needed) and (usable_hours(masks) & needed) == needed


def row_daylight_mask(row: HostedRun) -> int:
    if not metadata_valid(row.cell_latitude, row.cell_longitude, row.elevation_m):
        return 0
    site = Site(float(row.latitude), float(row.longitude), row.elevation_m)
    hours = tuple(row.first_hour + i * HOUR for i in range(row.hour_count))
    daylight = daylight_starts(site, hours)
    evidence = row.evidence
    return (
        sum(1 << i for i, t in enumerate(hours) if t in daylight)
        & int(evidence.ghi_mask, 16)
        & int(evidence.dni_mask, 16)
        & int(evidence.dhi_mask, 16)
        & int(evidence.temperature_2m_mask, 16)
    )


def same_grid(a: HostedRun, b: HostedRun) -> bool:
    return (a.cell_latitude, a.cell_longitude, a.elevation_m, a.evidence.domain_evidence) == (
        b.cell_latitude,
        b.cell_longitude,
        b.elevation_m,
        b.evidence.domain_evidence,
    )


def strict_coverage_gain(candidate: HostedRun, incumbent: HostedRun) -> bool:
    if not same_grid(candidate, incumbent):
        return False
    old, new = row_daylight_mask(incumbent), row_daylight_mask(candidate)
    return (
        old != new
        and old & new == old
        and all(
            was is None or value == was
            for field in VALUE_ARRAYS
            for was, value in zip(getattr(incumbent, field), getattr(candidate, field), strict=True)
        )
    )


def at_points(points: Collection[Point]) -> RawSQL:
    # Keep both coordinates paired without planning an OR branch for every plant.
    pairs = [(coordinate_decimal(p.latitude), coordinate_decimal(p.longitude)) for p in points]
    latitudes, longitudes = zip(*pairs, strict=True)
    return RawSQL(
        "(latitude, longitude) IN (SELECT * FROM unnest(%s::numeric[], %s::numeric[]))",
        (list(latitudes), list(longitudes)),
        output_field=BooleanField(),
    )


def held_named_runs(
    runs: Collection[tuple[Model, datetime]],
    points: Collection[Point],
    now: datetime,
    *,
    mode: Mode = Mode.PAID,
    published: bool = True,
) -> dict[tuple[Model, datetime], dict[Point, int]]:
    """Which of `runs` each point holds completely at `now`, mapped to newest run id."""
    wanted = set(runs)
    if not wanted or not points:
        return {}
    rows = (
        _eligible_runs(mode, now, published=published, named=wanted)
        .filter(at_points(points))
        .order_by("-version")
        .values_list(
            "id",
            "model",
            "first_hour",
            "hour_count",
            "latitude",
            "longitude",
            "elevation_m",
            *(f"evidence__{name}" for name in REQUIRED_MASKS),
        )
    )
    held: dict[tuple[Model, datetime], dict[Point, int]] = {}
    for run_id, model, start, hours, lat, lon, elevation, *masks in rows:
        key = (Model(model), start)
        pair = (float(lat), float(lon))
        point = Point(*pair)
        if point in held.get(key, ()):
            continue
        if hosted_mask_complete(pair, key[0], start, hours, elevation, masks):
            held.setdefault(key, {})[point] = run_id
    return held
