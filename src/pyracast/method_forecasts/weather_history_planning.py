from collections.abc import Iterable
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime
from functools import cached_property
from typing import cast

from pyracast.hosted_weather.completeness import SETTLED_AFTER
from pyracast.hosted_weather.models import HostedRunRecheck, WeatherHistoryLoad
from pyracast.hosted_weather.plan import (
    EVENING_MODELS,
    NAMED_RUN_LOOKBACK,
    HistoryItem,
    history_horizon,
    history_plan,
    is_history_purchase,
    run_published_at,
)
from pyracast.hosted_weather.points import coordinate_decimal
from pyracast.hosted_weather.rechecks import HISTORY_RECHECK_INTERVAL
from pyracast.hosted_weather.selection import (
    SetAsideEntry,
    active_contracts,
    evaluate_held_weather,
    history_item_key,
    marker_time,
)
from pyracast.metering.models import EpiasConnection
from pyracast.openmeteo.access import Mode
from pyracast.openmeteo.series import HOUR, Point
from pyracast.plants.models import Plant, PlantConfiguration, PlantSubmission

from .weather_history_eligibility import (
    DAY,
    HistorySite,
    history_site,
    manual_days,
    memoized_manual_days,
    meter_evidence,
)

RECENT_DAYS = 30 * DAY
type ItemKey = tuple[str, str, datetime]


@dataclass(frozen=True)
class WeatherScope:
    site: HistorySite
    days: frozenset[date]

    @cached_property
    def last_day(self) -> date:
        return max(self.days)

    @property
    def first_day(self) -> date | None:
        return min(self.days, default=None)


@dataclass(frozen=True, slots=True)
class WeatherHistoryQuote:
    first_day: date | None = None
    keys: tuple[HistoryItem, ...] = ()
    total: int = 0
    ready: int = 0
    awaiting_recheck: int = 0
    waiting: bool = False
    deferred_until: datetime | None = None

    @property
    def planned(self) -> int:
        return len(self.keys)


@dataclass(frozen=True, slots=True)
class _Markers:
    deferred: dict[str, datetime]
    recovery: set[str]
    recheck: dict[str, datetime]


@dataclass(frozen=True, slots=True)
class PendingPurchase:
    item: HistoryItem
    version: int
    recheck: bool = False


@dataclass(frozen=True, slots=True)
class _PendingSelection:
    deliverable: list[PendingPurchase]
    ready: int
    awaiting_recheck: int = 0
    deferred_until: datetime | None = None


def _item_key(item: HistoryItem) -> ItemKey:
    return item.model, item.kind, item.window.start


def _merge_latest(deadlines: dict[str, datetime], key: str, until: datetime | None) -> None:
    if until is not None:
        deadlines[key] = max(deadlines.get(key, until), until)


def _scope_markers(
    plant_id: int,
    scope: WeatherScope,
    mode: Mode,
    now: datetime,
    load: WeatherHistoryLoad | None,
    *,
    only_key: str | None,
) -> _Markers:
    point = scope.site.point
    previous = WeatherHistoryLoad.objects.filter(
        plant_id=plant_id,
        latitude=coordinate_decimal(point.latitude),
        longitude=coordinate_decimal(point.longitude),
        mode=mode,
    ).exclude(set_aside={})
    if only_key is not None:
        previous = previous.filter(set_aside__has_key=only_key)
    today = now.astimezone(scope.site.zone).date()
    deferred: dict[str, datetime] = {}
    recovery: set[str] = set()
    recheck: dict[str, datetime] = {}
    for identifier, markers in previous.values_list("pk", "set_aside"):
        same_load = load is not None and load.pk == identifier
        for key, entry in cast(dict[str, SetAsideEntry], markers).items():
            _merge_latest(deferred, key, marker_time(entry.get("deferred_until")))
            _merge_latest(recheck, key, marker_time(entry.get("recheck_at")))
            if (attempt := marker_time(entry.get("recovered_at"))) is not None and (
                same_load or attempt.astimezone(scope.site.zone).date() == today
            ):
                recovery.add(key)
    return _Markers(deferred, recovery, recheck)


def _named_rechecks(
    items: Iterable[HistoryItem], point: Point, mode: Mode
) -> dict[ItemKey, datetime]:
    named = {item.window.start for item in items if item.run_time is not None}
    if not named:
        return {}
    rows = HostedRunRecheck.objects.filter(
        active_contracts(mode, ""),
        latitude=coordinate_decimal(point.latitude),
        longitude=coordinate_decimal(point.longitude),
        mode=mode,
        first_hour__in=named,
    ).values_list("model", "kind", "first_hour", "recorded_at")
    return {
        (model, kind, first_hour): recorded_at.astimezone(UTC) + HISTORY_RECHECK_INTERVAL
        for model, kind, first_hour, recorded_at in rows
    }


