import logging
import time
from collections import deque
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager, suppress
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from functools import partial
from typing import Literal
from uuid import UUID

from django.db import DatabaseError, IntegrityError, OperationalError, transaction
from django.utils import timezone
from psycopg.errors import LockNotAvailable

from pyracast import provider_retry
from pyracast.background.admission import lock_admission
from pyracast.background.claims import claim_unless_contended, left_unclaimed
from pyracast.background.deadlines import LAST_REQUEST_START, LEASE
from pyracast.background.draining import DRAINING
from pyracast.background.failures import log_failure
from pyracast.background.lease import held, owns, release, take
from pyracast.hosted_weather.capacity import item_spec
from pyracast.hosted_weather.coordination import expire_weather_claim
from pyracast.hosted_weather.fetching import fetch_history_item
from pyracast.hosted_weather.light import check_light
from pyracast.hosted_weather.models import (
    ACTIVE_CLAIMS,
    AttemptOutcome,
    HostedRun,
    WeatherExtensionStatus,
    WeatherFeed,
    WeatherFeedStatus,
    WeatherHistoryStop,
    WeatherPointSpend,
    WeatherPurchaseAttempt,
)
from pyracast.hosted_weather.plan import SINGLE_RUNS_FROM, HistoryItem, only_in_our_copy
from pyracast.hosted_weather.rechecks import ABSENCE, DeliveryOutcome
from pyracast.hosted_weather.roads import (
    HISTORY_ENDPOINT,
    next_open_road,
    open_road,
    roads_in_use,
)
from pyracast.hosted_weather.rows import SeriesMismatchError
from pyracast.hosted_weather.selection import complete_store_response
from pyracast.hosted_weather.settlement import classify_fault, settle_acquisition_attempt
from pyracast.openmeteo.access import Access, Mode, Road, configured_access
from pyracast.openmeteo.client import (
    MAX_QUERY_HOURS,
    Endpoint,
    OpenMeteoError,
    RequestNotSentError,
)
from pyracast.openmeteo.fetch import fetch_runs_from_store
from pyracast.openmeteo.public_store.child import HELD_UNUSABLE, NOT_READY, HeldSteps
from pyracast.openmeteo.series import Model, ModelSeries, Point
from pyracast.update_clock import in_update_window
from pyracast.weather_centres.country_runs import held_steps, refuse_copied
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
    items_that_failed,
    pending_attempt,
    reconcile_pending_feed_attempt,
    stop_extension,
    unanswered_reason,
    weather_attempt_at,
)
from .weather_history_reservations import (
    ArmedCall,
    ArmedCalls,
    BusyItem,
    ReservationDecision,
    ReservedCall,
    arm_history,
    arm_weather_calls,
    reserve_weather_call,
)
from .weather_history_spending import (
    STORE_HISTORY_DAYS as STORE_HISTORY_DAYS,
)
from .weather_history_spending import (
    BackgroundAllowance,
    background_allowance,
    open_file_items,
)
from .weather_history_state import weather_place_freed
from .weather_lanes import Answer, Departure, WeatherLanes

logger = logging.getLogger(__name__)

# Of a turn that asks one request after the other.
SLICE_CALLS = 100
DAYS_A_REQUEST = MAX_QUERY_HOURS // 24
# How soon a road without a place is asked again within a turn. The free service counts by the
# minute, of which our share is about six requests a second.
PLACE_WAIT_SECONDS = 1.0
# A turn that sent nothing lets another point go first; the point that lacks least would otherwise
# be chosen again at once.
UNSENT_REST = timedelta(seconds=10)


