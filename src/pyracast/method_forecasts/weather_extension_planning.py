from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from uuid import UUID
from zoneinfo import ZoneInfo

from pyracast.hosted_weather.contracts import contract_sha256
from pyracast.hosted_weather.models import (
    ArchiveFloorStatus,
    ChargeBucket,
    WeatherArchiveFloor,
    WeatherExtensionDay,
    WeatherExtensionDayStatus,
    WeatherExtensionStatus,
    WeatherFeed,
    WeatherFeedStatus,
    WeatherHistorySettings,
    WeatherPointRepairAllowance,
    WeatherPointSpend,
    WeatherService,
)
from pyracast.hosted_weather.plan import (
    DAY,
    HistoryItem,
    candidate_days,
    interval_plan,
    only_in_our_copy,
    ordinary_start,
)
from pyracast.hosted_weather.roads import primary_road
from pyracast.hosted_weather.selection import HeldItem, evaluate_held_weather
from pyracast.openmeteo.access import Mode
from pyracast.openmeteo.series import Point
from pyracast.weather_centres.country_runs import held_items, lost_items

from .weather_extension_budget import history_remaining_room, ordinary_commitments
from .weather_extension_discovery import Span, admitted_spans, days_before_named_runs_open
from .weather_feed_planning import Work, classify_purchase
from .weather_feeds import point_fields
from .weather_history_spending import month_start, next_month_start

type Floors = dict[tuple[str, str], WeatherArchiveFloor]
# While the country's copy still lacks runs that no service gives.
COPY_ASKED_AGAIN = timedelta(hours=1)


def archive_floors(mode: str, *, lock: bool = False) -> Floors:
    rows = WeatherArchiveFloor.objects.filter(mode=mode).order_by("model", "kind")
    if lock:
        rows = rows.select_for_update()
    return {(row.model, row.kind): row for row in rows}


def _items_between(
    first: date, end: date, zone: ZoneInfo, now: datetime
) -> tuple[HistoryItem, ...]:
    """Of the days before named runs only what is learnt from them, until they are calculated."""
    items = interval_plan(first, end, zone, now)
    if days_before_named_runs_open():
        return items
    return tuple(item for item in items if item.kind != "fixed_48h" and not only_in_our_copy(item))


def required_items(
    feed: WeatherFeed, spans: tuple[Span, ...], now: datetime
) -> dict[HistoryItem, tuple[date, ...]]:
    zone = ZoneInfo(feed.timezone)
    required: dict[HistoryItem, set[date]] = {}
    for first, end in spans:
        for item in _items_between(first, end, zone, now):
            if item.window.start < ordinary_start(feed.entry_first_day, zone, item.kind):
                required.setdefault(item, set()).update(
                    day for day in candidate_days(item, zone) if first <= day < end
                )
    return {item: tuple(sorted(days)) for item, days in required.items()}


def _held(
    feed: WeatherFeed, required: dict[HistoryItem, tuple[date, ...]], now: datetime
) -> dict[HistoryItem, HeldItem]:
    return evaluate_held_weather(
        Point(float(feed.latitude), float(feed.longitude)),
        Mode(feed.mode),
        required,
        cutoff=now,
        zone=feed.timezone,
    )


@dataclass(frozen=True)
class ExtensionPlan:
    held: dict[HistoryItem, HeldItem]
    work: tuple[Work, ...]
    unverified: set[date]
    excluded: set[date]
    gaps: set[date]
    pending: set[date]
    awaits_copy: bool


def _in_our_copy(
    feed: WeatherFeed, items: Iterable[HistoryItem]
) -> tuple[frozenset[HistoryItem], frozenset[HistoryItem]]:
    """Of the runs that no service gives those to read, once the country's copy has all that it can
    get, as every run that comes to a point has its past learnt anew; and those that it cannot."""
    wanted = frozenset(filter(only_in_our_copy, items))
    point = Point(float(feed.latitude), float(feed.longitude))
    held, lost = held_items(point, wanted), lost_items(point, wanted)
    return held if held | lost == wanted else frozenset(), lost


