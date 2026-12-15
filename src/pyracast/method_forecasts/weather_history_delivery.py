import logging
import time
from collections.abc import Callable, Iterator, Set
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import Enum, auto
from uuid import UUID

from django.db import IntegrityError, transaction
from django.utils import timezone

from pyracast.background.admission import lock_admission
from pyracast.background.claims import claim_unless_contended
from pyracast.background.deadlines import LAST_REQUEST_START, LEASE
from pyracast.background.failures import log_failure
from pyracast.background.lease import held, owns, release, take
from pyracast.forecast_method.contract import Site
from pyracast.forecast_method.weather_selection import daylight_starts
from pyracast.hosted_weather.completeness import SETTLED_AFTER
from pyracast.hosted_weather.fetching import fetch_history_item
from pyracast.hosted_weather.models import (
    HISTORY_NO_DATA_THRESHOLD,
    WeatherHistoryHold,
    WeatherHistoryLoad,
    WeatherHistoryStatus,
    WeatherHistoryStop,
)
from pyracast.hosted_weather.plan import HistoryItem, run_published_at
from pyracast.hosted_weather.rechecks import record_fixed_recheck, record_named_recheck
from pyracast.hosted_weather.selection import history_item_key, metadata_valid
from pyracast.hosted_weather.store import SeriesMismatch, store_series
from pyracast.openmeteo.access import Access, configured_access
from pyracast.openmeteo.client import OpenMeteoError
from pyracast.openmeteo.series import Model, ModelSeries, Point, Variable
from pyracast.plants.models import Plant
from pyracast.update_clock import in_update_window

from .background_admission import BackgroundKind, mark_background_served, may_claim_background
from .weather_history_attempts import (
    DeliveryOutcome,
    failed_attempt,
    next_history_trial_at,
    weather_attempt_at,
)
from .weather_history_planning import delivery_items, delivery_scope, item_in_scope
from .weather_history_reservations import (
    LoadIdentity,
    ReservationDecision,
    ReservedCall,
    request_fits_lease,
    reserve_weather_call,
)
from .weather_history_spending import history_hold, hold_blocks, in_month_end_guard, month_start
from .weather_history_state import cancel_load

logger = logging.getLogger(__name__)

SLICE_CALLS = 20
PACE_SECONDS = 1.0
NAMED_RUN_GRACE = timedelta(hours=24)
ACCESS_FAILURES = frozenset({"provider_access_denied", "paid_mode_required", "invalid_api_key"})
UNREADABLE_FAILURES = frozenset(
    {"invalid_provider_schema", "unsafe_provider_response", "provider_response_too_large"}
)


@dataclass(frozen=True)
class DeliveryLease:
    identity: LoadIdentity
    load: WeatherHistoryLoad
    plant: Plant
    token: UUID


@dataclass(frozen=True)
class HistoryPurchase:
    item: HistoryItem
    reservation: ReservedCall
    started_at: datetime


class ProviderFault(Enum):
    NO_DATA = auto()
    ACCESS = auto()
    RETRY = auto()


def _claim(identity: LoadIdentity, now: Callable[[], datetime]) -> DeliveryLease | None:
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
    *,
    error: OpenMeteoError | None = None,
    stored_series: bool = False,
) -> None:
    with _leased_load(lease, now) as locked:
        if locked is None:
            return
        load, sampled = locked
        hold = None
        if error is not None and error.status_code == 429:
            hold = WeatherHistoryHold.objects.select_for_update().get(pk=1)
            sampled = now()
            if not owns(load, lease.token, WeatherHistoryStatus.LOADING, sampled):
                return
        attempt = failed_attempt(load.failures, reset=stored_series)
        load.failures = attempt.failures
        retry_at = attempt.retry_at(sampled, error.retry_after_seconds if error else None)
        if hold is not None and (hold.until is None or hold.until < retry_at):
            hold.until = retry_at
            hold.save(update_fields=("until",))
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


