from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime
from enum import Enum, auto
from uuid import UUID

from django.db import transaction

from pyracast.background.lease import owns
from pyracast.hosted_weather.coordination import (
    ARMED_CLAIM_TTL,
    arm_attempt,
    expire_weather_claim,
    lock_allowance,
    lock_attempt,
    lock_item,
    reserve_attempt,
)
from pyracast.hosted_weather.models import (
    ACTIVE_CLAIMS,
    AttemptPurpose,
    ChargeBucket,
    WeatherFeed,
    WeatherFeedStatus,
    WeatherHistoryHold,
    WeatherHistorySettings,
    WeatherPointRepairAllowance,
    WeatherPointSpend,
    WeatherPurchaseAttempt,
    monthly_history_limit,
)
from pyracast.hosted_weather.plan import HistoryItem
from pyracast.hosted_weather.rechecks import next_history_trial_at
from pyracast.openmeteo.client import RequestNotSentError
from pyracast.openmeteo.series import Point
from pyracast.update_clock import in_update_window

from .retrospective_throttle import live_priority
from .weather_extension_budget import ordinary_commitments
from .weather_extension_planning import archive_floors, extension_purchase
from .weather_feed_planning import opportunity, pending_purchase
from .weather_feeds import active_feeds, point_fields
from .weather_history_attempts import (
    pending_attempt,
    reconcile_pending_feed_attempt,
    weather_attempt_at,
)
from .weather_history_spending import hold_blocks, in_month_end_guard, month_start
from .weather_history_state import PENDING_FIELDS

MINIMUM_REQUEST_LEASE = ARMED_CLAIM_TTL


@dataclass(frozen=True)
class ReservedCall:
    version: int
    started_at: datetime
    token: UUID
    debit_month: date
    trial: bool = False
    recheck: bool = False


class ReservationDecision(Enum):
    SKIP = auto()
    PAUSE = auto()
    ENTRY_LIMIT = auto()
    REPAIR_LIMIT = auto()
    LOST = auto()
    EXTENSION_MONTH_LIMIT = auto()
    EXTENSION_REPAIR_LIMIT = auto()
    EXTENSION_ENTRY_LIMIT = auto()


@dataclass(frozen=True)
class BusyItem:
    retry_at: datetime


def request_fits_lease(expires: datetime | None, now: datetime) -> bool:
    return expires is not None and expires - now >= MINIMUM_REQUEST_LEASE


def _request_closed(
    feed: WeatherFeed,
    hold: WeatherHistoryHold,
    sampled: datetime,
    within_actor_time: Callable[[], bool],
    extension: WeatherPointSpend | None = None,
) -> bool:
    trial = feed.pending_attempt_prev_trial_at if feed.pending_attempt_trial else feed.next_trial_at
    if extension:
        trial = (
            feed.pending_attempt_prev_trial_at
            if feed.pending_attempt_trial
            else extension.extension_next_trial_at
        )
        due_at = weather_attempt_at(extension.extension_next_attempt_at, trial)
    else:
        due_at = weather_attempt_at(feed.next_attempt_at, trial)
    return (
        in_update_window(sampled)
        or in_month_end_guard(sampled)
        or hold_blocks(hold, sampled)
        or (due_at is not None and due_at > sampled)
        or not within_actor_time()
        or not request_fits_lease(feed.lease_expires_at, sampled)
    )


def _lock_counters(
    feed: WeatherFeed, month: date, previous: WeatherPurchaseAttempt | None = None
) -> tuple[WeatherPointSpend, WeatherPointRepairAllowance]:
    key = point_fields(feed)
    spend = WeatherPointSpend.objects.select_for_update().get(**key)
    debit = month
    if previous and feed.pending_attempt_bucket == ChargeBucket.REPAIR and previous.debit_month:
        debit = previous.debit_month
    repairs = {}
    for period in sorted({month, debit}):
        if period == month:
            WeatherPointRepairAllowance.objects.bulk_create(
                [WeatherPointRepairAllowance(**key, month=month)], ignore_conflicts=True
            )
        repairs[period] = WeatherPointRepairAllowance.objects.select_for_update().get(
            **key, month=period
        )
    if previous:
        reconcile_pending_feed_attempt(feed, previous, counters=(spend, repairs[debit]))
    return spend, repairs[month]