@dataclass(frozen=True)
class DeliveryLease:
    feed: WeatherFeed
    token: UUID
    # Where the turn is for earlier days: what it stood at when it was taken.
    earlier: WeatherPointSpend | None = None

    @property
    def extension(self) -> bool:
        return self.earlier is not None

    @property
    def failures(self) -> int:
        return self.earlier.extension_failures if self.earlier else self.feed.failures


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
        return DeliveryLease(feed, token, spend)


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
    if lease.extension and lease.failures and answered:
        WeatherPointSpend.objects.filter(**point_fields(feed)).update(extension_failures=0)
    if not lease.extension:
        refresh_progress(feed, sampled := now())
        rests = not (answered or DRAINING.is_set())
        if rests and feed.next_work_at and feed.next_work_at <= sampled:
            feed.next_work_at = sampled + UNSENT_REST
    refresh_extension_progress(feed, now())
    if not owns(feed, lease.token, WeatherFeedStatus.COLLECTING, now()):
        transaction.set_rollback(True)
        return
    if answered:
        transaction.on_commit(partial(weather_place_freed.send, WeatherFeed))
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
    beside: ArmedCall | None = None,
) -> DeliveryOutcome | None:
    """`beside` is a call that ran beside others, which the feed does not know as pending."""
    with _leased_feed(lease, now) as locked:
        if locked is None:
            return None
        feed, _ = locked
        sampled = now()
        if beside:
            feed.pending_attempt_token = beside.token
            feed.pending_attempt_recheck = beside.recheck
            feed.pending_attempt_is_extension = lease.extension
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


def _from_open_files(
    lease: DeliveryLease, access: Access, items: tuple[HistoryItem, ...], now: datetime
) -> frozenset[HistoryItem]:
    if access.road != Road.FREE or Road.STORE not in roads_in_use(Mode(lease.feed.mode)):
        return frozenset()
    return open_file_items(lease.feed, items, now - STORE_HISTORY_DAYS)


def _defer(
    lease: DeliveryLease, now: Callable[[], datetime], retry_at: Callable[[datetime], datetime]
) -> None:
    with _leased_feed(lease, now) as locked:
        if locked is None:
            return
        feed, sampled = locked
        if lease.extension:
            WeatherPointSpend.objects.filter(**point_fields(feed)).update(
                extension_next_attempt_at=retry_at(sampled)
            )
            _release_extension(feed)
            return
        _complete(feed, sampled, status=WeatherFeedStatus.ACTIVE, retry_at=retry_at(sampled))


def _defer_store_only(lease: DeliveryLease, now: Callable[[], datetime]) -> None:
    _defer(lease, now, lambda at: at + STORE_MISS_RETRY)


def _copy_not_read(lease: DeliveryLease, now: Callable[[], datetime]) -> None:
    """No run of our copy came to the point, and no other weather. That is one failure of the
    point, also where the turn ran out of time: without it such turns would follow for ever."""
    _delivery_failed(lease, now, WeatherHistoryStop.PROVIDER_UNAVAILABLE)


def _defer_contended(lease: DeliveryLease, now: Callable[[], datetime]) -> None:
    _defer(lease, now, lambda at: provider_retry.next_retry_at(at, 0))


def _readable(
    items: tuple[HistoryItem, ...], steps: Mapping[tuple[Model, datetime], HeldSteps]
) -> tuple[HistoryItem, ...]:
    """Without the runs whose copy turned out damaged: no store has them."""
    return tuple(
        item
        for item in items
        if (item.model, item.window.start) in steps or not only_in_our_copy(item)
    )


def _point_failed(
    feed: WeatherFeed, item: HistoryItem, response: ModelSeries | OpenMeteoError
) -> bool:
    """Of a run that only our copy has and that brought no weather, whether another would fare the
    same: the store gives the ground and the grid beside it. A bad run is left to the copy."""
    if not only_in_our_copy(item):
        return False
    bad = isinstance(response, ModelSeries) or response.code == HELD_UNUSABLE
    others = HostedRun.objects.filter(
        **point_fields(feed), kind="single_run", first_hour__lt=SINGLE_RUNS_FROM
    )
    if not (bad and others.exists()):
        return True
    refuse_copied(item)
    return False