def _eligible_items(
    scope: WeatherScope, first: date, until: datetime, as_of: datetime, *, through_latest: bool
) -> tuple[HistoryItem, ...]:
    return tuple(
        item
        for item in history_plan(first, scope.site.zone, until)
        if item.window.start <= until
        and _covered_and_published(scope, item, as_of, through_latest=through_latest)
    )


def _covered_and_published(
    scope: WeatherScope, item: HistoryItem, as_of: datetime, *, through_latest: bool
) -> bool:
    return bool(_required_days(scope, item, through_latest)) and (
        item.run_time is None or run_published_at(item.model, item.run_time) <= as_of
    )


def _required_days(
    scope: WeatherScope, item: HistoryItem, through_latest: bool
) -> tuple[date, ...]:
    start = item.window.start
    candidates: tuple[date, ...]
    if item.run_time is None:
        candidates = tuple(
            dict.fromkeys(
                at.astimezone(scope.site.zone).date() for at in (start, item.window.end - HOUR)
            )
        )
    else:
        # The morning gate for evening models precedes their midnight run's publication.
        first_offset = 1 if start.hour == 18 or item.model in EVENING_MODELS else 0
        candidates = tuple(
            start.date() + i * DAY for i in range(first_offset, NAMED_RUN_LOOKBACK.days + 1)
        )
    return tuple(
        day for day in candidates if day in scope.days or (through_latest and day >= scope.last_day)
    )


def _select_pending(
    scope: WeatherScope,
    plant_id: int,
    plan: tuple[HistoryItem, ...],
    now: datetime,
    *,
    load: WeatherHistoryLoad | None,
) -> _PendingSelection:
    point = scope.site.point
    mode = Mode.PAID if load is None else Mode(load.mode)
    before = now if load is None else load.created_at
    through_latest = (
        _has_current_coverage(scope, history_horizon(now))
        if load is None
        else _extends_to_horizon(scope, load)
    )
    required = {item: _required_days(scope, item, through_latest) for item in plan}
    held = evaluate_held_weather(point, mode, required, cutoff=now, zone=scope.site.zone.key)
    ready = sum(status.ready for status in held.values())
    missing = [
        item
        for item, status in held.items()
        if not status.ready and not status.awaiting_publication and not status.slot_blocked
    ]
    named_rechecks = _named_rechecks(missing, point, mode)
    pending = [
        (item, held[item].next_version)
        for item in missing
        if held[item].buyable(before)
        or held[item].invalid_fetched_at is not None
        or (
            _item_key(item) in named_rechecks
            and (latest := held[item].latest) is not None
            and latest.fetched_at <= named_rechecks[_item_key(item)] - HISTORY_RECHECK_INTERVAL
        )
    ]
    if not pending:
        return _PendingSelection([], ready)
    only_key = history_item_key(pending[0][0]) if len(pending) == 1 else None
    markers = _scope_markers(plant_id, scope, mode, now, load, only_key=only_key)
    deliverable = []
    awaiting_recheck = 0
    deferred: list[datetime] = []
    for item, version in pending:
        identity = history_item_key(item)
        recheck_at = (
            markers.recheck.get(identity)
            if item.run_time is None
            else named_rechecks.get(_item_key(item))
        )
        deadline = markers.deferred.get(identity)
        invalid_at = held[item].invalid_fetched_at
        if invalid_at is not None:
            # Invalid metadata alone never authorizes a new purchase.
            if invalid_at - item.window.start < SETTLED_AFTER:
                if deadline is None or deadline <= invalid_at:
                    continue
            elif recheck_at is None or recheck_at - HISTORY_RECHECK_INTERVAL < invalid_at:
                continue
        if recheck_at is not None and recheck_at > now:
            awaiting_recheck += 1
            deferred.append(max(markers.deferred.get(identity, recheck_at), recheck_at))
        elif deadline is not None and deadline > now:
            deferred.append(deadline)
        elif version == 1 or identity not in markers.recovery:
            deliverable.append(PendingPurchase(item, version, recheck=recheck_at is not None))
    return _PendingSelection(deliverable, ready, awaiting_recheck, min(deferred, default=None))


def _quote(
    scope: WeatherScope, plant_id: int, plan: tuple[HistoryItem, ...], now: datetime
) -> WeatherHistoryQuote:
    selection = _select_pending(scope, plant_id, plan, now, load=None)
    return WeatherHistoryQuote(
        scope.first_day,
        tuple(purchase.item for purchase in selection.deliverable),
        len(plan),
        selection.ready,
        selection.awaiting_recheck,
        deferred_until=selection.deferred_until,
    )