def reserve_weather_call(
    feed_id: int,
    token: UUID,
    item: HistoryItem,
    *,
    now: Callable[[], datetime],
    extension: bool = False,
    within_actor_time: Callable[[], bool] = lambda: True,
) -> ReservedCall | BusyItem | ReservationDecision:
    for _ in range(3):
        try:
            with transaction.atomic(durable=True):
                result = _reserve(feed_id, token, item, now, within_actor_time, extension)
        except MonthChangedError:
            continue
        if not isinstance(result, WeatherPurchaseAttempt):
            return result
        expire_weather_claim(result.pk, clock=now)
    return ReservationDecision.PAUSE


def _extension_limit(
    feed: WeatherFeed,
    spend: WeatherPointSpend,
    repair: WeatherPointRepairAllowance,
    settings: WeatherHistorySettings,
    now: datetime,
    bucket: ChargeBucket,
    calls: int,
    *,
    reserved: bool = False,
) -> ReservationDecision | None:
    ordinary = ordinary_commitments(feed, now, settings)
    if ordinary.ready:
        return ReservationDecision.PAUSE
    extra = 0 if reserved else 1
    if calls + ordinary.total + extra > monthly_history_limit(settings.calls_per_month):
        return ReservationDecision.EXTENSION_MONTH_LIMIT
    if (
        bucket == ChargeBucket.ENTRY
        and spend.entry_calls + ordinary.local_entry + extra > settings.calls_per_point_entry
    ):
        return ReservationDecision.EXTENSION_ENTRY_LIMIT
    if (
        bucket == ChargeBucket.REPAIR
        and repair.calls + ordinary.local_repairs + extra > settings.calls_per_point_repair_month
    ):
        return ReservationDecision.EXTENSION_REPAIR_LIMIT
    return None


def _reserve(
    feed_id: int,
    token: UUID,
    item: HistoryItem,
    now: Callable[[], datetime],
    within_actor_time: Callable[[], bool],
    extension: bool,
) -> ReservedCall | BusyItem | ReservationDecision | WeatherPurchaseAttempt:
    feed = active_feeds().select_for_update().filter(pk=feed_id).first()
    if feed is None:
        return ReservationDecision.LOST
    sampled = now()
    if not owns(feed, token, WeatherFeedStatus.COLLECTING, sampled):
        return ReservationDecision.LOST
    previous = pending_attempt(feed)
    if previous and previous.status in ACTIVE_CLAIMS:
        return previous if previous.claim_expires_at <= sampled else ReservationDecision.PAUSE
    month = month_start(sampled)
    spend, repair = _lock_counters(feed, month, previous)
    if feed.status != WeatherFeedStatus.COLLECTING:
        return ReservationDecision.LOST
    if not request_fits_lease(feed.lease_expires_at, sampled) or not within_actor_time():
        return ReservationDecision.PAUSE
    hold = WeatherHistoryHold.objects.select_for_update().get(pk=1)
    if hold_blocks(hold, now()):
        return ReservationDecision.PAUSE
    settings = WeatherHistorySettings.objects.select_for_update().get(pk=1)
    sampled = now()
    state = spend if extension else None
    if _request_closed(feed, hold, sampled, within_actor_time, state) or live_priority(sampled):
        return ReservationDecision.PAUSE
    floors = archive_floors(feed.mode, lock=True) if extension else {}
    allowance = lock_allowance(month)
    receipt = lock_item(Point(float(feed.latitude), float(feed.longitude)), feed.mode, item)
    purchase = (
        extension_purchase(feed, spend, item, now(), floors, own=receipt.active_claim_token)
        if extension
        else pending_purchase(feed, item, now(), own=receipt.active_claim_token)
    )
    if purchase is None:
        transaction.set_rollback(True)
        return ReservationDecision.SKIP
    if receipt.active_claim_token:
        active = WeatherPurchaseAttempt.objects.get(token=receipt.active_claim_token)
        return active if active.claim_expires_at <= now() else BusyItem(active.claim_expires_at)
    if extension and (
        limit := _extension_limit(
            feed, spend, repair, settings, now(), purchase.bucket, allowance.calls
        )
    ):
        return limit
    if live_priority(now()):
        return ReservationDecision.PAUSE
    sampled = now()
    if _request_closed(feed, hold, sampled, within_actor_time, state):
        return ReservationDecision.PAUSE
    if month != month_start(sampled):
        raise MonthChangedError
    if allowance.calls >= monthly_history_limit(settings.calls_per_month):
        return ReservationDecision.PAUSE
    if purchase.bucket == ChargeBucket.ENTRY:
        if spend.entry_calls >= settings.calls_per_point_entry:
            return ReservationDecision.ENTRY_LIMIT
        spend.entry_calls += 1
        spend.save(update_fields=("entry_calls",))
    if purchase.bucket == ChargeBucket.REPAIR:
        if repair.calls >= settings.calls_per_point_repair_month:
            return ReservationDecision.REPAIR_LIMIT
        repair.calls += 1
        repair.save(update_fields=("calls",))
    recheck = purchase.bucket == ChargeBucket.REPAIR
    previous_trial = spend.extension_next_trial_at if extension else feed.next_trial_at
    trial = previous_trial is not None
    purpose = (
        AttemptPurpose.RECHECK
        if recheck
        else AttemptPurpose.REPAIR
        if purchase.version > 1
        else AttemptPurpose.INITIAL
    )
    attempt = reserve_attempt(
        receipt,
        purchase.version,
        sampled,
        purpose=purpose,
        opportunity=opportunity(feed, sampled),
        month=month,
    )
    allowance.calls += 1
    allowance.save(update_fields=("calls",))
    feed.pending_attempt_token = attempt.token
    feed.pending_attempt_trial = trial
    feed.pending_attempt_recheck = recheck
    feed.pending_attempt_is_extension = extension
    feed.pending_attempt_prev_trial_at = previous_trial
    feed.pending_attempt_bucket = purchase.bucket
    if trial and extension:
        spend.extension_next_trial_at = next_history_trial_at(now())
        spend.save(update_fields=("extension_next_trial_at",))
    elif trial:
        feed.next_trial_at = next_history_trial_at(now())
    feed.save(update_fields=("next_trial_at", *PENDING_FIELDS))
    final = now()
    if _request_closed(feed, hold, final, within_actor_time, state):
        transaction.set_rollback(True)
        return ReservationDecision.PAUSE
    if month != month_start(final):
        raise MonthChangedError
    return ReservedCall(purchase.version, sampled, attempt.token, month, trial, recheck)


