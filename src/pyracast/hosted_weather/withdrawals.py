from datetime import datetime
from typing import cast
from zoneinfo import ZoneInfo

from django.contrib.auth.models import User

from pyracast.errors import ConflictError, ErrorCode
from pyracast.openmeteo.access import Mode
from pyracast.openmeteo.series import HourWindow, Model, Point

from .coordination import lock_item
from .models import (
    AttemptOutcome,
    HostedRun,
    HostedRunRecheck,
    HostedRunWithdrawal,
    RecheckCause,
    WeatherExtensionDay,
    WeatherExtensionDayStatus,
    WeatherExtensionStatus,
    WeatherFeed,
    WeatherFeedStatus,
    WeatherPointSpend,
)
from .models import WithdrawalReplacementState as State
from .plan import DAY, SINGLE_RUNS_FROM, HistoryItem, Kind, candidate_days, ordinary_start
from .selection import (
    HeldItem,
    admissible_runs,
    at_point,
    evaluate_held_weather,
    summaries,
    summary,
)


def item_of(run: HostedRun) -> HistoryItem:
    return HistoryItem(
        Model(run.model),
        cast(Kind, run.kind),
        run.run_time,
        HourWindow(run.first_hour, run.first_hour + (3 if run.run_time else 1) * DAY),
    )


def point_of(run: HostedRun) -> Point:
    return Point(float(run.latitude), float(run.longitude))


def coverage_without(run: HostedRun, feed: WeatherFeed | None, now: datetime) -> HeldItem:
    item = item_of(run)
    point = point_of(run)
    mode = Mode(run.mode)
    zone = ZoneInfo(feed.timezone if feed else "UTC")
    versions = (
        at_point(admissible_runs(mode, now), point)
        .filter(model=run.model, kind=run.kind, first_hour=run.first_hour)
        .exclude(pk=run.pk)
    )
    return evaluate_held_weather(
        point,
        mode,
        {item: candidate_days(item, zone)},
        cutoff=now,
        zone=zone.key,
        snapshot=map(summary, summaries(versions)),
    )[item]


def disposition(run: HostedRun, feed: WeatherFeed | None, now: datetime) -> str:
    if run.kind != "single_run":
        return State.FIXED
    held = coverage_without(run, feed, now)
    if held.ready:
        return State.COVERED
    if run.first_hour < SINGLE_RUNS_FROM:
        return State.ARCHIVE
    if not feed:
        return State.NO_FEED
    if hasattr(run, "withdrawal") and (
        not held.coordination or held.coordination.cause != RecheckCause.WITHDRAWN_REPAIR
    ):
        if (
            held.coordination
            and held.coordination.last_validated_outcome == AttemptOutcome.WITHDRAWN_REPEAT
        ):
            return "repeat"
        return "unavailable"
    return State.REPAIR_QUEUED


def lock_observation(run: HostedRun) -> tuple[HostedRun, HostedRunRecheck]:
    receipt = lock_item(point_of(run), run.mode, item_of(run))
    locked = HostedRun.objects.select_for_update().get(pk=run.pk)
    if hasattr(locked, "withdrawal"):
        raise ConflictError(ErrorCode.CONFLICT)
    return locked, receipt


def _schedule_withdrawal_repair(
    receipt: HostedRunRecheck,
    *,
    repair: bool,
    in_extension: bool,
    feed: WeatherFeed | None,
    spend: WeatherPointSpend | None,
    now: datetime,
) -> None:
    receipt.cause = RecheckCause.WITHDRAWN_REPAIR if repair else ""
    receipt.due_at = now if repair else None
    receipt.recorded_at = now
    receipt.save(update_fields=("cause", "due_at", "recorded_at"))
    if repair and feed and feed.status != WeatherFeedStatus.STOPPED:
        if in_extension:
            if spend and spend.extension_revision > 0:
                spend.extension_complete_at = None
                if spend.extension_status == WeatherExtensionStatus.ACTIVE:
                    spend.extension_next_work_at = min(spend.extension_next_work_at or now, now)
                spend.save(update_fields=("extension_complete_at", "extension_next_work_at"))
        else:
            feed.next_work_at = min(feed.next_work_at or now, now)
            if feed.next_work_tier != 0:
                feed.next_work_tier = 1
            feed.save(update_fields=("next_work_at", "next_work_tier"))


def record_run_withdrawal(
    run: HostedRun,
    receipt: HostedRunRecheck,
    actor: User,
    reason: str,
    state: str,
    feed: WeatherFeed | None,
    now: datetime,
    *,
    spend: WeatherPointSpend | None = None,
) -> HostedRunWithdrawal:
    decision = HostedRunWithdrawal.objects.create(
        run=run, actor=actor, reason=reason, replacement_state=state, withdrawn_at=now
    )
    in_extension = bool(
        feed
        and run.first_hour < ordinary_start(feed.entry_first_day, ZoneInfo(feed.timezone), run.kind)
    )
    if in_extension and state != State.COVERED:
        day_status = (
            WeatherExtensionDayStatus.PERMANENT_GAP
            if state in (State.FIXED, State.ARCHIVE)
            else WeatherExtensionDayStatus.WITHDRAWN
        )
        WeatherExtensionDay.objects.filter(
            latitude=run.latitude,
            longitude=run.longitude,
            mode=run.mode,
            model=run.model,
            kind=run.kind,
            first_hour=run.first_hour,
            resolved_run_id=run.pk,
        ).update(
            status=day_status,
            resolved_run_id=None,
            resolved_at=None,
            resolved_contract_sha256="",
        )
    repair = state == State.REPAIR_QUEUED
    if repair or receipt.cause == RecheckCause.WITHDRAWN_REPAIR:
        _schedule_withdrawal_repair(
            receipt,
            repair=repair,
            in_extension=in_extension,
            feed=feed,
            spend=spend,
            now=now,
        )
    return decision
