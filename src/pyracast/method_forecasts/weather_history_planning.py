from dataclasses import dataclass, replace
from datetime import date, datetime
from functools import cached_property

from pyracast.hosted_weather.models import RecheckCause
from pyracast.hosted_weather.plan import (
    NAMED_RUN_LOOKBACK,
    HistoryItem,
    candidate_days,
    history_horizon,
    history_plan,
    run_published_at,
)
from pyracast.hosted_weather.selection import (
    evaluate_held_weather,
)
from pyracast.metering.models import EpiasConnection
from pyracast.openmeteo.access import Mode
from pyracast.plants.models import Plant, PlantConfiguration, PlantSubmission

from .weather_history_eligibility import (
    HistorySite,
    history_site,
    initial_history_start,
    memoized_manual_days,
    meter_evidence,
)
from .weather_items import eligible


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
    candidates = candidate_days(item, scope.site.zone)
    return tuple(
        day for day in candidates if day in scope.days or (through_latest and day >= scope.last_day)
    )


def _quote(
    scope: WeatherScope,
    plan: tuple[HistoryItem, ...],
    now: datetime,
) -> WeatherHistoryQuote:
    point = scope.site.point
    mode = Mode.PAID
    through_latest = _has_current_coverage(scope, history_horizon(now))
    required = {item: _required_days(scope, item, through_latest) for item in plan}
    held = evaluate_held_weather(point, mode, required, cutoff=now, zone=scope.site.zone.key)
    deliverable = []
    ready = awaiting = 0
    deferred: list[datetime] = []
    today = now.astimezone(scope.site.zone).date()
    for item, status in held.items():
        if status.ready:
            ready += 1
            continue
        receipt = status.coordination
        if (
            receipt
            and receipt.active_claim_token
            and receipt.active_claim_expires_at
            and receipt.active_claim_expires_at > now
        ):
            deferred.append(receipt.active_claim_expires_at)
            continue
        if status.awaiting_publication or status.slot_blocked or not eligible(status, now):
            continue
        if receipt:
            if receipt.retry_after_until and receipt.retry_after_until > now:
                deferred.append(receipt.retry_after_until)
                continue
            if receipt.due_at and receipt.due_at > now:
                if receipt.cause and receipt.cause != RecheckCause.YOUNG_DEFERRAL:
                    awaiting += 1
                deferred.append(receipt.due_at)
                continue
            recovered = receipt.recovery_observed_at
            if (
                status.next_version > 1
                and recovered
                and (recovered.astimezone(scope.site.zone).date() == today)
            ):
                continue
        deliverable.append(item)
    return WeatherHistoryQuote(
        scope.first_day,
        tuple(deliverable),
        len(plan),
        ready,
        awaiting,
        deferred_until=min(deferred, default=None),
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
    plant: Plant,
    now: datetime,
    *,
    first_floor: date | None = None,
    approval: PlantSubmission | PlantConfiguration | None = None,
) -> WeatherHistoryQuote:
    site = history_site(plant, now, approval=approval, first_floor=first_floor)
    if site is None:
        return WeatherHistoryQuote()
    if first_floor is None:
        # Standalone quotes cover ordinary entry. Earlier demand has its own estimator.
        site = replace(site, first=max(site.first, initial_history_start(plant, now, site.zone)))
    evidence = meter_evidence(plant, site, now)
    days = (
        memoized_manual_days(plant, site, evidence, now, remember=approval is None)
        | evidence.expected
    )
    if not days:
        waiting = (
            evidence.connection_revision is not None
            or EpiasConnection.objects.filter(plant=plant, enabled=False).exists()
        )
        return WeatherHistoryQuote(waiting=waiting)
    return quote_scope(WeatherScope(site, days), now)


def _has_current_coverage(scope: WeatherScope, until: datetime) -> bool:
    return scope.last_day >= until.astimezone(scope.site.zone).date() - NAMED_RUN_LOOKBACK