def _usable_response(point: Point, series: ModelSeries) -> bool:
    if not metadata_valid(series.cell.latitude, series.cell.longitude, series.cell.elevation_m):
        return False
    site = Site(point.latitude, point.longitude, series.cell.elevation_m)
    daylight = daylight_starts(site, tuple(hour.start for hour in series.hours))
    required = (
        Variable.SHORTWAVE_RADIATION,
        Variable.DIRECT_NORMAL_IRRADIANCE,
        Variable.DIFFUSE_RADIATION,
        Variable.TEMPERATURE_2M,
    )
    return any(
        hour.start in daylight and all(hour.values[field] is not None for field in required)
        for hour in series.hours
    )


def _record_series(
    lease: DeliveryLease,
    now: Callable[[], datetime],
    point: Point,
    purchase: HistoryPurchase,
    series: ModelSeries,
) -> DeliveryOutcome | None:
    try:
        with _leased_load(lease, now) as locked:
            if locked is None:
                return None
            load, _ = locked
            stored = store_series(
                purchase.item, series, point, version=purchase.reservation.version
            )
            usable = stored != "slot_blocked" and _usable_response(point, series)
            item = purchase.item
            if not usable and stored == "stored" and item.run_time is not None:
                if series.requests[0].fetched_at - item.run_time >= SETTLED_AFTER:
                    record_named_recheck(load, item, now())
                else:
                    _defer_item(load, item, _grace_end(item.model, item.run_time))
            sampled = _checked_response_at(lease, load, now, item)
            if sampled is None:
                transaction.set_rollback(True)
                return None
            if not usable:
                if stored == "stored" and not purchase.reservation.recheck:
                    _count_first_miss(load, sampled)
                if load.next_trial_at is not None:
                    _end_trial_claim(lease, load, now)
                    return None
                return DeliveryOutcome.NEUTRAL
            if load.no_data_count:
                load.no_data_count = 0
                load.next_trial_at = None
                load.save(update_fields=("no_data_count", "next_trial_at"))
            outcome = (
                DeliveryOutcome.NEW_VERSION_STORED
                if stored == "stored"
                else DeliveryOutcome.VALIDATED_HELD
            )
            if purchase.reservation.trial:
                _end_trial_claim(lease, load, now, outcome)
                return None
            return outcome
    except SeriesMismatch:
        _stop(lease, now, WeatherHistoryStop.UNREADABLE_RESPONSE)
        return None


def _grace_end(model: Model, run_time: datetime) -> datetime:
    return run_published_at(model, run_time) + NAMED_RUN_GRACE


def _deferral(item: HistoryItem, attempted_at: datetime) -> datetime | None:
    if item.run_time is None:
        return None
    cutoff = _grace_end(item.model, item.run_time)
    return cutoff if attempted_at < cutoff else None


def _defer_item(load: WeatherHistoryLoad, item: HistoryItem, until: datetime) -> None:
    load.set_aside.setdefault(history_item_key(item), {})["deferred_until"] = until.isoformat()
    load.save(update_fields=("set_aside",))


def _count_first_miss(load: WeatherHistoryLoad, sampled: datetime) -> None:
    load.no_data_count = min(load.no_data_count + 1, HISTORY_NO_DATA_THRESHOLD)
    if load.no_data_count == HISTORY_NO_DATA_THRESHOLD:
        trial_at = next_history_trial_at(sampled)
        load.next_trial_at = max(trial_at, load.next_trial_at or trial_at)
    load.save(update_fields=("no_data_count", "next_trial_at"))


def _record_mature_miss(
    lease: DeliveryLease,
    load: WeatherHistoryLoad,
    now: Callable[[], datetime],
    purchase: HistoryPurchase,
    observed_at: datetime,
) -> bool:
    item = purchase.item
    if item.run_time is not None:
        record_named_recheck(load, item, observed_at)
    else:
        record_fixed_recheck(load, item, observed_at)
    sampled = _checked_response_at(lease, load, now, item)
    if sampled is None:
        transaction.set_rollback(True)
        return False
    if not purchase.reservation.recheck:
        _count_first_miss(load, sampled)
    return True