def extension_plan(
    feed: WeatherFeed, spans: tuple[Span, ...], now: datetime, floors: Floors
) -> ExtensionPlan:
    held = _held(feed, required_items(feed, spans, now), now)
    unknown: set[date] = set()
    excluded: set[date] = set()
    gaps: set[date] = set()
    pending: set[date] = set()
    work = []
    awaits_copy = False
    copied, lost = _in_our_copy(feed, (item for item, status in held.items() if not status.ready))
    for item, status in held.items():
        if status.ready:
            continue
        missing = {day for day, selection in status.days.items() if not selection.selected}
        floor = floors.get((item.model, item.kind))
        purchase = classify_purchase(feed, item, status, 4, now)
        if status.awaiting_publication:
            pending.update(missing)
        elif not purchase or item in lost:
            gaps.update(missing)
        elif item in copied:
            work.append(purchase)
        elif only_in_our_copy(item):
            pending.update(missing)
            awaits_copy = True
        elif not floor or floor.status != ArchiveFloorStatus.VERIFIED or not floor.floor_utc:
            unknown.update(missing)
        elif item.window.start.date() < floor.floor_utc:
            excluded.update(missing)
        else:
            work.append(purchase)
    return ExtensionPlan(held, tuple(work), unknown, excluded, gaps, pending, awaits_copy)


def extension_purchases(
    feed: WeatherFeed,
    spend: WeatherPointSpend,
    items: Iterable[HistoryItem],
    now: datetime,
    floors: Floors,
    *,
    own: Mapping[HistoryItem, UUID | None],
) -> dict[HistoryItem, Work]:
    """Those of the items of earlier days that are still to be bought now."""
    if spend.extension_status != WeatherExtensionStatus.ACTIVE:
        return {}
    zone = ZoneInfo(feed.timezone)
    spans = admitted_spans(point_fields(feed))
    wanted: dict[HistoryItem, tuple[date, ...]] = {}
    for item in items:
        floor = floors.get((item.model, item.kind))
        below = not floor or not floor.floor_utc or item.window.start.date() < floor.floor_utc
        if (below and not only_in_our_copy(item)) or (
            item.window.start >= ordinary_start(feed.entry_first_day, zone, item.kind)
        ):
            continue
        days = tuple(
            day
            for day in candidate_days(item, zone)
            if any(first <= day < end for first, end in spans)
        )
        if days and item in _items_between(days[0], days[-1] + DAY, zone, now):
            wanted[item] = days
    works = (
        classify_purchase(feed, item, status, 4, now, own.get(item))
        for item, status in _held(feed, wanted, now).items()
    )
    return {work.item: work for work in works if work and work.due and work.due <= now}


def extension_purchase(
    feed: WeatherFeed,
    spend: WeatherPointSpend,
    item: HistoryItem,
    now: datetime,
    floors: Floors,
    *,
    own: UUID | None = None,
) -> Work | None:
    return extension_purchases(feed, spend, (item,), now, floors, own={item: own}).get(item)


def _limited(spend: WeatherPointSpend, work: Work, month: date) -> bool:
    """Whether the point has no call left for it; what our own copy gives costs none."""
    if only_in_our_copy(work.item):
        return False
    if work.bucket == ChargeBucket.ENTRY:
        return spend.extension_limit_reached
    return spend.extension_repair_limit_month == month


def extension_delivery_items(feed: WeatherFeed, now: datetime) -> tuple[HistoryItem, ...]:
    point = point_fields(feed)
    spend = WeatherPointSpend.objects.get(**point)
    plan = extension_plan(feed, admitted_spans(point), now, archive_floors(feed.mode))
    ready = [
        w for w in plan.work if w.due and w.due <= now and not _limited(spend, w, month_start(now))
    ]
    ready.sort(key=lambda w: w.item.window.start, reverse=True)
    return tuple(w.item for w in sorted(ready, key=lambda w: w.priority))


