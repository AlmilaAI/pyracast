from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from math import ceil

from pyracast.background.deadlines import DISPATCH_POLL_SECONDS
from pyracast.hosted_weather.capacity import history_guard
from pyracast.hosted_weather.models import (
    ChargeBucket,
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
from pyracast.hosted_weather.plan import DAY, forward_published_items, only_in_our_copy
from pyracast.hosted_weather.roads import primary_road, roads_in_use, weather_refusal
from pyracast.openmeteo.access import Mode, Road
from pyracast.update_clock import update_windows

from .weather_extension_budget import history_remaining_room, ordinary_commitments
from .weather_extension_discovery import Span, admitted_spans, before_the_entry, union_spans
from .weather_extension_planning import archive_floors, extension_plan
from .weather_feed_planning import Work
from .weather_feeds import PointFields, active_feeds
from .weather_history_delivery import DAYS_A_REQUEST, SLICE_CALLS
from .weather_history_spending import (
    MONTH_END_GUARD,
    STORE_HISTORY_DAYS,
    month_start,
    next_month_start,
    open_file_items,
)

# One request of a turn with the work around it, rounded up.
CALL_SECONDS = 1.0


@dataclass(frozen=True)
class PointExtensionEstimate:
    days_wanted: int = 0
    days_already_held: int = 0
    days_bought: int = 0
    days_usable: int = 0
    days_left: int = 0
    days_failed: int = 0
    days_permanent_gap: int = 0
    days_unverified_floor: int = 0
    days_below_floor: int = 0
    days_held_no_feed: int = 0
    days_held_ambiguous: int = 0
    repairs: int = 0
    marginal_calls: int = 0
    admissible_calls: int = 0
    deferred_calls: int = 0
    monthly_deferred_calls: int = 0
    eta_status: str = "zero"
    estimated_days_to_finish: int | None = 0
    eta_reason: str = ""
    extension_revision: int = 0
    archive_floor_revisions: tuple[tuple[str, str, int], ...] = ()
    claimed_calls: int = 0


def _requests(feed: WeatherFeed, work: Iterable[Work], now: datetime) -> list[Work]:
    """The first item of each request that a turn makes: runs of our own copy and of the open
    files need none, and the free service gives following days of a fixed lead together."""
    asked = [one for one in work if not only_in_our_copy(one.item)]
    mode = Mode(feed.mode)
    if primary_road(mode) != Road.FREE:
        return asked
    if Road.STORE in roads_in_use(mode):
        filed = open_file_items(feed, [one.item for one in asked], now - STORE_HISTORY_DAYS)
        asked = [one for one in asked if one.item not in filed]
    requests = []
    together: dict[tuple[str, str, str], tuple[datetime, int]] = {}
    for one in sorted(asked, key=lambda one: one.item.window.start):
        product = one.item.model, one.item.kind, one.bucket
        end, days = together.get(product, (None, 0))
        if one.item.run_time or end != one.item.window.start or days == DAYS_A_REQUEST:
            requests.append(one)
            days = 0
        together[product] = one.item.window.end, days + 1
    return requests


def simulated_arrivals(
    start: datetime,
    calls: int,
    *,
    monthly: int,
    committed: int,
    points: int,
    rotation: int,
    earliest: datetime,
    repair_calls: int = 0,
    repair_room: int = 0,
    repair_limit: int = 0,
) -> tuple[datetime, ...]:
    cursor = start.astimezone(UTC)
    until = next_month_start(cursor)
    stop = cursor.replace(year=cursor.year + 3, day=min(cursor.day, 28))
    arrivals: list[datetime] = []
    room = max(0, monthly - committed)
    debt = max(0, committed - monthly)
    turn = timedelta(seconds=rotation * (SLICE_CALLS * CALL_SECONDS + DISPATCH_POLL_SECONDS))
    while len(arrivals) < calls and cursor < stop:
        if cursor >= until:
            until = next_month_start(cursor)
            repair_room = repair_limit
            reserved = (
                points * len(forward_published_items(cursor, until - datetime.resolution)) + debt
            )
            room = max(0, monthly - reserved)
            debt = max(0, reserved - monthly)
        if not room or (len(arrivals) >= calls - repair_calls and not repair_room):
            cursor = until
            continue
        if cursor < earliest:
            cursor = min(until, earliest)
            continue
        if cursor + turn >= until - MONTH_END_GUARD:
            cursor = until
            continue
        if windows := update_windows(cursor, turn):
            cursor = windows[-1][1] + timedelta(seconds=1)
            continue
        entry = max(0, calls - repair_calls - len(arrivals))
        take = min(calls - len(arrivals), SLICE_CALLS, room, entry + repair_room)
        repair_room -= max(0, take - entry)
        cursor += turn
        arrivals.extend([cursor] * take)
        room -= min(room, take * rotation)
    return tuple(arrivals)


def estimate_point_weather(
    point: PointFields,
    now: datetime,
    *,
    proposed_spans: tuple[Span, ...] = (),
    held_no_feed: bool = False,
    held_ambiguous_days: int = 0,
    opening: WeatherFeed | None = None,
    private: bool = False,
) -> PointExtensionEstimate:
    feed = active_feeds().filter(**point).first() or opening
    spans = union_spans((*(() if private else admitted_spans(point)), *proposed_spans))
    if feed:
        spans = before_the_entry(feed, spans)
    wanted = sum((b - a).days for a, b in spans)
    if not feed or held_no_feed or not wanted:
        held = wanted + held_ambiguous_days
        return PointExtensionEstimate(
            days_wanted=held,
            days_left=held,
            days_held_no_feed=wanted,
            days_held_ambiguous=held_ambiguous_days,
            eta_status="unavailable" if held else "zero",
            estimated_days_to_finish=None if held else 0,
            eta_reason="no_feed" if wanted else "ambiguous" if held else "",
        )
    spend = WeatherPointSpend.objects.filter(**point).first() or WeatherPointSpend(**point)
    floors = archive_floors(feed.mode)
    plan = extension_plan(feed, spans, now, floors)
    missing = {
        day
        for status in plan.held.values()
        for day, choice in status.days.items()
        if not choice.selected
    }
    rows = WeatherExtensionDay.objects.filter(**point)
    failed = (
        set(
            rows.exclude(
                status__in=(
                    WeatherExtensionDayStatus.AWAITING_PUBLICATION,
                    WeatherExtensionDayStatus.RESOLVED,
                    WeatherExtensionDayStatus.PERMANENT_GAP,
                )
            ).values_list("day", flat=True)
        )
        & missing
    )
    bought = set(
        rows.filter(
            status=WeatherExtensionDayStatus.RESOLVED, last_attempt__stored_run__isnull=False
        ).values_list("day", flat=True)
    )
    days = {a + i * DAY for a, b in spans for i in range((b - a).days)}
    usable = days - missing
    settings = WeatherHistorySettings.objects.filter(pk=1).first() or WeatherHistorySettings()
    service = WeatherService.objects.select_related("active_terms").get(
        mode=primary_road(Mode(feed.mode))
    )
    ordinary = ordinary_commitments(feed, now, settings)
    local = ordinary.local_entry if feed.pk else feed.entry_remaining_items or 0
    entry_room = max(0, settings.calls_per_point_entry - spend.entry_calls - local)
    used = (
        WeatherPointRepairAllowance.objects.filter(**point, month=month_start(now))
        .values_list("calls", flat=True)
        .first()
        or 0
    )
    repair_room = max(0, settings.calls_per_point_repair_month - used - ordinary.local_repairs)
    terms = service.active_terms
    limit = min(settings.calls_per_month, history_guard(terms)) if terms else 0
    available = history_remaining_room(service, now)
    commitments = ordinary.total + max(0, limit - available)
    points = ordinary.points
    if not feed.pk:
        commitments += local + len(
            forward_published_items(now, next_month_start(now) - datetime.resolution)
        )
        points += 1
    room = max(0, limit - commitments)
    claimed = {
        item
        for item, status in plan.held.items()
        if status.coordination and status.coordination.active_claim_token
    }
    work = _requests(feed, (w for w in plan.work if w.item not in claimed), now)
    calls = len(work)
    repairs = sum(w.bucket == ChargeBucket.REPAIR for w in work)
    entries = calls - repairs
    fundable = min(entries, entry_room) + min(repairs, repair_room)
    admissible = min(room, fundable)
    eta: int | None = None
    status_name = "unavailable"
    reason = ""
    if (
        spend.extension_status == WeatherExtensionStatus.STOPPED
        or feed.status == WeatherFeedStatus.STOPPED
        or weather_refusal(Mode(feed.mode))
    ):
        status_name = "stopped"
        admissible = 0
    elif entries > entry_room:
        status_name = "lifetime_exhausted"
    elif plan.unverified or plan.pending or held_ambiguous_days or claimed:
        reason = (
            "unverified" if plan.unverified else "ambiguous" if held_ambiguous_days else "waiting"
        )
    elif plan.gaps or plan.excluded:
        status_name = "permanent_gap"
    elif not calls:
        status_name = "zero"
        eta = 0
    else:
        earliest = max(
            now,
            service.rate_limited_until or now,
            spend.extension_next_attempt_at or now,
            spend.extension_next_trial_at or now,
            *(w.due or now for w in work),
        )
        rotation = (
            1
            + WeatherPointSpend.objects.exclude(**point)
            .filter(
                extension_status="active",
                extension_next_work_at__isnull=False,
                extension_complete_at__isnull=True,
            )
            .count()
        )
        arrivals = simulated_arrivals(
            now,
            calls,
            monthly=limit,
            committed=commitments,
            points=points,
            rotation=rotation,
            earliest=earliest,
            repair_calls=repairs,
            repair_room=repair_room,
            repair_limit=settings.calls_per_point_repair_month,
        )
        if len(arrivals) == calls:
            eta = ceil((arrivals[-1] - now) / DAY)
            status_name = "monthly_wait" if calls > admissible else "scheduled"
        else:
            reason = "capacity"
    return PointExtensionEstimate(
        days_wanted=wanted + held_ambiguous_days,
        days_already_held=len(usable - bought),
        days_bought=len(usable & bought),
        days_usable=len(usable),
        days_left=len(missing) + held_ambiguous_days,
        days_failed=len(failed),
        days_permanent_gap=len(plan.gaps),
        days_unverified_floor=len(plan.unverified),
        days_below_floor=len(plan.excluded),
        days_held_ambiguous=held_ambiguous_days,
        repairs=repairs,
        marginal_calls=calls,
        admissible_calls=admissible,
        deferred_calls=calls - admissible,
        monthly_deferred_calls=max(0, fundable - room),
        eta_status=status_name,
        estimated_days_to_finish=eta,
        eta_reason=reason,
        extension_revision=spend.extension_revision,
        archive_floor_revisions=tuple((f.model, f.kind, f.revision) for f in floors.values()),
        claimed_calls=len(claimed),
    )