def _handle_missing(
    lease: DeliveryLease,
    now: Callable[[], datetime],
    purchase: HistoryPurchase,
) -> bool:
    cutoff = _deferral(purchase.item, purchase.started_at)
    with _leased_load(lease, now) as locked:
        if locked is None:
            return False
        load, sampled = locked
        if cutoff is not None:
            _defer_item(load, purchase.item, cutoff)
        elif not _record_mature_miss(lease, load, now, purchase, sampled):
            return False
        if load.next_trial_at is not None:
            _end_trial_claim(lease, load, now)
            return False
    return True


def _classify_fault(error: OpenMeteoError) -> ProviderFault | WeatherHistoryStop:
    if error.code == "provider_run_empty" or (
        error.status_code == 400 and error.reason is not None
    ):
        return ProviderFault.NO_DATA
    if error.code in ACCESS_FAILURES:
        return ProviderFault.ACCESS
    if error.retryable:
        return ProviderFault.RETRY
    if error.code in UNREADABLE_FAILURES:
        return WeatherHistoryStop.UNREADABLE_RESPONSE
    return WeatherHistoryStop.REQUEST_REFUSED


def _handle_fault(
    lease: DeliveryLease,
    now: Callable[[], datetime],
    purchase: HistoryPurchase,
    outcome: DeliveryOutcome,
    error: OpenMeteoError,
) -> bool:
    fault = _classify_fault(error)
    if fault is ProviderFault.NO_DATA:
        return _handle_missing(lease, now, purchase)
    if isinstance(fault, WeatherHistoryStop):
        _stop(lease, now, fault)
    elif fault is ProviderFault.ACCESS:
        _refuse_access(lease, now)
    else:
        _delivery_failed(
            lease,
            now,
            WeatherHistoryStop.PROVIDER_UNAVAILABLE,
            error=error,
            stored_series=outcome is DeliveryOutcome.NEW_VERSION_STORED,
        )
    return False


def _finish_slice(
    lease: DeliveryLease,
    now: Callable[[], datetime],
    outcome: DeliveryOutcome,
    *,
    more: bool,
    skipped: Set[HistoryItem] = frozenset(),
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
            _finish_load(load, sampled, outcome, more=more)


def _can_send(
    lease: DeliveryLease, reservation: ReservedCall, started_at: datetime, within_time: bool
) -> bool:
    return (
        within_time
        and not in_update_window(started_at)
        and not in_month_end_guard(started_at)
        and request_fits_lease(lease.load.lease_expires_at, started_at)
        and month_start(started_at) == month_start(reservation.started_at)
    )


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
        if reservation == ReservationDecision.SKIP:
            skipped.add(item)
            continue
        if reservation in (ReservationDecision.LOST, ReservationDecision.LIMIT):
            return
        if isinstance(reservation, ReservationDecision):
            break
        started_at = now()
        if not _can_send(lease, reservation, started_at, monotonic() < deadline):
            break
        purchase = HistoryPurchase(item, reservation, started_at)
        calls += 1
        response: ModelSeries | OpenMeteoError
        try:
            response = fetch_history_item(item, access, point, now=now)
        except OpenMeteoError as error:
            response = error
        next_start = monotonic() + PACE_SECONDS
        if isinstance(response, OpenMeteoError):
            if not _handle_fault(lease, now, purchase, outcome, response):
                return
            continue
        accepted = _record_series(lease, now, point, purchase, response)
        if accepted is None:
            return
        if outcome is not DeliveryOutcome.NEW_VERSION_STORED:
            outcome = accepted
    else:
        _finish_slice(lease, now, outcome, more=False, skipped=skipped)
        return
    _finish_slice(lease, now, outcome, more=True)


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
    lease = claim_unless_contended("load_weather_history", load_id, lambda: _claim(identity, now))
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