def _read_from_store(
    lease: DeliveryLease,
    access: Access,
    item: HistoryItem,
    point: Point,
    now: Callable[[], datetime],
    within: Callable[[], bool],
    previous: DeliveryOutcome,
) -> Literal["fallback", "unread", "lost", "pause"] | DeliveryOutcome:
    steps = held_steps(point, (item,))
    if not _readable((item,), steps):
        return "fallback"
    reservation = reserve_weather_call(
        lease.feed.pk,
        lease.token,
        item,
        now=now,
        road=Road.STORE,
        extension=lease.extension,
        within_actor_time=within,
    )
    if not isinstance(reservation, ReservedCall):
        if reservation == ReservationDecision.LOST:
            return "lost"
        return "fallback" if within() else "pause"
    before_send = partial(
        arm_history,
        lease.feed.pk,
        lease.token,
        item,
        reservation,
        now,
        within,
    )
    response: ModelSeries | OpenMeteoError
    try:
        before_send()
        (response,) = fetch_runs_from_store(
            access.by(Road.STORE), point, [(item.model, item.window)], now=now, held=steps
        )
    except RequestNotSentError:
        return "pause"
    answer = response
    if isinstance(answer, ModelSeries) and not complete_store_response(point, item, answer):
        answer = OpenMeteoError(NOT_READY, retryable=True)
    attempt = settle_acquisition_attempt(reservation.token, answer, clock=now)
    if attempt.stored_run_id:
        record_hosted_arrival(item.model, item.window.start, now())
        accepted = _apply_response(lease, now, item, attempt, previous)
        return "lost" if accepted is None else accepted
    with _leased_feed(lease, now) as locked:
        if locked is None:
            return "lost"
        reconcile_pending_feed_attempt(locked[0], attempt, store_miss=True)
    return "unread" if _point_failed(lease.feed, item, response) else "fallback"


def _unnamed_backoff(
    lease: DeliveryLease,
    error: OpenMeteoError,
    outcome: DeliveryOutcome,
    now: Callable[[], datetime],
) -> datetime | None:
    """How long a refusal for too many requests counts that does not say so itself."""
    if error.status_code != 429 or error.retry_after_seconds is not None:
        return None
    failure = failed_attempt(
        lease.failures,
        reset=outcome is DeliveryOutcome.NEW_VERSION_STORED,
    )
    return failure.retry_at(now(), jitter_seconds=provider_retry.draw_jitter_seconds())


def _run_slice(  # noqa: C901
    lease: DeliveryLease,
    access: Access,
    items: tuple[HistoryItem, ...],
    now: Callable[[], datetime],
    within: Callable[[], bool],
    *,
    open_endpoints: frozenset[Endpoint],
) -> None:
    point = Point(float(lease.feed.latitude), float(lease.feed.longitude))
    calls = 0
    outcome = DeliveryOutcome.NEUTRAL
    remaining: set[HistoryItem] | None = None
    busy = False
    store_missed = store_failed = False
    filed = _from_open_files(lease, access, items, now())
    for item in items:
        if remaining is not None and item not in remaining:
            continue
        if calls >= SLICE_CALLS:
            break
        if item in filed:
            stored = _read_from_store(lease, access, item, point, now, within, outcome)
            if stored == "lost":
                return
            if stored == "pause":
                break
            if isinstance(stored, DeliveryOutcome):
                calls += 1
                if outcome is not DeliveryOutcome.NEW_VERSION_STORED:
                    outcome = stored
                continue
            store_failed |= stored == "unread"
            if item_spec(item.kind).endpoint not in open_endpoints:
                store_missed = True
                continue
        if only_in_our_copy(item):
            store_missed = True
            continue
        reservation = reserve_weather_call(
            lease.feed.pk,
            lease.token,
            item,
            now=now,
            road=access.road,
            extension=lease.extension,
            within_actor_time=within,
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
            within,
        )
        response: ModelSeries | OpenMeteoError
        backoff = None
        try:
            response = fetch_history_item(item, access, point, now=now, before_send=before_send)
        except RequestNotSentError:
            break
        except OpenMeteoError as error:
            response = error
            backoff = _unnamed_backoff(lease, error, outcome, now)
        calls += 1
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
        if not calls and store_missed and not store_failed and not busy:
            _defer_store_only(lease, now)
            return
        if (
            not calls
            and not store_failed
            and not busy
            and remaining is None
            and set(items).intersection(_items(lease, now()))
        ):
            _delivery_failed(lease, now, WeatherHistoryStop.PROCESSING_FAILED)
            return
    if store_failed and not calls:
        _copy_not_read(lease, now)
        return
    _finish_slice(lease, now, answered=calls > 0)


def _runs_beside(lease: DeliveryLease, access: Access) -> bool:
    """A trial asks one request after the other, each recorded on the feed before it is sent; so
    does the paid road, whose places are shared by several points."""
    feed, earlier = lease.feed, lease.earlier
    trial = earlier.extension_next_trial_at if earlier else feed.next_trial_at
    return access.road == Road.FREE and trial is None and feed.pending_attempt_token is None


