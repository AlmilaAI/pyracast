from dataclasses import dataclass, replace
from datetime import date, datetime
from functools import cached_property
from uuid import UUID

from pyracast.hosted_weather.completeness import SETTLED_AFTER
from pyracast.hosted_weather.models import RecheckCause, WeatherHistoryLoad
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
from pyracast.hosted_weather.selection import (
    HeldItem,
    evaluate_held_weather,
)
from pyracast.metering.models import EpiasConnection
from pyracast.openmeteo.access import Mode
from pyracast.openmeteo.series import HOUR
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
class PendingPurchase:
    item: HistoryItem
    version: int
    recheck: bool = False


@dataclass(frozen=True, slots=True)
class _PendingSelection:
    deliverable: list[PendingPurchase]
    ready: int
    retry_at: datetime | None
    deferred_count: int
    pending_publication_count: int
    awaiting_recheck: int = 0
    deferred_until: datetime | None = None

    @property
    def outstanding(self) -> bool:
        return bool(self.deliverable or self.pending_publication_count or self.retry_at)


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


def _eligible(held: HeldItem, before: datetime) -> bool:
    receipt = held.coordination
    if held.invalid_fetched_at is not None:
        if not receipt or not receipt.due_at:
            return False
        if held.invalid_fetched_at - receipt.first_hour < SETTLED_AFTER:
            return (
                receipt.cause == RecheckCause.YOUNG_DEFERRAL
                and receipt.due_at > held.invalid_fetched_at
            )
        return bool(
            receipt.cause != RecheckCause.YOUNG_DEFERRAL
            and receipt.recorded_at
            and receipt.recorded_at >= held.invalid_fetched_at
        )
    if held.buyable(before):
        return True
    return bool(
        receipt
        and receipt.cause
        and receipt.cause != RecheckCause.YOUNG_DEFERRAL
        and receipt.recorded_at
        and held.effective_fetched_at
        and receipt.recorded_at >= held.effective_fetched_at
    )


def _select_pending(
    scope: WeatherScope,
    plan: tuple[HistoryItem, ...],
    now: datetime,
    *,
    load: WeatherHistoryLoad | None,
    own: UUID | None = None,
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
    deliverable = []
    ready = young = publishing = awaiting = 0
    retries: list[datetime] = []
    deferred: list[datetime] = []
    today = now.astimezone(scope.site.zone).date()
    for item, status in held.items():
        if status.ready:
            ready += 1
            continue
        receipt = status.coordination
        if (
            receipt
            and receipt.active_claim_token != own
            and receipt.active_claim_expires_at
            and receipt.active_claim_expires_at > now
        ):
            retries.append(receipt.active_claim_expires_at)
            continue
        if status.awaiting_publication:
            publishing += 1
            continue
        if status.slot_blocked or not _eligible(status, before):
            continue
        recheck = False
        if receipt:
            if receipt.retry_after_until and receipt.retry_after_until > now:
                retries.append(receipt.retry_after_until)
                continue
            recheck = bool(receipt.cause and receipt.cause != RecheckCause.YOUNG_DEFERRAL)
            if receipt.due_at and receipt.due_at > now:
                if recheck:
                    awaiting += 1
                else:
                    young += 1
                deferred.append(receipt.due_at)
                continue
            recovered = receipt.recovery_observed_at
            if (
                status.next_version > 1
                and recovered
                and (
                    recovered.astimezone(scope.site.zone).date() == today
                    or (load and recovered >= load.created_at)
                )
            ):
                continue
        deliverable.append(PendingPurchase(item, status.next_version, recheck))
    return _PendingSelection(
        deliverable=deliverable,
        ready=ready,
        retry_at=min(retries, default=None),
        deferred_count=young,
        pending_publication_count=publishing,
        awaiting_recheck=awaiting,
        deferred_until=min((*deferred, *retries), default=None),
    )


def _quote(
    scope: WeatherScope, plan: tuple[HistoryItem, ...], now: datetime
) -> WeatherHistoryQuote:
    selection = _select_pending(scope, plan, now, load=None)
    return WeatherHistoryQuote(
        scope.first_day,
        tuple(purchase.item for purchase in selection.deliverable),
        len(plan),
        selection.ready,
        selection.awaiting_recheck,
        deferred_until=selection.deferred_until,
    )


def quote_scope(scope: WeatherScope, now: datetime) -> WeatherHistoryQuote:
    first = scope.first_day
    if first is None:
        return WeatherHistoryQuote()
    until = history_horizon(now)
    plan = _eligible_items(
        scope, first, until, now, through_latest=_has_current_coverage(scope, until)
    )
    return _quote(scope, plan, now)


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
    return quote_scope(WeatherScope(site, days), now)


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
    scope: WeatherScope,
    load: WeatherHistoryLoad,
    item: HistoryItem,
    now: datetime,
    *,
    own: UUID | None = None,
) -> PendingPurchase | None:
    selection = _select_pending(scope, (item,), now, load=load, own=own)
    return selection.deliverable[0] if selection.deliverable else None


def remaining_work(
    scope: WeatherScope, load: WeatherHistoryLoad, now: datetime, first: date
) -> _PendingSelection:
    plan = _eligible_items(
        scope, first, load.until, load.created_at, through_latest=_extends_to_horizon(scope, load)
    )
    return _select_pending(scope, plan, now, load=load)


def _recent_start(scope: WeatherScope, load: WeatherHistoryLoad) -> date:
    return max(load.first_day, load.until.astimezone(scope.site.zone).date() - RECENT_DAYS)


def has_recent_weather(load: WeatherHistoryLoad, plant: Plant, now: datetime) -> bool:
    scope = delivery_scope(load, plant, now)
    return bool(
        scope
        and scope.days
        and remaining_work(scope, load, now, _recent_start(scope, load)).deliverable
    )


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
    remaining = (p.item for p in remaining_work(scope, load, now, load.first_day).deliverable)
    newest = sorted(remaining, key=lambda item: item.window.start, reverse=True)
    return (
        *[item for item in newest if item in recent],
        *[item for item in newest if item not in recent],
    )
