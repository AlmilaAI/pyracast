import logging
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta
from functools import partial
from typing import Literal
from uuid import UUID

from django.db import IntegrityError, OperationalError, transaction
from django.utils import timezone
from psycopg.errors import LockNotAvailable

from pyracast import provider_retry
from pyracast.background.admission import lock_admission
from pyracast.background.claims import claim_unless_contended, left_unclaimed
from pyracast.background.deadlines import LAST_REQUEST_START, LEASE
from pyracast.background.failures import log_failure
from pyracast.background.lease import held, owns, release, take
from pyracast.hosted_weather.capacity import item_spec
from pyracast.hosted_weather.coordination import expire_weather_claim
from pyracast.hosted_weather.fetching import fetch_history_item
from pyracast.hosted_weather.models import (
    ACTIVE_CLAIMS,
    AttemptOutcome,
    WeatherExtensionStatus,
    WeatherFeed,
    WeatherFeedStatus,
    WeatherHistoryStop,
    WeatherPointSpend,
    WeatherPurchaseAttempt,
)
from pyracast.hosted_weather.plan import HistoryItem
from pyracast.hosted_weather.rechecks import DeliveryOutcome
from pyracast.hosted_weather.roads import (
    HISTORY_ENDPOINT,
    next_open_road,
    open_road,
    roads_in_use,
)
from pyracast.hosted_weather.selection import complete_store_response
from pyracast.hosted_weather.settlement import settle_acquisition_attempt
from pyracast.openmeteo.access import Access, Mode, Road, configured_access
from pyracast.openmeteo.client import Endpoint, OpenMeteoError, RequestNotSentError
from pyracast.openmeteo.public_store.child import NOT_READY
from pyracast.openmeteo.series import ModelSeries, Point
from pyracast.update_clock import in_update_window
from pyracast.weather_centres.state import record_hosted_arrival

from .background_admission import BackgroundKind, CycleAdmission, may_claim_background
from .weather_extension_budget import extension_turn_available
from .weather_extension_planning import extension_delivery_items, refresh_extension_progress
from .weather_feed_planning import delivery_items, refresh_progress
from .weather_feeds import active_feeds, point_fields
from .weather_history_attempts import (
    UNANSWERED,
    another_history_road_open,
    fail_extension,
    failed_attempt,
    pending_attempt,
    reconcile_pending_feed_attempt,
    stop_extension,
    unanswered_reason,
    weather_attempt_at,
)
from .weather_history_reservations import (
    BusyItem,
    ReservationDecision,
    ReservedCall,
    arm_history,
    reserve_weather_call,
)
from .weather_history_spending import (
    STORE_HISTORY_DAYS as STORE_HISTORY_DAYS,
)
from .weather_history_spending import (
    BackgroundAllowance,
    background_allowance,
)

logger = logging.getLogger(__name__)

# Both places are filled again only between two dispatcher cycles, so a turn outlasts a cycle.
SLICE_CALLS = 100
# The free hosts count by the minute. The paid one has no such limit: it works on two requests at
# once and lets others wait (open-meteo/open-meteo, docs/api-rate-limiting.md).
PACE_SECONDS = 1.0
# A turn that sent nothing lets another point go first; the point that lacks least would otherwise
# be chosen again at once.
UNSENT_REST = timedelta(seconds=10)


@dataclass(frozen=True)
class DeliveryLease:
    feed: WeatherFeed
    token: UUID
    extension: bool = False
    extension_failures: int = 0


def _claim_after_expiry(feed_id: int, now: Callable[[], datetime]) -> DeliveryLease | None:
    for _ in range(3):
        result = _claim(feed_id, now)
        if not isinstance(result, WeatherPurchaseAttempt):
            return result
        expire_weather_claim(result.pk, clock=now)
    return None


