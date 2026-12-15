import logging
import time
from collections.abc import Callable, Iterator, Set
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from functools import partial
from uuid import UUID

from django.db import IntegrityError, transaction
from django.utils import timezone

from pyracast.background.admission import lock_admission
from pyracast.background.claims import claim_unless_contended
from pyracast.background.deadlines import LAST_REQUEST_START, LEASE
from pyracast.background.failures import log_failure
from pyracast.background.lease import held, owns, release, take
from pyracast.hosted_weather.coordination import expire_weather_claim
from pyracast.hosted_weather.fetching import fetch_history_item
from pyracast.hosted_weather.models import (
    ACTIVE_CLAIMS,
    AttemptOutcome,
    WeatherAcquisitionAttempt,
    WeatherHistoryHold,
    WeatherHistoryLoad,
    WeatherHistoryStatus,
    WeatherHistoryStop,
)
from pyracast.hosted_weather.plan import HistoryItem
from pyracast.hosted_weather.settlement import settle_acquisition_attempt
from pyracast.openmeteo.access import Access, configured_access
from pyracast.openmeteo.client import OpenMeteoError, RequestNotSentError
from pyracast.openmeteo.series import ModelSeries, Point
from pyracast.plants.models import Plant
from pyracast.update_clock import in_update_window

from .background_admission import BackgroundKind, mark_background_served, may_claim_background
from .weather_history_attempts import (
    DeliveryOutcome,
    failed_attempt,
    pending_attempt,
    reconcile_pending_load_attempt,
    weather_attempt_at,
)
from .weather_history_planning import delivery_items, delivery_scope, item_in_scope, remaining_work
from .weather_history_reservations import (
    BusyItem,
    LoadIdentity,
    ReservationDecision,
    arm_history,
    reserve_weather_call,
)
from .weather_history_spending import history_hold, hold_blocks
from .weather_history_state import cancel_load

logger = logging.getLogger(__name__)

SLICE_CALLS = 20
PACE_SECONDS = 1.0


@dataclass(frozen=True)
class DeliveryLease:
    identity: LoadIdentity
    load: WeatherHistoryLoad
    plant: Plant
    token: UUID


def _claim_after_expiry(
    identity: LoadIdentity, now: Callable[[], datetime]
) -> DeliveryLease | None:
    for _ in range(3):
        result = _claim(identity, now)
        if not isinstance(result, WeatherAcquisitionAttempt):
            return result
        expire_weather_claim(result.pk, clock=now)
    return None


def _claim(
    identity: LoadIdentity, now: Callable[[], datetime]
) -> DeliveryLease | WeatherAcquisitionAttempt | None:
    with transaction.atomic():
        lock_admission()
        locked = identity.lock()
        if locked is None:
            return None
        load, plant = locked
        sampled = now()
        if load.status not in (
            WeatherHistoryStatus.QUEUED,
            WeatherHistoryStatus.LIMIT,
            WeatherHistoryStatus.LOADING,
        ) or held(load, WeatherHistoryStatus.LOADING, sampled):
            return None
        if previous := pending_attempt(load):
            if previous.status in ACTIVE_CLAIMS:
                return previous if previous.claim_expires_at <= sampled else None
            reconcile_pending_load_attempt(load, previous)
            if load.status == WeatherHistoryStatus.STOPPED:
                return None
        due_at = weather_attempt_at(load.next_attempt_at, load.next_trial_at)
        if (
            (due_at is not None and due_at > sampled)
            or hold_blocks(history_hold(), sampled)
            or not may_claim_background(sampled, BackgroundKind.WEATHER, load.pk)
        ):
            WeatherHistoryLoad.objects.filter(pk=load.pk).update(dispatched_at=None)
            return None
        sampled = now()
        if delivery_scope(load, plant, sampled, remember_meter_days=True) is None:
            cancel_load(load, sampled)
            return None
        admitted = may_claim_background(now(), BackgroundKind.WEATHER, load.pk)
        sampled = now()
        if not admitted or in_update_window(sampled):
            WeatherHistoryLoad.objects.filter(pk=load.pk).update(dispatched_at=None)
            return None
        token = take(load, WeatherHistoryStatus.LOADING, sampled, LEASE)
        load.dispatched_at = None
        load.next_attempt_at = None
        load.save(
            update_fields=(
                "status",
                "attempts",
                "lease_token",
                "lease_expires_at",
                "dispatched_at",
                "next_attempt_at",
            )
        )
        mark_background_served(plant.pk, sampled)
        return DeliveryLease(identity, load, plant, token)


@contextmanager
def _leased_load(
    lease: DeliveryLease, now: Callable[[], datetime]
) -> Iterator[tuple[WeatherHistoryLoad, datetime] | None]:
    with transaction.atomic():
        locked = lease.identity.lock()
        sampled = now()
        if locked is None:
            yield None
            return
        load, plant = locked
        if not owns(load, lease.token, WeatherHistoryStatus.LOADING, sampled):
            yield None
            return
        if delivery_scope(load, plant, sampled, remember_meter_days=True) is None:
            cancel_load(load, sampled)
            yield None
            return
        load.plant = plant
        sampled = now()
        yield (
            (load, sampled)
            if owns(load, lease.token, WeatherHistoryStatus.LOADING, sampled)
            else None
        )