# Each of these gives the point back, with a stop or a next attempt; after any other it asks on.
_ENDING = (
    *UNANSWERED,
    AttemptOutcome.UNSUPPORTED_REQUEST,
    AttemptOutcome.ACCESS_REFUSED,
    AttemptOutcome.AUTHENTICATION_FAILED,
    AttemptOutcome.QUOTA_EXCEEDED,
    AttemptOutcome.UNKNOWN_DENIAL,
)


def _is_wrong(response: ModelSeries | OpenMeteoError) -> bool:
    """Whether an answer is no weather, though the service answered and gave access."""
    if isinstance(response, OpenMeteoError):
        return classify_fault(response) in (
            *ABSENCE,
            AttemptOutcome.MALFORMED_RESPONSE,
            AttemptOutcome.UNSUPPORTED_REQUEST,
        )
    try:
        check_light(response)
    except SeriesMismatchError:
        return True
    return False


def _lasts(attempt: WeatherPurchaseAttempt) -> int:
    """A refused request stops its point and a refused access its road. Both outrank a failure
    that passes, after which the refused request would be made again, also by the paid road."""
    if attempt.outcome == AttemptOutcome.UNSUPPORTED_REQUEST:
        return 2
    return int(attempt.outcome not in UNANSWERED)


class _SideBySideTurn:
    """One point's turn on two lanes: runs of the public store, many by one reader, and beside them
    calls of the free service within its published minute."""

    def __init__(
        self,
        lease: DeliveryLease,
        items: tuple[HistoryItem, ...],
        access: Access,
        now: Callable[[], datetime],
        open_endpoints: frozenset[Endpoint],
    ) -> None:
        self._lease = lease
        self._items = items
        self._access = access
        self._now = now
        self._open = open_endpoints
        self._point = Point(float(lease.feed.latitude), float(lease.feed.longitude))
        filed = _from_open_files(lease, access, items, now())
        self._waiting = {
            Road.STORE: deque(item for item in items if item in filed),
            Road.FREE: deque(
                item for item in items if item not in filed and not only_in_our_copy(item)
            ),
        }
        self._outcome = DeliveryOutcome.NEUTRAL
        self._failed: tuple[ArmedCall, WeatherPurchaseAttempt] | None = None
        # Days that a request for several brought no weather of, in this turn or the one before.
        failed = items_that_failed(lease.feed)
        self._alone = {
            item for item in items if (item.model, item.kind, item.window.start) in failed
        }
        # Whether a count may stand that weather clears: of answers without any, and of an
        # extension's failures.
        earlier = lease.earlier
        self._misses = bool(
            earlier.extension_no_data_count or earlier.extension_failures
            if earlier
            else lease.feed.no_data_count
        )
        self._arrived: deque[Answer] = deque()
        # Requests at the wire that found no place on their road.
        self._ready: list[Departure] = []
        self._calls = 0
        self._busy = self._held_back = False
        self._store_missed = sum(map(len, self._waiting.values())) < len(items)
        # Whether a run of our copy did not come to the point, and whether any weather did.
        self._store_failed = self._stored = False
        self._over = self._lost = False

    def run(self, within: Callable[[], bool], sleep: Callable[[float], None]) -> None:
        with WeatherLanes(self._access, self._point, self._now) as lanes:
            try:
                self._ask(lanes, within, sleep)
            except Exception:
                # What was asked for is still kept: it would be asked for again.
                lanes.close()
                while lanes.under_way:
                    lanes.wait()
                    self._arrived.extend(lanes.answers())
                for answer in self._arrived:
                    with suppress(DatabaseError):
                        self._settle(answer)
                if self._failed and _lasts(self._failed[1]):
                    with suppress(DatabaseError):
                        self._finish()
                raise
        self._finish()

    def _ask(
        self, lanes: WeatherLanes, within: Callable[[], bool], sleep: Callable[[float], None]
    ) -> None:
        while True:
            for road, waiting in self._waiting.items():
                # Runs of one reader keep the places of the next until all of them are stored.
                if self._over or (road == Road.STORE and self._arrived):
                    continue
                places = min(lanes.places(road), len(waiting))
                if road == Road.FREE:
                    while waiting and places:
                        lanes.start(road, self._next_request())
                        places -= 1
                elif items := tuple(waiting.popleft() for _ in range(places)):
                    steps = held_steps(self._point, items)
                    if readable := _readable(items, steps):
                        lanes.start(road, readable, steps)
                    self._store_missed |= readable != items
            waited = not self._arrived
            if waited:
                if not lanes.under_way:
                    return
                if len(self._ready) == lanes.under_way:
                    sleep(PLACE_WAIT_SECONDS)
                else:
                    lanes.wait(PLACE_WAIT_SECONDS if self._ready else None)
                # Those of the free service first: one may be a refusal, which stops the next call.
                self._arrived.extend(
                    sorted(lanes.answers(), key=lambda answer: answer.road == Road.STORE)
                )
            if self._arrived:
                self._take(self._arrived[0])
                self._arrived.popleft()
            ready = lanes.departures()
            if waited:
                ready, self._ready = self._ready + ready, []
            self._let_leave(ready, within)

    def _next_request(self) -> tuple[HistoryItem, ...]:
        """What the next call of the free service asks for: many days of a fixed lead cost no more
        than one. Those of a failure or a wrong answer are asked alone, so that one holds back no
        other."""
        waiting = self._waiting[Road.FREE]
        days = [waiting.popleft()]
        if days[0].run_time is None and days[0] not in self._alone:
            # The newest wait first, so the days before are what follows.
            for item in tuple(waiting):
                if len(days) == DAYS_A_REQUEST:
                    break
                if (
                    item == replace(days[0], window=item.window)
                    and item.window.end == days[0].window.start
                    and item not in self._alone
                ):
                    days.insert(0, item)
                    waiting.remove(item)
        return tuple(days)

    def _let_leave(self, departures: list[Departure], within: Callable[[], bool]) -> None:
        """Books the requests that stand at the wire. Those without a place stay there, and those
        that get no call for another reason do not leave."""
        calls: dict[HistoryItem, ArmedCall] = {}
        full: set[HistoryItem] = set()
        try:
            for road in self._waiting:
                leaving = [ready.items for ready in departures if ready.road == road]
                items = [item for together in leaving for item in together]
                if road == Road.STORE:
                    # One reader takes them, but each is a call of its own.
                    leaving = [(item,) for item in items]
                if items:
                    armed = self._book(road, leaving, within)
                    calls |= {call.item: call for call in armed.calls}
                    if armed.end == ReservationDecision.WAIT:
                        full.update(items[armed.seen :])
        finally:
            for ready in departures:
                if full.issuperset(ready.items):
                    self._ready.append(ready)
                    continue
                self._waiting[ready.road].extendleft(
                    item for item in reversed(ready.items) if item in full
                )
                ready.calls.set_result(tuple(calls[item] for item in ready.items if item in calls))

    def _book(
        self, road: Road, requests: list[tuple[HistoryItem, ...]], within: Callable[[], bool]
    ) -> ArmedCalls:
        if self._over or (road == Road.FREE and self._failed):
            self._held_back = True
            return ArmedCalls()
        armed = arm_weather_calls(
            self._lease.feed.pk,
            self._lease.token,
            requests,
            now=self._now,
            road=road,
            extension=self._lease.extension,
            within_actor_time=within,
        )
        self._busy |= armed.busy
        items = [item for together in requests for item in together]
        match armed.end:
            case None | ReservationDecision.WAIT:
                pass
            case ReservationDecision.LOST:
                self._over = self._lost = True
            case ReservationDecision.CLOSED:
                self._waiting[road].extendleft(reversed(items[armed.seen :]))
                self._close(road)
            case ReservationDecision.ENTRY_LIMIT:
                self._lease.feed.entry_limit_reached = self._held_back = True
                left = set(delivery_items(self._lease.feed, self._now()))
                # The store charges no right of the point.
                self._waiting[Road.FREE] = deque(
                    item
                    for item in (*items[armed.seen :], *self._waiting[Road.FREE])
                    if item in left
                )
            case _:
                self._over = self._held_back = True
                self._waiting[road].extendleft(reversed(items[armed.seen :]))
        return armed

    def _close(self, road: Road) -> None:
        closed = self._waiting[road]
        self._waiting[road] = deque()
        if road == Road.FREE:
            self._open = frozenset()
            self._held_back = True
            return
        for item in reversed(closed):
            self._fall_back(item)

    def _fall_back(self, item: HistoryItem) -> None:
        if item_spec(item.kind).endpoint in self._open and not only_in_our_copy(item):
            self._waiting[Road.FREE].appendleft(item)
        else:
            self._store_missed = True

    def _settle(self, answer: Answer) -> WeatherPurchaseAttempt:
        item, response = answer.call.item, answer.response
        if ask_alone := answer.shared and _is_wrong(response):
            # It says nothing about a single day. The answer for the day alone decides.
            self._alone.add(item)
            response = OpenMeteoError("invalid_provider_schema", retryable=True)
        whole = (
            item.run_time is not None
            and isinstance(response, ModelSeries)
            and complete_store_response(self._point, item, response)
        )
        backoff = None
        if isinstance(response, OpenMeteoError):
            if answer.road != Road.STORE:
                backoff = _unnamed_backoff(self._lease, response, self._outcome, self._now)
        elif answer.road == Road.STORE and not whole:
            response = OpenMeteoError(NOT_READY, retryable=True)
        attempt = settle_acquisition_attempt(
            answer.call.token, response, clock=self._now, backoff=backoff
        )
        if whole and item.run_time and attempt.stored_run_id is not None:
            record_hosted_arrival(item.model, item.run_time, self._now())
        # One failure for the turn, counted when the other calls are back and the store is read.
        if (
            answer.road != Road.STORE
            and not ask_alone
            and attempt.outcome in _ENDING
            and (self._failed is None or _lasts(attempt) > _lasts(self._failed[1]))
        ):
            self._failed = answer.call, attempt
        return attempt

    def _take(self, answer: Answer) -> None:
        call, attempt = answer.call, self._settle(answer)
        self._stored |= attempt.stored_run_id is not None
        if answer.road == Road.STORE and attempt.stored_run_id is None:
            self._store_failed |= _point_failed(self._lease.feed, call.item, answer.response)
            self._fall_back(call.item)
            return
        self._calls += 1
        if answer.shared and call.item in self._alone:
            self._waiting[Road.FREE].appendleft(call.item)
        elif attempt.outcome in _ENDING:
            self._close(Road.FREE)
        elif not self._lost:
            self._apply(call, attempt)

    def _apply(self, call: ArmedCall, attempt: WeatherPurchaseAttempt) -> None:
        if (
            attempt.outcome == AttemptOutcome.STORED_USABLE
            and not self._misses
            and not call.recheck
        ):
            self._outcome = DeliveryOutcome.NEW_VERSION_STORED
            return
        accepted = _apply_response(
            self._lease, self._now, call.item, attempt, self._outcome, beside=call
        )
        if accepted is None:
            self._over = self._lost = True
            return
        self._misses = accepted is DeliveryOutcome.NEUTRAL
        if self._outcome is not DeliveryOutcome.NEW_VERSION_STORED:
            self._outcome = accepted

    def _finish(self) -> None:
        lease, now = self._lease, self._now
        if self._lost:
            return
        # A service that fails for now holds back no run of the open files: they go on in the next
        # turn, and its failure counts once they are in.
        if self._failed and not (self._waiting[Road.STORE] and not _lasts(self._failed[1])):
            call, attempt = self._failed
            _apply_response(lease, now, call.item, attempt, self._outcome, beside=call)
            return
        if self._store_failed and not self._stored:
            _copy_not_read(lease, now)
            return
        if not (self._calls or self._busy or self._held_back):
            if self._store_missed:
                _defer_store_only(lease, now)
                return
            if set(self._items).intersection(_items(lease, now())):
                _delivery_failed(lease, now, WeatherHistoryStop.PROCESSING_FAILED)
                return
        _finish_slice(lease, now, answered=self._calls > 0)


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
    if lease.failures % 2 and (other := next_open_road(mode, first, HISTORY_ENDPOINT, now)):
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

    def within() -> bool:
        return monotonic() < deadline and not DRAINING.is_set()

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
        by_road = access.by(road)
        if _runs_beside(lease, by_road):
            turn = _SideBySideTurn(lease, items, by_road, now, allowance.endpoints)
            turn.run(within, sleep)
            return
        _run_slice(
            lease,
            by_road,
            items,
            now,
            within,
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