def _claim(
    feed_id: int, now: Callable[[], datetime]
) -> DeliveryLease | WeatherPurchaseAttempt | None:
    admission = CycleAdmission(now())
    admission.live_priority(admission.now, market=False)
    with transaction.atomic():
        lock_admission()
        feed = active_feeds().select_for_update().filter(pk=feed_id).first()
        if feed is None:
            return None
        sampled = now()
        if feed.status not in (
            WeatherFeedStatus.ACTIVE,
            WeatherFeedStatus.COLLECTING,
        ) or held(feed, WeatherFeedStatus.COLLECTING, sampled):
            return None
        if previous := pending_attempt(feed):
            if previous.status in ACTIVE_CLAIMS:
                return previous if previous.claim_expires_at <= sampled else None
            reconcile_pending_feed_attempt(feed, previous)
            if feed.status == WeatherFeedStatus.STOPPED:
                return None
        due_at = weather_attempt_at(feed.next_attempt_at, feed.next_trial_at)
        ordinary = (
            feed.next_work_at is not None
            and feed.next_work_at <= sampled
            and (due_at is None or due_at <= sampled)
        )
        spend = None
        if not ordinary:
            spend = (
                WeatherPointSpend.objects.select_for_update()
                .filter(
                    **point_fields(feed),
                    extension_status=WeatherExtensionStatus.ACTIVE,
                    extension_next_work_at__lte=sampled,
                )
                .first()
            )
        if (
            (
                not ordinary
                and (
                    not spend
                    or not extension_turn_available(sampled, admission=admission)
                    or max(
                        spend.extension_next_trial_at or sampled,
                        spend.extension_next_attempt_at or sampled,
                    )
                    > sampled
                )
            )
            or not background_allowance(sampled).open
            or not may_claim_background(
                sampled, BackgroundKind.WEATHER, feed.pk, admission=admission
            )
            or in_update_window(sampled := now())
        ):
            WeatherFeed.objects.filter(pk=feed.pk).update(dispatched_at=None)
            return None
        token = take(feed, WeatherFeedStatus.COLLECTING, sampled, LEASE)
        feed.dispatched_at = None
        if spend:
            spend.extension_next_attempt_at = None
            spend.extension_last_served_at = sampled
            spend.save(update_fields=("extension_next_attempt_at", "extension_last_served_at"))
        else:
            feed.next_attempt_at = None
            feed.last_served_at = sampled
        feed.save(
            update_fields=(
                "status",
                "last_served_at",
                "attempts",
                "lease_token",
                "lease_expires_at",
                "dispatched_at",
                "next_attempt_at",
            )
        )
        return DeliveryLease(
            feed, token, spend is not None, spend.extension_failures if spend else 0
        )


@contextmanager
def _leased_feed(
    lease: DeliveryLease, now: Callable[[], datetime]
) -> Iterator[tuple[WeatherFeed, datetime] | None]:
    with transaction.atomic():
        feed = active_feeds().select_for_update().filter(pk=lease.feed.pk).first()
        sampled = now()
        yield (
            (feed, sampled)
            if feed and owns(feed, lease.token, WeatherFeedStatus.COLLECTING, sampled)
            else None
        )


def _complete(
    feed: WeatherFeed,
    now: datetime,
    *,
    status: WeatherFeedStatus,
    reason: str = "",
    retry_at: datetime | None = None,
) -> None:
    feed.status = status
    feed.stop_reason = reason
    if status == WeatherFeedStatus.STOPPED:
        feed.stop_generation += 1
        feed.stopped_at = now
        feed.next_work_at = feed.next_work_tier = None
    elif retry_at:
        feed.next_work_at = retry_at
    feed.next_attempt_at = retry_at
    feed.dispatched_at = None
    release(feed)
    feed.save(
        update_fields=(
            "status",
            "stop_reason",
            "stop_generation",
            "stopped_at",
            "next_work_at",
            "next_work_tier",
            "next_attempt_at",
            "dispatched_at",
            "lease_token",
            "lease_expires_at",
            "failures",
        )
    )


def _release_extension(feed: WeatherFeed) -> None:
    feed.status = WeatherFeedStatus.ACTIVE
    feed.dispatched_at = None
    release(feed)
    feed.save(update_fields=("status", "dispatched_at", "lease_token", "lease_expires_at"))


def _delivery_failed(
    lease: DeliveryLease,
    now: Callable[[], datetime],
    reason: WeatherHistoryStop,
) -> None:
    with _leased_feed(lease, now) as locked:
        if locked is None:
            return
        feed, sampled = locked
        if lease.extension:
            spend = WeatherPointSpend.objects.select_for_update().get(**point_fields(feed))
            fail_extension(spend, reason, sampled)
            spend.save()
            _release_extension(feed)
            return
        attempt = failed_attempt(feed.failures)
        feed.failures = attempt.failures
        if attempt.stopped:
            _complete(feed, sampled, status=WeatherFeedStatus.STOPPED, reason=reason)
        else:
            _complete(
                feed,
                sampled,
                status=WeatherFeedStatus.ACTIVE,
                retry_at=attempt.retry_at(
                    sampled, jitter_seconds=provider_retry.draw_jitter_seconds()
                ),
            )


