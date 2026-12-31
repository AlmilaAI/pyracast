from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime
from functools import lru_cache
from typing import cast
from uuid import UUID
from zoneinfo import ZoneInfo

from django.db.models import Q

from pyracast.hosted_weather.models import (
    ChargeBucket,
    HostedRunRecheck,
    RecheckCause,
    WeatherFeed,
    WeatherFeedStatus,
    WeatherHistorySettings,
    WeatherPointRepairAllowance,
    WeatherPointSpend,
)
from pyracast.hosted_weather.plan import (
    DAY,
    FIXED_PURCHASE_KINDS,
    HistoryItem,
    Kind,
    candidate_days,
    feed_entry_plan,
    forward_boundary,
    forward_published_items,
    morning_deadline,
    ordinary_start,
    run_published_at,
    serves_a_day_before,
)
from pyracast.hosted_weather.selection import HeldItem, active_contracts, evaluate_held_weather
from pyracast.local_time import local_day_bounds
from pyracast.openmeteo.access import Mode
from pyracast.openmeteo.series import HourWindow, Model, Point

from .weather_history_spending import month_start, next_month_start
from .weather_history_state import point_fields
from .weather_items import eligible

RECENT_DAYS = 30 * DAY


@dataclass(frozen=True, slots=True)
class Work:
    item: HistoryItem
    bucket: ChargeBucket
    version: int
    available_at: datetime | None
    priority: int

    @property
    def due(self) -> datetime | None:
        at = self.available_at
        run = self.item.run_time
        if at is None or run is None or at >= run + 2 * DAY:
            return at
        published = run_published_at(self.item.model, run)
        return max(at, morning_deadline(published.astimezone(UTC).date()))

    @property
    def tier(self) -> int:
        return int(self.priority >= 2)


@dataclass(frozen=True)
class FeedPlan:
    outstanding: tuple[Work, ...]
    cursor: datetime

    def deliverable(self, feed: WeatherFeed, now: datetime) -> tuple[HistoryItem, ...]:
        ready = (
            work
            for work in self.outstanding
            if (due := work.due) and due <= now and not blocked(feed, work.bucket, now)
        )
        by_date = sorted(ready, key=lambda work: work.item.window.start, reverse=True)
        return tuple(work.item for work in sorted(by_date, key=lambda work: work.priority))


def blocked(feed: WeatherFeed, bucket: ChargeBucket, now: datetime) -> bool:
    return (bucket == ChargeBucket.ENTRY and feed.entry_limit_reached) or (
        bucket == ChargeBucket.REPAIR and feed.repair_limit_month == month_start(now)
    )


def opportunity(feed: WeatherFeed, now: datetime) -> datetime:
    return local_day_bounds(now.astimezone(ZoneInfo(feed.timezone)).date(), feed.timezone)[0]


@lru_cache(maxsize=16)
def _entry(first: date, end: date, zone: ZoneInfo, opened: datetime) -> dict[HistoryItem, int]:
    return {
        item: 1 if any(day >= end - RECENT_DAYS for day in candidate_days(item, zone)) else 2
        for item in feed_entry_plan(first, end, zone, opened)
    }


def _entry_items(feed: WeatherFeed) -> dict[HistoryItem, int]:
    return _entry(
        feed.entry_first_day, feed.entry_until_day, ZoneInfo(feed.timezone), feed.opened_at
    )


def _held(
    feed: WeatherFeed, items: tuple[HistoryItem, ...], now: datetime
) -> dict[HistoryItem, HeldItem]:
    zone = ZoneInfo(feed.timezone)
    return evaluate_held_weather(
        Point(float(feed.latitude), float(feed.longitude)),
        Mode(feed.mode),
        {item: candidate_days(item, zone) for item in items},
        cutoff=now,
        zone=zone.key,
    )


