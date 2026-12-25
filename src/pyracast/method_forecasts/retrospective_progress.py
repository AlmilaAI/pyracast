from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from enum import StrEnum
from itertools import pairwise
from statistics import median
from typing import cast
from zoneinfo import ZoneInfo

from django.core.paginator import Page, Paginator

from pyracast.background.lease import holding
from pyracast.plants.models import MethodIssueStatus
from pyracast.regions.models import RegionStatus
from pyracast.update_clock import PAST_DAYS_AFTER, past_days_rest, update_windows

from .background_candidates import past_day_candidates
from .gate import DAY
from .models import (
    RequestStatus,
    RetrospectiveRefusalReason,
    RetrospectiveRequest,
    RetrospectiveUnit,
    UnitOutcome,
    UnitStatus,
)
from .retrospective import (
    RESULT_PAGE,
    RequestProgress,
    _clocks,
    _progress,
    _selected_request,
)
from .retrospective_throttle import live_priority, live_work_open

FAILURE_ORDER = (
    MethodIssueStatus.TOO_FEW_MEMBERS,
    MethodIssueStatus.MISSING_HOURS,
    MethodIssueStatus.SHORT_METER_HISTORY,
    MethodIssueStatus.SHORT_ANALOG_HISTORY,
    MethodIssueStatus.FACTS_INCOMPLETE,
    MethodIssueStatus.NO_CONFIGURATION,
    MethodIssueStatus.UNSUPPORTED_MOUNTING,
    MethodIssueStatus.UNDECLARED_ARRAY_DIRECTION,
    MethodIssueStatus.UNSUPPORTED_EXPORT_LIMIT,
    MethodIssueStatus.MISSING_INVERTER_CAPACITY,
    MethodIssueStatus.UNSUPPORTED_SITE_EQUIPMENT,
    MethodIssueStatus.METHOD_ERROR,
    MethodIssueStatus.ATTEMPTS_EXHAUSTED,
    *RetrospectiveRefusalReason,
)
FINISH_GAPS = 20
MIN_GAPS = 10
MAX_GAP = timedelta(minutes=5)


class RunState(StrEnum):
    FINISHED = "finished"
    CALCULATING = "calculating"
    WAITING_APPROVAL = "waiting_approval"
    PAUSED = "paused"
    QUEUED = "queued"
    WAITING_RETRY = "waiting_retry"
    WAITING = "waiting"


@dataclass(frozen=True)
class Occurrence:
    target_date: date
    time: str


@dataclass(frozen=True)
class DayResult:
    target_date: date
    time: str
    state: str
    reason: str


@dataclass(frozen=True)
class FailureRange:
    first: date
    last: date
    time: str


@dataclass(frozen=True)
class FailureGroup:
    reason: str
    count: int
    ranges: tuple[FailureRange, ...]
    more: int


@dataclass(frozen=True)
class RunSnapshot:
    now: datetime
    progress: RequestProgress
    clocks: tuple[str, ...]
    state: RunState
    activity: Occurrence | None
    minutes_left: int | None
    failures: tuple[FailureGroup, ...]
    results: tuple[DayResult, ...]
    pagination: Page[int] | None