def _stop(lease: DeliveryLease, now: Callable[[], datetime], reason: WeatherHistoryStop) -> None:
    with _leased_feed(lease, now) as locked:
        if locked is not None:
            feed, sampled = locked
            if lease.extension:
                spend = WeatherPointSpend.objects.select_for_update().get(**point_fields(feed))
                stop_extension(spend, reason, sampled)
                spend.save()
                _release_extension(feed)
                return
            _complete(feed, sampled, status=WeatherFeedStatus.STOPPED, reason=reason)


def _refuse_access(lease: DeliveryLease, now: Callable[[], datetime]) -> None:
    with _leased_feed(lease, now) as locked:
        if locked is None:
            return
        feed, sampled = locked
        if lease.extension:
            _release_extension(feed)
            return
        _complete(feed, sampled, status=WeatherFeedStatus.ACTIVE)


def _finish_feed(
    lease: DeliveryLease, feed: WeatherFeed, now: Callable[[], datetime], *, answered: bool
) -> None:
    if lease.extension and lease.extension_failures and answered:
        WeatherPointSpend.objects.filter(**point_fields(feed)).update(extension_failures=0)
    if not lease.extension:
        refresh_progress(feed, sampled := now())
        if not answered and feed.next_work_at and feed.next_work_at <= sampled:
            feed.next_work_at = sampled + UNSENT_REST
    refresh_extension_progress(feed, now())
    if not owns(feed, lease.token, WeatherFeedStatus.COLLECTING, now()):
        transaction.set_rollback(True)
        return
    if lease.extension:
        _release_extension(feed)
        return
    feed.status = WeatherFeedStatus.ACTIVE
    release(feed)
    feed.dispatched_at = None
    if answered or feed.entry_complete_at:
        feed.failures = 0
    feed.save()


def _apply_response(
    lease: DeliveryLease,
    now: Callable[[], datetime],
    item: HistoryItem,
    attempt: WeatherPurchaseAttempt,
    previous: DeliveryOutcome,
) -> DeliveryOutcome | None:
    with _leased_feed(lease, now) as locked:
        if locked is None:
            return None
        feed, _ = locked
        sampled = now()
        if feed.pending_attempt_token != attempt.token:
            return None
        trial = feed.pending_attempt_trial
        accepted = reconcile_pending_feed_attempt(feed, attempt)
        if lease.extension:
            spend = WeatherPointSpend.objects.get(**point_fields(feed))
            if (
                spend.extension_status == WeatherExtensionStatus.STOPPED
                or spend.extension_next_attempt_at
                or attempt.outcome
                in (
                    AttemptOutcome.ACCESS_REFUSED,
                    AttemptOutcome.AUTHENTICATION_FAILED,
                    AttemptOutcome.UNKNOWN_DENIAL,
                    AttemptOutcome.QUOTA_EXCEEDED,
                    AttemptOutcome.RATE_LIMITED,
                )
            ):
                _release_extension(feed)
                return None
            if trial or spend.extension_next_trial_at:
                _finish_feed(lease, feed, now, answered=True)
                return None
            return accepted
        if feed.status == WeatherFeedStatus.STOPPED:
            return None
        if attempt.outcome in (
            AttemptOutcome.ACCESS_REFUSED,
            AttemptOutcome.AUTHENTICATION_FAILED,
            AttemptOutcome.UNKNOWN_DENIAL,
            AttemptOutcome.QUOTA_EXCEEDED,
        ) or (
            attempt.outcome == AttemptOutcome.RATE_LIMITED
            and another_history_road_open(feed, attempt, sampled)
        ):
            _complete(feed, sampled, status=WeatherFeedStatus.ACTIVE)
            return None
        if attempt.outcome in UNANSWERED:
            failure = failed_attempt(
                feed.failures, reset=previous is DeliveryOutcome.NEW_VERSION_STORED
            )
            feed.failures = failure.failures
            if failure.stopped:
                _complete(
                    feed,
                    sampled,
                    status=WeatherFeedStatus.STOPPED,
                    reason=unanswered_reason(attempt.outcome),
                )
            else:
                _complete(
                    feed,
                    sampled,
                    status=WeatherFeedStatus.ACTIVE,
                    retry_at=attempt.retry_after_until
                    or failure.retry_at(
                        sampled, jitter_seconds=provider_retry.draw_jitter_seconds()
                    ),
                )
            return None
        if trial or feed.next_trial_at is not None:
            _finish_feed(lease, feed, now, answered=True)
            return None
        return accepted


def _finish_slice(lease: DeliveryLease, now: Callable[[], datetime], *, answered: bool) -> None:
    with _leased_feed(lease, now) as locked:
        if locked:
            _finish_feed(lease, locked[0], now, answered=answered)