def classify_purchase(
    feed: WeatherFeed,
    item: HistoryItem,
    status: HeldItem,
    priority: int,
    now: datetime,
    own: UUID | None = None,
) -> Work | None:
    if status.ready or status.slot_blocked:
        return None
    receipt = status.coordination
    if receipt and receipt.cause and receipt.cause != RecheckCause.YOUNG_DEFERRAL:
        priority = 5 if priority == 4 else 3
    elif priority == 3:
        return None
    bucket = (
        ChargeBucket.FORWARD,
        ChargeBucket.ENTRY,
        ChargeBucket.ENTRY,
        ChargeBucket.REPAIR,
        ChargeBucket.ENTRY,
        ChargeBucket.REPAIR,
    )[priority]
    due = now
    if status.awaiting_publication:
        return Work(item, bucket, status.next_version, status.publication_at, priority)
    if receipt:
        if receipt.active_claim_token != own and receipt.active_claim_expires_at:
            due = max(due, receipt.active_claim_expires_at)
        due = max(due, receipt.retry_after_until or now, receipt.due_at or now)
    if status.next_version > 1 or status.invalid_fetched_at:
        today = now.astimezone(ZoneInfo(feed.timezone)).date()
        start, end = local_day_bounds(today, feed.timezone)
        if not eligible(status, start):
            if not eligible(status, end):
                return None
            due = max(due, end)
        if (
            receipt
            and receipt.cause != RecheckCause.WITHDRAWN_REPAIR
            and receipt.recovery_observed_at
            and receipt.recovery_observed_at >= start
        ):
            due = max(due, end)
    return Work(item, bucket, status.next_version, due, priority)


def _purchase_priority(feed: WeatherFeed, item: HistoryItem, now: datetime) -> int:
    if not feed.entry_complete_at and item in _entry_items(feed):
        return _entry_items(feed)[item]
    if item.run_time:
        published = run_published_at(item.model, item.run_time)
        if feed.forward_cursor < published <= now and forward_published_items(
            published - datetime.resolution, published
        ) == ((published, item),):
            return 0
    return 3


def pending_purchases(
    feed: WeatherFeed,
    items: tuple[HistoryItem, ...],
    now: datetime,
    *,
    own: Mapping[HistoryItem, UUID | None],
) -> dict[HistoryItem, Work]:
    """Those of the items that are still to be bought now."""
    priorities = {item: _purchase_priority(feed, item, now) for item in items}
    held = _held(feed, items, now)
    repairs = _repairs(feed) if 3 in priorities.values() else {}
    works = (
        classify_purchase(feed, item, held[item], priority, now, own.get(item))
        for item, priority in priorities.items()
        if priority != 3 or item in repairs
    )
    return {work.item: work for work in works if work and work.due and work.due <= now}


def pending_purchase(
    feed: WeatherFeed, item: HistoryItem, now: datetime, *, own: UUID | None = None
) -> Work | None:
    return pending_purchases(feed, (item,), now, own={item: own}).get(item)


def _repairs(feed: WeatherFeed) -> dict[HistoryItem, int]:
    zone = ZoneInfo(feed.timezone)
    rows = HostedRunRecheck.objects.filter(
        active_contracts(Mode(feed.mode), ""),
        Q(
            kind__in=FIXED_PURCHASE_KINDS,
            first_hour__gte=ordinary_start(feed.entry_first_day, zone, "fixed_24h"),
        )
        | Q(
            kind="single_run",
            first_hour__gte=ordinary_start(feed.entry_first_day, zone, "single_run"),
        ),
        **point_fields(feed),
        due_at__isnull=False,
    ).exclude(cause__in=("", RecheckCause.YOUNG_DEFERRAL))
    return {
        HistoryItem(
            Model(model),
            cast(Kind, kind),
            at if kind == "single_run" else None,
            HourWindow(at, at + (3 if kind == "single_run" else 1) * DAY),
        ): 3
        for model, kind, at in rows.values_list("model", "kind", "first_hour").order_by("pk")
    }


