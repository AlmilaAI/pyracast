from dataclasses import dataclass
from datetime import datetime

from pyracast.hosted_weather.capacity import capacity
from pyracast.hosted_weather.models import (
    WeatherFeed,
    WeatherFeedStatus,
    WeatherHistorySettings,
    WeatherPointRepairAllowance,
    WeatherPointSpend,
    WeatherService,
)
from pyracast.hosted_weather.plan import forward_boundary, forward_published_items
from pyracast.hosted_weather.roads import HISTORY_ENDPOINT, open_road
from pyracast.openmeteo.access import Mode

from .background_admission import CycleAdmission
from .retrospective_throttle import live_priority
from .weather_feed_planning import count_remaining_entry, ordinary_repairs
from .weather_history_spending import (
    background_allowance,
    in_month_end_guard,
    month_start,
    next_month_start,
)
from .weather_history_state import active_feeds


@dataclass(frozen=True)
class Commitments:
    local_entry: int
    local_repairs: int
    entry: int
    forward: int
    repairs: int
    points: int
    ready: bool

    @property
    def total(self) -> int:
        return self.entry + self.forward + self.repairs


def ordinary_commitments(
    feed: WeatherFeed | None, now: datetime, settings: WeatherHistorySettings
) -> Commitments:
    month = month_start(now)
    until = next_month_start(now)
    feeds = active_feeds().exclude(status=WeatherFeedStatus.STOPPED)
    spending = {
        (s.latitude, s.longitude): s.entry_calls
        for s in WeatherPointSpend.objects.filter(mode="paid")
    }
    repairs = {
        (s.latitude, s.longitude): s.calls
        for s in WeatherPointRepairAllowance.objects.filter(mode="paid", month=month)
    }
    forward = entry = repair = local_entry = local_repairs = 0
    ready = False
    boundary = forward_boundary(now)[0]
    publications = len(forward_published_items(now, until - datetime.resolution))
    for row in feeds:
        key = row.latitude, row.longitude
        own = feed is not None and row.pk == feed.pk
        if not row.entry_complete_at:
            room = max(0, settings.calls_per_point_entry - spending.get(key, 0))
            remaining = row.entry_remaining_items
            if own:
                remaining = local_entry = count_remaining_entry(row, now)
            entry += min(remaining if remaining is not None else room, room)
        forward += publications + len(forward_published_items(row.forward_cursor, now))
        blocked = max(row.next_attempt_at or now, row.next_trial_at or now) > now
        if not blocked and (
            (row.next_work_at and row.next_work_at <= now) or row.forward_cursor < boundary
        ):
            ready = True
        room = max(0, settings.calls_per_point_repair_month - repairs.get(key, 0))
        due = [work.due for work in ordinary_repairs(row, now) if work.due and work.due < until]
        if own:
            local_repairs = len(due)
        repair += min(room, len(due))
        if (
            not blocked
            and room
            and row.repair_limit_month != month
            and any(at <= now for at in due)
        ):
            ready = True
    return Commitments(local_entry, local_repairs, entry, forward, repair, len(feeds), ready)


def history_remaining_room(service: WeatherService, now: datetime) -> int:
    terms = service.active_terms
    if not terms or (terms.monthly_allowance is None and terms.free_per_day is None):
        return 0
    room = capacity(service, terms, now)
    limit = min(room.guard - room.history_calls, int(room.guard - room.history_weight))
    if terms.monthly_allowance is not None:
        limit = min(limit, int(room.other))
    return max(0, limit)


def extension_turn_available(now: datetime, *, admission: CycleAdmission | None = None) -> bool:
    live = live_priority if admission is None else admission.live_priority
    if (
        in_month_end_guard(now)
        or live(now, market=False)
        or not background_allowance(now).endpoints
    ):
        return False
    limits = WeatherHistorySettings.objects.get(pk=1)
    ordinary = ordinary_commitments(None, now, limits)
    service = WeatherService.objects.select_related("active_terms").get(
        mode=open_road(Mode.PAID, HISTORY_ENDPOINT, now)
    )
    return not ordinary.ready and history_remaining_room(service, now) > ordinary.total