STORE_MISS_RETRY = timedelta(minutes=5)


def _may_read_store(lease: DeliveryLease, access: Access, item: HistoryItem, now: datetime) -> bool:
    return (
        access.road == Road.FREE
        and item.kind == "single_run"
        and item.window.start >= now - STORE_HISTORY_DAYS
        and Road.STORE in roads_in_use(Mode(lease.feed.mode))
    )


def _defer_store_only(lease: DeliveryLease, now: Callable[[], datetime]) -> None:
    with _leased_feed(lease, now) as locked:
        if locked:
            feed, sampled = locked
            _complete(
                feed, sampled, status=WeatherFeedStatus.ACTIVE, retry_at=sampled + STORE_MISS_RETRY
            )


def _defer_contended(lease: DeliveryLease, now: Callable[[], datetime]) -> None:
    with _leased_feed(lease, now) as locked:
        if locked is None:
            return
        feed, sampled = locked
        retry_at = provider_retry.next_retry_at(sampled, 0)
        if lease.extension:
            WeatherPointSpend.objects.filter(**point_fields(feed)).update(
                extension_next_attempt_at=retry_at
            )
            _release_extension(feed)
            return
        _complete(feed, sampled, status=WeatherFeedStatus.ACTIVE, retry_at=retry_at)


def _read_from_store(
    lease: DeliveryLease,
    access: Access,
    item: HistoryItem,
    point: Point,
    now: Callable[[], datetime],
    monotonic: Callable[[], float],
    deadline: float,
    previous: DeliveryOutcome,
) -> Literal["fallback", "lost", "pause"] | DeliveryOutcome:
    reservation = reserve_weather_call(
        lease.feed.pk,
        lease.token,
        item,
        now=now,
        road=Road.STORE,
        extension=lease.extension,
        within_actor_time=lambda: monotonic() < deadline,
    )
    if not isinstance(reservation, ReservedCall):
        return "lost" if reservation == ReservationDecision.LOST else "fallback"
    before_send = partial(
        arm_history,
        lease.feed.pk,
        lease.token,
        item,
        reservation,
        now,
        lambda: monotonic() < deadline,
    )
    response: ModelSeries | OpenMeteoError
    try:
        response = fetch_history_item(
            item, access.by(Road.STORE), point, now=now, before_send=before_send
        )
        if not complete_store_response(point, item, response):
            raise OpenMeteoError(NOT_READY, retryable=True)
    except RequestNotSentError:
        return "pause"
    except OpenMeteoError as error:
        response = error
    attempt = settle_acquisition_attempt(reservation.token, response, clock=now)
    if attempt.stored_run_id:
        record_hosted_arrival(item.model, item.window.start, now())
        accepted = _apply_response(lease, now, item, attempt, previous)
        return "lost" if accepted is None else accepted
    with _leased_feed(lease, now) as locked:
        if locked is None:
            return "lost"
        reconcile_pending_feed_attempt(locked[0], attempt, store_miss=True)
    return "fallback"