def rounded_minutes(duration: timedelta) -> int:
    seconds = duration.total_seconds()
    minutes = 1 if seconds < 600 else 5 if seconds < 3600 else 10
    quantum = minutes * 60
    return max(1, int((seconds + quantum / 2) // quantum) * minutes)


def time_left(
    now: datetime,
    remaining: int,
    finishes: tuple[datetime, ...],
    windows: tuple[tuple[datetime, datetime], ...],
    *,
    latest_retry: datetime | None = None,
) -> int | None:
    gaps = [
        gap.total_seconds()
        for earlier, later in pairwise(finishes[-(FINISH_GAPS + 1) :])
        if (gap := later - earlier) <= MAX_GAP
    ]
    if len(gaps) < MIN_GAPS or remaining <= 0:
        return None
    end = now + timedelta(seconds=remaining * median(gaps))
    for first, last in windows:
        if first > end:
            break
        if last > now:
            end += last - max(now, first)
    duration = end - now
    if latest_retry is not None and latest_retry >= end:
        return None
    return rounded_minutes(duration) if duration <= DAY else None


def _ranges(days: set[date], time: str) -> list[FailureRange]:
    first, *rest = sorted(days)
    last = first
    ranges = []
    for day in rest:
        if day != last + DAY:
            ranges.append(FailureRange(first, last, time))
            first = day
        last = day
    ranges.append(FailureRange(first, last, time))
    return ranges


def failure_groups(
    refused: tuple[tuple[str, date, str], ...], expanded: str | None
) -> tuple[FailureGroup, ...]:
    days: defaultdict[tuple[str, str], set[date]] = defaultdict(set)
    counts: Counter[str] = Counter()
    for reason, day, time in refused:
        days[reason, time].add(day)
        counts[reason] += 1
    ranges: defaultdict[str, list[FailureRange]] = defaultdict(list)
    for (reason, time), dates in days.items():
        ranges[reason].extend(_ranges(dates, time))
    order = sorted(
        (reason for reason in FAILURE_ORDER if reason in counts),
        key=counts.__getitem__,
        reverse=True,
    )
    groups = []
    for reason in order:
        ordered = sorted(ranges[reason], key=lambda span: (span.last, span.time), reverse=True)
        visible = ordered if expanded == reason else ordered[:3]
        groups.append(
            FailureGroup(reason, counts[reason], tuple(visible), len(ordered) - len(visible))
        )
    return tuple(groups)


def _clock(slot: datetime, zone: ZoneInfo) -> str:
    return slot.astimezone(zone).strftime("%H:%M")


def _run_state(
    request: RetrospectiveRequest, progress: RequestProgress, now: datetime, zone: ZoneInfo
) -> tuple[RunState, Occurrence | None]:
    if progress.status == RequestStatus.FINISHED:
        return RunState.FINISHED, None
    lease = holding(UnitStatus.RUNNING, now)
    active = (
        request.units.filter(lease).order_by("pk").values_list("target_date", "slot_at").first()
    )
    if active is not None:
        return RunState.CALCULATING, Occurrence(active[0], _clock(active[1], zone))
    if request.plant.region.status != RegionStatus.APPROVED:
        return RunState.WAITING_APPROVAL, None
    if past_days_rest(now) or live_priority(now, market=False):
        return RunState.PAUSED, None
    if RetrospectiveUnit.objects.filter(lease).exclude(request_id=request.pk).exists():
        return RunState.QUEUED, None
    head = past_day_candidates(now).values_list("request_id", "target_date", "slot_at").first()
    if head is not None:
        request_id, day, slot = head
        if request_id != request.pk:
            return RunState.QUEUED, None
        return RunState.WAITING, Occurrence(day, _clock(slot, zone))
    return RunState.WAITING_RETRY, None


def _estimate(
    request: RetrospectiveRequest, progress: RequestProgress, state: RunState, now: datetime
) -> int | None:
    if progress.computed + progress.replaced + progress.not_computed_count < MIN_GAPS + 1:
        return None
    if state != RunState.CALCULATING and not (
        state == RunState.PAUSED and past_days_rest(now) and not live_work_open(now, market=False)
    ):
        return None
    newest = (
        request.units.filter(status=UnitStatus.DONE)
        .exclude(outcome=UnitOutcome.ALREADY_THERE)
        .order_by("-finished_at", "-pk")
        .values_list("finished_at", flat=True)[: FINISH_GAPS + 1]
    )
    finishes = cast("tuple[datetime, ...]", tuple(reversed(list(newest))))
    latest_retry = (
        request.units.filter(status=UnitStatus.RETRY)
        .order_by("-available_at")
        .values_list("available_at", flat=True)
        .first()
    )
    return time_left(
        now,
        progress.total - progress.completed,
        finishes,
        update_windows(now, DAY, after=PAST_DAYS_AFTER),
        latest_retry=latest_retry,
    )


def _result_state(outcome: str, lease_expires_at: datetime | None, now: datetime) -> str:
    if outcome:
        return outcome
    return "calculating" if lease_expires_at is not None and lease_expires_at > now else "queued"


def _results(
    request: RetrospectiveRequest, pagination: Page[int], now: datetime, zone: ZoneInfo
) -> tuple[DayResult, ...]:
    offset = (pagination.number - 1) * RESULT_PAGE
    rows = request.units.order_by("-target_date", "-slot_at", "pk").values_list(
        "target_date", "slot_at", "outcome", "reason", "lease_expires_at"
    )[offset : offset + RESULT_PAGE]
    return tuple(
        DayResult(day, _clock(slot, zone), _result_state(outcome, expiration, now), reason)
        for day, slot, outcome, reason, expiration in rows
    )


def run_snapshot(
    region_id: int,
    request_id: int | None,
    *,
    now: datetime,
    all_results: bool,
    reason: str | None,
    page: int,
) -> RunSnapshot | None:
    request = _selected_request(region_id, request_id)
    if request is None:
        return None
    progress = _progress(request)
    zone = ZoneInfo(request.plant.region.timezone)
    state, activity = _run_state(request, progress, now, zone)
    refused = request.units.filter(outcome=UnitOutcome.NOT_COMPUTED).values_list(
        "reason", "target_date", "slot_at"
    )
    pagination = (
        Paginator(range(progress.total), RESULT_PAGE).get_page(page) if all_results else None
    )
    return RunSnapshot(
        now,
        progress,
        _clocks([request.pk], zone).get(request.pk, ()),
        state,
        activity,
        _estimate(request, progress, state, now),
        failure_groups(
            tuple((code, day, _clock(slot, zone)) for code, day, slot in refused), reason
        ),
        _results(request, pagination, now, zone) if pagination is not None else (),
        pagination,
    )