def quote_scope(scope: WeatherScope, plant_id: int, now: datetime) -> WeatherHistoryQuote:
    first = scope.first_day
    if first is None:
        return WeatherHistoryQuote()
    until = history_horizon(now)
    plan = _eligible_items(
        scope, first, until, now, through_latest=_has_current_coverage(scope, until)
    )
    return _quote(scope, plant_id, plan, now)


def quote_weather_history(
    plant: Plant, now: datetime, *, approval: PlantSubmission | PlantConfiguration | None = None
) -> WeatherHistoryQuote:
    site = history_site(plant, now, approval=approval)
    if site is None:
        return WeatherHistoryQuote()
    evidence = meter_evidence(plant, site, now)
    days = manual_days(plant, site, evidence, now) | evidence.expected
    if not days:
        waiting = (
            evidence.connection_revision is not None
            or EpiasConnection.objects.filter(plant=plant, enabled=False).exists()
        )
        return WeatherHistoryQuote(waiting=waiting)
    return quote_scope(WeatherScope(site, days), plant.pk, now)


def delivery_scope(
    load: WeatherHistoryLoad,
    plant: Plant,
    now: datetime,
    *,
    remember_meter_days: bool = False,
) -> WeatherScope | None:
    site = history_site(plant, now, through=load.until)
    if site is None or (
        site.revision,
        coordinate_decimal(site.point.latitude),
        coordinate_decimal(site.point.longitude),
    ) != (load.region_revision, load.latitude, load.longitude):
        return None
    pinned_local_day = load.until.astimezone(site.zone).date()
    scoped_site = replace(site, today=pinned_local_day)
    evidence = meter_evidence(plant, scoped_site, now)
    pinned = frozenset(load.production_days)
    if pinned and pinned <= evidence.expected:
        return WeatherScope(site, pinned)
    available_days = (
        memoized_manual_days(plant, scoped_site, evidence, now, remember=remember_meter_days)
        | evidence.expected
    )
    days = frozenset(day for day in available_days if day >= load.first_day)
    if not days and evidence.connection_revision is None:
        return None
    return WeatherScope(site, days & pinned if pinned else days)


def _has_current_coverage(scope: WeatherScope, until: datetime) -> bool:
    local_horizon = until.astimezone(scope.site.zone).date()
    return scope.last_day >= local_horizon - NAMED_RUN_LOOKBACK


def _extends_to_horizon(scope: WeatherScope, load: WeatherHistoryLoad) -> bool:
    return _has_current_coverage(scope, load.until) and (
        not load.production_days or max(load.production_days) in scope.days
    )


def item_in_scope(scope: WeatherScope, load: WeatherHistoryLoad, item: HistoryItem) -> bool:
    return bool(
        scope.days
        and is_history_purchase(item, load.first_day, scope.site.zone, load.until)
        and _covered_and_published(
            scope, item, load.created_at, through_latest=_extends_to_horizon(scope, load)
        )
    )


def pending_purchase(
    scope: WeatherScope, load: WeatherHistoryLoad, item: HistoryItem, now: datetime
) -> PendingPurchase | None:
    selection = _select_pending(scope, load.plant_id, (item,), now, load=load)
    return selection.deliverable[0] if selection.deliverable else None


def _remaining(
    scope: WeatherScope, load: WeatherHistoryLoad, now: datetime, first: date
) -> tuple[HistoryItem, ...]:
    plan = _eligible_items(
        scope, first, load.until, load.created_at, through_latest=_extends_to_horizon(scope, load)
    )
    selection = _select_pending(scope, load.plant_id, plan, now, load=load)
    return tuple(purchase.item for purchase in selection.deliverable)


def _recent_start(scope: WeatherScope, load: WeatherHistoryLoad) -> date:
    return max(load.first_day, load.until.astimezone(scope.site.zone).date() - RECENT_DAYS)


def has_recent_weather(load: WeatherHistoryLoad, plant: Plant, now: datetime) -> bool:
    scope = delivery_scope(load, plant, now)
    return bool(scope and scope.days and _remaining(scope, load, now, _recent_start(scope, load)))


def delivery_items(
    load: WeatherHistoryLoad, plant: Plant, now: datetime
) -> tuple[HistoryItem, ...]:
    scope = delivery_scope(load, plant, now)
    if scope is None or not scope.days:
        return ()
    recent = set(
        _eligible_items(
            scope,
            _recent_start(scope, load),
            load.until,
            load.created_at,
            through_latest=_extends_to_horizon(scope, load),
        )
    )
    remaining = _remaining(scope, load, now, load.first_day)
    newest = sorted(remaining, key=lambda item: item.window.start, reverse=True)
    return (
        *[item for item in newest if item in recent],
        *[item for item in newest if item not in recent],
    )