def _complete(
    load: WeatherHistoryLoad,
    now: datetime,
    *,
    status: WeatherHistoryStatus,
    reason: str = "",
    retry_at: datetime | None = None,
) -> None:
    load.status = status
    load.stop_reason = reason
    load.finished_at = now if status == WeatherHistoryStatus.FINISHED else None
    load.next_attempt_at = retry_at
    load.dispatched_at = None
    release(load)
    load.save(
        update_fields=(
            "status",
            "stop_reason",
            "finished_at",
            "next_attempt_at",
            "dispatched_at",
            "lease_token",
            "lease_expires_at",
            "failures",
        )
    )


def _delivery_failed(
    lease: DeliveryLease,
    now: Callable[[], datetime],
    reason: WeatherHistoryStop,
) -> None:
    with _leased_load(lease, now) as locked:
        if locked is None:
            return
        load, sampled = locked
        attempt = failed_attempt(load.failures)
        load.failures = attempt.failures
        retry_at = attempt.retry_at(sampled, None)
        if attempt.stopped:
            _complete(load, sampled, status=WeatherHistoryStatus.STOPPED, reason=reason)
        else:
            _complete(load, sampled, status=WeatherHistoryStatus.QUEUED, retry_at=retry_at)


def _stop(lease: DeliveryLease, now: Callable[[], datetime], reason: WeatherHistoryStop) -> None:
    with _leased_load(lease, now) as locked:
        if locked is not None:
            load, sampled = locked
            _complete(load, sampled, status=WeatherHistoryStatus.STOPPED, reason=reason)


def _refuse_access(lease: DeliveryLease, now: Callable[[], datetime]) -> None:
    with _leased_load(lease, now) as locked:
        if locked is None:
            return
        load, _ = locked
        hold = WeatherHistoryHold.objects.select_for_update().get(pk=1)
        sampled = now()
        if not owns(load, lease.token, WeatherHistoryStatus.LOADING, sampled):
            return
        hold.access_refused = True
        hold.save(update_fields=("access_refused",))
        _complete(load, sampled, status=WeatherHistoryStatus.QUEUED)


def _checked_response_at(
    lease: DeliveryLease, load: WeatherHistoryLoad, now: Callable[[], datetime], item: HistoryItem
) -> datetime | None:
    scope = delivery_scope(load, load.plant, now(), remember_meter_days=True)
    if scope is None or not item_in_scope(scope, load, item):
        return None
    sampled = now()
    return sampled if owns(load, lease.token, WeatherHistoryStatus.LOADING, sampled) else None


def _finish_load(
    load: WeatherHistoryLoad, sampled: datetime, outcome: DeliveryOutcome, *, more: bool
) -> None:
    if not more or outcome is not DeliveryOutcome.NEUTRAL:
        load.failures = 0
    status = WeatherHistoryStatus.QUEUED if more else WeatherHistoryStatus.FINISHED
    _complete(load, sampled, status=status)


def _end_trial_claim(
    lease: DeliveryLease,
    load: WeatherHistoryLoad,
    now: Callable[[], datetime],
    outcome: DeliveryOutcome = DeliveryOutcome.NEUTRAL,
) -> None:
    more = bool(delivery_items(load, load.plant, now()))
    sampled = now()
    if not owns(load, lease.token, WeatherHistoryStatus.LOADING, sampled):
        transaction.set_rollback(True)
        return
    _finish_load(load, sampled, outcome, more=more)


def _apply_response(
    lease: DeliveryLease,
    now: Callable[[], datetime],
    item: HistoryItem,
    attempt: WeatherAcquisitionAttempt,
    previous: DeliveryOutcome,
) -> DeliveryOutcome | None:
    with _leased_load(lease, now) as locked:
        if locked is None:
            return None
        load, _ = locked
        sampled = _checked_response_at(lease, load, now, item)
        if sampled is None or load.pending_attempt_token != attempt.token:
            return None
        trial = load.pending_attempt_trial
        accepted = reconcile_pending_load_attempt(load, attempt)
        if load.status == WeatherHistoryStatus.STOPPED:
            return None
        if attempt.outcome == AttemptOutcome.ACCESS_REFUSED:
            _complete(load, sampled, status=WeatherHistoryStatus.QUEUED)
            return None
        if attempt.outcome in (AttemptOutcome.TRANSIENT_FAILURE, AttemptOutcome.RATE_LIMITED):
            failure = failed_attempt(
                load.failures, reset=previous is DeliveryOutcome.NEW_VERSION_STORED
            )
            load.failures = failure.failures
            if failure.stopped:
                _complete(
                    load,
                    sampled,
                    status=WeatherHistoryStatus.STOPPED,
                    reason=WeatherHistoryStop.PROVIDER_UNAVAILABLE,
                )
            else:
                _complete(
                    load,
                    sampled,
                    status=WeatherHistoryStatus.QUEUED,
                    retry_at=attempt.retry_after_until or failure.retry_at(sampled, None),
                )
            return None
        if trial or load.next_trial_at is not None:
            _end_trial_claim(lease, load, now, accepted)
            return None
        return accepted