class MonthChangedError(Exception):
    pass


def arm_history(
    feed_id: int,
    token: UUID,
    item: HistoryItem,
    reservation: ReservedCall,
    now: Callable[[], datetime],
    within_actor_time: Callable[[], bool],
) -> None:
    with transaction.atomic(durable=True):
        feed = active_feeds().select_for_update().filter(pk=feed_id).first()
        if feed is not None:
            spend, repair = _lock_counters(feed, reservation.debit_month)
        hold = WeatherHistoryHold.objects.select_for_update().get(pk=1)
        settings = WeatherHistorySettings.objects.select_for_update().get(pk=1)
        floors = (
            archive_floors(feed.mode, lock=True)
            if feed and feed.pending_attempt_is_extension
            else {}
        )
        allowance = lock_allowance(reservation.debit_month)
        attempt = lock_attempt(reservation.token)
        allowed = False
        if feed and feed.pending_attempt_token == attempt.token:
            extension = feed.pending_attempt_is_extension
            purchase = (
                extension_purchase(feed, spend, item, now(), floors, own=attempt.token)
                if extension
                else pending_purchase(feed, item, now(), own=attempt.token)
            )
            allowed = bool(
                purchase
                and purchase.bucket == feed.pending_attempt_bucket
                and purchase.version == attempt.target_version
                and allowance.calls <= monthly_history_limit(settings.calls_per_month)
                and (
                    purchase.bucket != ChargeBucket.ENTRY
                    or spend.entry_calls <= settings.calls_per_point_entry
                )
                and (
                    purchase.bucket != ChargeBucket.REPAIR
                    or repair.calls <= settings.calls_per_point_repair_month
                )
                and (
                    not extension
                    or (
                        _extension_limit(
                            feed,
                            spend,
                            repair,
                            settings,
                            now(),
                            purchase.bucket,
                            allowance.calls,
                            reserved=True,
                        )
                        is None
                        and not _request_closed(feed, hold, now(), within_actor_time, spend)
                    )
                )
                and not live_priority(now())
            )
        sampled = now()
        allowed = bool(
            allowed
            and feed
            and owns(feed, token, WeatherFeedStatus.COLLECTING, sampled)
            and request_fits_lease(feed.lease_expires_at, sampled)
            and within_actor_time()
            and not in_update_window(sampled)
            and not in_month_end_guard(sampled)
            and month_start(sampled) == reservation.debit_month
            and not hold_blocks(hold, sampled)
        )
        if arm_attempt(attempt, sampled, allowed=allowed):
            return
        if feed and feed.pending_attempt_token == attempt.token:
            reconcile_pending_feed_attempt(feed, attempt, counters=(spend, repair))
    raise RequestNotSentError