def reconcile_days(feed: WeatherFeed, plan: ExtensionPlan, now: datetime) -> None:
    observations: dict[tuple[str, str, datetime], HeldItem] = {
        (item.model, item.kind, item.window.start): status for item, status in plan.held.items()
    }
    rows = WeatherExtensionDay.objects.filter(**point_fields(feed)).order_by(
        "model", "kind", "first_hour", "day"
    )
    for row in rows:
        status = observations.get((row.model, row.kind, row.first_hour))
        if not status or row.day not in status.days:
            continue
        selection = status.days[row.day]
        contract = contract_sha256(feed.mode, row.model, row.kind)
        if selection.selected:
            if (
                row.resolved_run_id == selection.selected.id
                and row.resolved_contract_sha256 == contract
            ):
                continue
            row.status = WeatherExtensionDayStatus.RESOLVED
            row.resolved_run_id = selection.selected.id
            row.resolved_contract_sha256 = contract
            row.resolved_at = now
        elif status.slot_blocked or (status.versions and not selection.repairable):
            if row.status == WeatherExtensionDayStatus.PERMANENT_GAP:
                continue
            row.status = WeatherExtensionDayStatus.PERMANENT_GAP
            row.resolved_run_id = None
            row.resolved_contract_sha256 = ""
            row.resolved_at = None
        elif status.withdrawn_at:
            if row.status == WeatherExtensionDayStatus.WITHDRAWN:
                continue
            row.status = WeatherExtensionDayStatus.WITHDRAWN
            row.resolved_run_id = None
            row.resolved_contract_sha256 = ""
            row.resolved_at = None
        elif row.status == WeatherExtensionDayStatus.AWAITING_PUBLICATION and status.versions:
            row.status = WeatherExtensionDayStatus.UNUSABLE_STORED
        else:
            continue
        rows.filter(pk=row.pk, last_attempt_id=row.last_attempt_id).update(
            status=row.status,
            resolved_run_id=row.resolved_run_id,
            resolved_at=row.resolved_at,
            resolved_contract_sha256=row.resolved_contract_sha256,
        )


def refresh_extension_progress(feed: WeatherFeed, now: datetime) -> None:
    point = point_fields(feed)
    spend = (
        WeatherPointSpend.objects.select_for_update()
        .filter(**point, extension_revision__gt=0)
        .first()
    )
    if not spend:
        return
    plan = extension_plan(feed, admitted_spans(point), now, archive_floors(feed.mode))
    settings = WeatherHistorySettings.objects.get(pk=1)
    ordinary = ordinary_commitments(feed, now, settings)
    month = month_start(now)
    used = (
        WeatherPointRepairAllowance.objects.filter(**point, month=month)
        .values_list("calls", flat=True)
        .first()
        or 0
    )
    paid = [w for w in plan.work if not only_in_our_copy(w.item)]
    has_entry = any(w.bucket == ChargeBucket.ENTRY for w in paid)
    has_repair = any(w.bucket == ChargeBucket.REPAIR for w in paid)
    spend.extension_limit_reached = (
        has_entry and spend.entry_calls + ordinary.local_entry >= settings.calls_per_point_entry
    )
    spend.extension_repair_limit_month = (
        month
        if has_repair and used + ordinary.local_repairs >= settings.calls_per_point_repair_month
        else None
    )
    service = WeatherService.objects.select_related("active_terms").get(
        mode=primary_road(Mode(feed.mode))
    )
    spend.extension_monthly_blocked_month = (
        month if paid and history_remaining_room(service, now) <= ordinary.total else None
    )
    spend.extension_complete_at = (
        None
        if plan.work or plan.unverified or plan.pending
        else (spend.extension_complete_at or now)
    )
    if days_before_named_runs_open():
        spend.extension_whole_at = spend.extension_complete_at
    wake = [
        status.publication_at
        for status in plan.held.values()
        if status.awaiting_publication and not status.ready and status.publication_at
    ]
    if plan.awaits_copy:
        wake.append(now + COPY_ASKED_AGAIN)
    for work in plan.work:
        limited = _limited(spend, work, month)
        if limited and work.bucket == ChargeBucket.ENTRY:
            continue
        wait = limited or spend.extension_monthly_blocked_month
        wake.append(
            max(
                work.due or now,
                next_month_start(now) if wait else now,
                spend.extension_next_attempt_at or now,
                spend.extension_next_trial_at or now,
            )
        )
    stopped = (
        feed.status == WeatherFeedStatus.STOPPED
        or spend.extension_status == WeatherExtensionStatus.STOPPED
    )
    spend.extension_next_work_at = None if stopped else min(wake, default=None)
    spend.save()
    reconcile_days(feed, plan, now)