def _finish_slice(
    lease: DeliveryLease,
    now: Callable[[], datetime],
    outcome: DeliveryOutcome,
    *,
    more: bool,
    skipped: Set[HistoryItem] = frozenset(),
    busy_until: datetime | None = None,
) -> None:
    with _leased_load(lease, now) as locked:
        if locked is not None:
            load, sampled = locked
            if skipped:
                pending = delivery_items(load, load.plant, sampled)
                sampled = now()
                if not owns(load, lease.token, WeatherHistoryStatus.LOADING, sampled):
                    return
                if not skipped.isdisjoint(pending):
                    raise RuntimeError("Weather history skipped a still-deliverable item.")
            if busy_until is not None:
                _complete(load, sampled, status=WeatherHistoryStatus.QUEUED, retry_at=busy_until)
                return
            if not more:
                scope = delivery_scope(load, load.plant, sampled)
                if scope and scope.days:
                    work = remaining_work(scope, load, sampled, load.first_day)
                    sampled = now()
                    if not owns(load, lease.token, WeatherHistoryStatus.LOADING, sampled):
                        return
                    if work.deliverable:
                        more = True
                    elif (
                        work.busy_count or work.pending_publication_count or work.retry_after_count
                    ):
                        _complete(
                            load,
                            sampled,
                            status=WeatherHistoryStatus.QUEUED,
                            retry_at=work.deferred_until,
                        )
                        return
            _finish_load(load, sampled, outcome, more=more)


def _run_slice(
    lease: DeliveryLease,
    access: Access,
    items: tuple[HistoryItem, ...],
    now: Callable[[], datetime],
    monotonic: Callable[[], float],
    sleep: Callable[[float], None],
    deadline: float,
) -> None:
    point = Point(float(lease.load.latitude), float(lease.load.longitude))
    calls = 0
    next_start = monotonic()
    outcome = DeliveryOutcome.NEUTRAL
    skipped: set[HistoryItem] = set()
    busy_until: datetime | None = None
    for item in items:
        if calls >= SLICE_CALLS:
            break
        if (delay := next_start - monotonic()) > 0:
            sleep(delay)
        reservation = reserve_weather_call(
            lease.load.pk,
            lease.token,
            item,
            now=now,
            within_actor_time=lambda: monotonic() < deadline,
            validated_response=outcome is not DeliveryOutcome.NEUTRAL,
        )
        if isinstance(reservation, BusyItem):
            busy_until = min(busy_until or reservation.retry_at, reservation.retry_at)
            continue
        if reservation == ReservationDecision.SKIP:
            skipped.add(item)
            continue
        if reservation in (ReservationDecision.LOST, ReservationDecision.LIMIT):
            return
        if isinstance(reservation, ReservationDecision):
            break
        before_send = partial(
            arm_history,
            lease.identity,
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
                    lease.load.failures, reset=outcome is DeliveryOutcome.NEW_VERSION_STORED
                )
                backoff = failure.retry_at(now(), None)
        calls += 1
        next_start = monotonic() + PACE_SECONDS
        attempt = settle_acquisition_attempt(
            reservation.token, response, clock=now, backoff=backoff
        )
        accepted = _apply_response(lease, now, item, attempt, outcome)
        if accepted is None:
            return
        if outcome is not DeliveryOutcome.NEW_VERSION_STORED:
            outcome = accepted
    else:
        _finish_slice(lease, now, outcome, more=False, skipped=skipped, busy_until=busy_until)
        return
    _finish_slice(lease, now, outcome, more=True, busy_until=busy_until)


def deliver_weather_history(
    load_id: int,
    *,
    monotonic: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
) -> None:
    deadline = monotonic() + LAST_REQUEST_START.total_seconds()
    identity = LoadIdentity.for_load(load_id)
    if identity is None:
        return
    now = timezone.now
    lease = claim_unless_contended(
        "load_weather_history", load_id, lambda: _claim_after_expiry(identity, now)
    )
    if lease is None:
        return
    try:
        items = delivery_items(lease.load, lease.plant, now())
        if not items:
            _finish_slice(lease, now, DeliveryOutcome.NEUTRAL, more=False)
            return
        try:
            access = configured_access()
        except OpenMeteoError:
            _refuse_access(lease, now)
            return
        if access.mode != lease.load.mode:
            _refuse_access(lease, now)
            return
        _run_slice(lease, access, items, now, monotonic, sleep, deadline)
    except Exception as error:
        log_failure(logger, "weather_history_delivery_failed", error, load=load_id)
        if isinstance(error, IntegrityError):
            _stop(lease, now, WeatherHistoryStop.PROCESSING_FAILED)
        else:
            _delivery_failed(lease, now, WeatherHistoryStop.PROCESSING_FAILED)
    finally:
        WeatherHistoryLoad.objects.filter(pk=load_id, fenced_token=lease.token).update(
            fenced_token=None, fenced_until=None
        )