def _run_slice(  # noqa: C901
    lease: DeliveryLease,
    access: Access,
    items: tuple[HistoryItem, ...],
    now: Callable[[], datetime],
    monotonic: Callable[[], float],
    sleep: Callable[[float], None],
    deadline: float,
    *,
    open_endpoints: frozenset[Endpoint],
) -> None:
    point = Point(float(lease.feed.latitude), float(lease.feed.longitude))
    calls = 0
    next_start = monotonic()
    outcome = DeliveryOutcome.NEUTRAL
    remaining: set[HistoryItem] | None = None
    busy = False
    store_missed = False
    for item in items:
        if remaining is not None and item not in remaining:
            continue
        if calls >= SLICE_CALLS:
            break
        if _may_read_store(lease, access, item, now()):
            stored = _read_from_store(lease, access, item, point, now, monotonic, deadline, outcome)
            if stored == "lost":
                return
            if stored == "pause":
                break
            if isinstance(stored, DeliveryOutcome):
                calls += 1
                if outcome is not DeliveryOutcome.NEW_VERSION_STORED:
                    outcome = stored
                continue
            if item_spec(item.kind).endpoint not in open_endpoints:
                store_missed = True
                continue
        if (delay := next_start - monotonic()) > 0:
            sleep(delay)
        reservation = reserve_weather_call(
            lease.feed.pk,
            lease.token,
            item,
            now=now,
            road=access.road,
            extension=lease.extension,
            within_actor_time=lambda: monotonic() < deadline,
        )
        if isinstance(reservation, BusyItem):
            busy = True
            continue
        if reservation == ReservationDecision.SKIP:
            continue
        if reservation == ReservationDecision.ENTRY_LIMIT:
            lease.feed.entry_limit_reached = True
            remaining = set(delivery_items(lease.feed, now()))
            if not remaining:
                break
            continue
        if reservation == ReservationDecision.LOST:
            return
        if isinstance(reservation, ReservationDecision):
            break
        before_send = partial(
            arm_history,
            lease.feed.pk,
            lease.token,
            item,
            reservation,
            now,
            lambda: monotonic() < deadline,
        )
        response: ModelSeries | OpenMeteoError
        backoff = None
        try:
            response = fetch_history_item(item, access, point, now=now, before_send=before_send)
        except RequestNotSentError:
            break
        except OpenMeteoError as error:
            response = error
            if error.status_code == 429 and error.retry_after_seconds is None:
                failure = failed_attempt(
                    lease.extension_failures if lease.extension else lease.feed.failures,
                    reset=outcome is DeliveryOutcome.NEW_VERSION_STORED,
                )
                backoff = failure.retry_at(
                    now(), jitter_seconds=provider_retry.draw_jitter_seconds()
                )
        calls += 1
        next_start = monotonic() + (0 if access.road == Road.PAID else PACE_SECONDS)
        attempt = settle_acquisition_attempt(
            reservation.token, response, clock=now, backoff=backoff
        )
        if (
            item.run_time is not None
            and isinstance(response, ModelSeries)
            and attempt.stored_run_id is not None
            and complete_store_response(point, item, response)
        ):
            record_hosted_arrival(item.model, item.run_time, now())
        accepted = _apply_response(lease, now, item, attempt, outcome)
        if accepted is None:
            return
        if outcome is not DeliveryOutcome.NEW_VERSION_STORED:
            outcome = accepted
    else:
        if not calls and store_missed and not busy:
            _defer_store_only(lease, now)
            return
        if (
            not calls
            and not busy
            and remaining is None
            and set(items).intersection(_items(lease, now()))
        ):
            _delivery_failed(lease, now, WeatherHistoryStop.PROCESSING_FAILED)
            return
    _finish_slice(lease, now, answered=calls > 0)


def _items(lease: DeliveryLease, now: datetime) -> tuple[HistoryItem, ...]:
    return (
        extension_delivery_items(lease.feed, now)
        if lease.extension
        else delivery_items(lease.feed, now)
    )


def _work(
    lease: DeliveryLease, now: datetime
) -> tuple[Road, BackgroundAllowance, tuple[HistoryItem, ...]]:
    """After a request without an answer the open roads that have room take turns."""
    mode = Mode(lease.feed.mode)
    items = _items(lease, now)
    first = open_road(mode, HISTORY_ENDPOINT, now)
    failures = lease.extension_failures if lease.extension else lease.feed.failures
    if failures % 2 and (other := next_open_road(mode, first, HISTORY_ENDPOINT, now)):
        other_allowance = background_allowance(now, road=other)
        if other_allowance.endpoints and (eligible := other_allowance.eligible(lease.feed, items)):
            return other, other_allowance, eligible
    allowance = background_allowance(now, road=first)
    return first, allowance, allowance.eligible(lease.feed, items)


def deliver_weather_feed(
    feed_id: int,
    *,
    monotonic: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
) -> None:
    deadline = monotonic() + LAST_REQUEST_START.total_seconds()
    now = timezone.now
    lease = claim_unless_contended(
        "deliver_weather_feed", feed_id, lambda: _claim_after_expiry(feed_id, now)
    )
    if lease is None:
        return
    try:
        road, allowance, items = _work(lease, now())
        if not items:
            _finish_slice(lease, now, answered=False)
            return
        try:
            access = configured_access()
        except OpenMeteoError:
            _refuse_access(lease, now)
            return
        if access.mode != lease.feed.mode:
            _refuse_access(lease, now)
            return
        _run_slice(
            lease,
            access.by(road),
            items,
            now,
            monotonic,
            sleep,
            deadline,
            open_endpoints=allowance.endpoints,
        )
    except Exception as error:
        if isinstance(error, OperationalError) and isinstance(error.__cause__, LockNotAvailable):
            left_unclaimed(error, "deliver_weather_feed", feed_id)
            _defer_contended(lease, now)
            return
        log_failure(logger, "weather_history_delivery_failed", error, feed=feed_id)
        if isinstance(error, IntegrityError):
            _stop(lease, now, WeatherHistoryStop.PROCESSING_FAILED)
        else:
            _delivery_failed(lease, now, WeatherHistoryStop.PROCESSING_FAILED)