def feed_plan(feed: WeatherFeed, now: datetime) -> FeedPlan:
    forward = forward_published_items(feed.forward_cursor, now)
    priorities = {item: 0 for _, item in reversed(forward)}
    if not feed.entry_complete_at:
        priorities.update(_entry_items(feed))
    priorities.update(_repairs(feed))
    held = _held(feed, tuple(priorities), now)
    work = tuple(
        result
        for item, priority in priorities.items()
        if (result := classify_purchase(feed, item, held[item], priority, now))
    )
    cursor = feed.forward_cursor
    waiting = {w.item for w in work if w.bucket == ChargeBucket.FORWARD}
    for at, item in forward:
        if item in waiting:
            break
        cursor = at
    return FeedPlan(work, cursor)


def delivery_items(feed: WeatherFeed, now: datetime) -> tuple[HistoryItem, ...]:
    return feed_plan(feed, now).deliverable(feed, now)


def compute_next_work_at(feed: WeatherFeed, plan: FeedPlan, now: datetime) -> tuple[datetime, int]:
    floor = max(now, feed.next_attempt_at or now, feed.next_trial_at or now)
    wake = (max(floor, forward_boundary(now)[1]), 0)
    for work in plan.outstanding:
        if (due := work.due) is None:
            continue
        if blocked(feed, work.bucket, now):
            if work.bucket == ChargeBucket.ENTRY:
                continue
            due = max(due, next_month_start(now))
        wake = min(wake, (max(floor, due), work.tier))
    return wake


def count_remaining_entry(feed: WeatherFeed, now: datetime) -> int:
    return sum(w.bucket == ChargeBucket.ENTRY for w in feed_plan(feed, now).outstanding)


def _waits_for_its_checks(item: HistoryItem, now: datetime) -> bool:
    """Whether the morning of its publication, which collects a run as well, is not over yet."""
    if item.run_time is None:
        return False
    published = run_published_at(item.model, item.run_time)
    return now < morning_deadline(published.astimezone(UTC).date())


def past_days_may_begin(feed: WeatherFeed, now: datetime) -> bool:
    """Whether an entry that is not complete lacks only runs that wait for the checks of this
    morning and that no day before today reads."""
    zone = ZoneInfo(feed.timezone)
    today = now.astimezone(zone).date()
    held_back = {
        item
        for item in _entry_items(feed)
        if _waits_for_its_checks(item, now) and not serves_a_day_before(today, item, zone)
    }
    if feed.entry_remaining_items is None or feed.entry_remaining_items > len(held_back):
        return False
    return all(
        work.item in held_back
        for work in feed_plan(feed, now).outstanding
        if work.bucket == ChargeBucket.ENTRY
    )


def ordinary_repairs(feed: WeatherFeed, now: datetime) -> tuple[Work, ...]:
    items = tuple(_repairs(feed))
    held = _held(feed, items, now)
    return tuple(
        work for item in items if (work := classify_purchase(feed, item, held[item], 3, now))
    )


def refresh_progress(feed: WeatherFeed, now: datetime) -> None:
    plan = feed_plan(feed, now)
    feed.forward_cursor = plan.cursor
    entries = [w for w in plan.outstanding if w.bucket == ChargeBucket.ENTRY]
    if not feed.recent_entry_complete_at and not any(w.tier == 0 for w in entries):
        feed.recent_entry_complete_at = now
    if not feed.entry_complete_at and not entries:
        feed.entry_complete_at = now
    feed.entry_remaining_items = 0 if feed.entry_complete_at else len(entries)
    month = month_start(now)
    settings = WeatherHistorySettings.objects.get(pk=1)
    point = point_fields(feed)
    feed.entry_limit_reached = (
        bool(entries)
        and WeatherPointSpend.objects.filter(
            **point, entry_calls__gte=settings.calls_per_point_entry
        ).exists()
    )
    repairs = any(
        w.bucket == ChargeBucket.REPAIR and w.due and w.due <= now for w in plan.outstanding
    )
    feed.repair_limit_month = (
        month
        if repairs
        and WeatherPointRepairAllowance.objects.filter(
            **point, month=month, calls__gte=settings.calls_per_point_repair_month
        ).exists()
        else None
    )
    if feed.status == WeatherFeedStatus.STOPPED:
        feed.next_work_at = feed.next_work_tier = None
    else:
        feed.next_work_at, feed.next_work_tier = compute_next_work_at(feed, plan, now)
