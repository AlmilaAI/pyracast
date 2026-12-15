from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime
from enum import Enum, auto
from uuid import UUID

from django.db import transaction

from pyracast.background.lease import owns, release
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
    WeatherHistoryHold,
    WeatherHistoryLoad,
    WeatherHistorySettings,
    WeatherHistoryStatus,
    WeatherPurchaseAttempt,
    monthly_history_limit,
)
from pyracast.hosted_weather.plan import HistoryItem
from pyracast.openmeteo.client import RequestNotSentError
from pyracast.plants.models import Plant
from pyracast.update_clock import in_update_window

from .retrospective_throttle import live_priority
from .weather_history_attempts import (
    next_history_trial_at,
    pending_attempt,
    reconcile_pending_load_attempt,
    weather_attempt_at,
)
from .weather_history_planning import (
    delivery_scope,
    item_in_scope,
    pending_purchase,
)
from .weather_history_spending import hold_blocks, in_month_end_guard, month_start
from .weather_history_state import PENDING_FIELDS, cancel_load, lock_history_plant

MINIMUM_REQUEST_LEASE = ARMED_CLAIM_TTL


@dataclass(frozen=True)
class LoadIdentity:
    load_id: int
    plant_id: int
    region_id: int
    tenant_id: int

    @classmethod
    def for_load(cls, load_id: int) -> LoadIdentity | None:
        scope = (
            WeatherHistoryLoad.objects.filter(pk=load_id)
            .values_list("plant_id", "plant__region_id", "plant__region__tenant_id")
            .first()
        )
        return None if scope is None else cls(load_id, *scope)

    def lock(self) -> tuple[WeatherHistoryLoad, Plant] | None:
        plant = lock_history_plant(self.tenant_id, self.region_id, self.plant_id)
        if plant is None:
            return None
        load = (
            WeatherHistoryLoad.objects.select_for_update()
            .filter(pk=self.load_id, plant=plant)
            .first()
        )
        return None if load is None else (load, plant)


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
    LIMIT = auto()
    LOST = auto()


@dataclass(frozen=True)
class BusyItem:
    retry_at: datetime


def request_fits_lease(expires: datetime | None, now: datetime) -> bool:
    return expires is not None and expires - now >= MINIMUM_REQUEST_LEASE


def _request_closed(
    load: WeatherHistoryLoad,
    hold: WeatherHistoryHold,
    sampled: datetime,
    within_actor_time: Callable[[], bool],
) -> bool:
    trial = load.pending_attempt_prev_trial_at if load.pending_attempt_trial else load.next_trial_at
    due_at = weather_attempt_at(load.next_attempt_at, trial)
    return (
        in_update_window(sampled)
        or in_month_end_guard(sampled)
        or hold_blocks(hold, sampled)
        or (due_at is not None and due_at > sampled)
        or not within_actor_time()
        or not request_fits_lease(load.lease_expires_at, sampled)
    )


def _limit(load: WeatherHistoryLoad, *, validated_response: bool) -> None:
    load.status = WeatherHistoryStatus.LIMIT
    load.dispatched_at = None
    load.next_attempt_at = None
    if validated_response:
        load.failures = 0
    release(load)
    load.save(
        update_fields=(
            "status",
            "stop_reason",
            "dispatched_at",
            "next_attempt_at",
            "failures",
            "lease_token",
            "lease_expires_at",
        )
    )


def reserve_weather_call(
    load_id: int,
    token: UUID,
    item: HistoryItem,
    *,
    now: Callable[[], datetime],
    within_actor_time: Callable[[], bool] = lambda: True,
    validated_response: bool = False,
) -> ReservedCall | BusyItem | ReservationDecision:
    identity = LoadIdentity.for_load(load_id)
    if identity is None:
        return ReservationDecision.LOST
    for _ in range(3):
        try:
            with transaction.atomic(durable=True):
                result = _reserve(identity, token, item, now, within_actor_time, validated_response)
        except MonthChangedError:
            continue
        if not isinstance(result, WeatherPurchaseAttempt):
            return result
        expire_weather_claim(result.pk, clock=now)
    return ReservationDecision.PAUSE


def _reserve(
    identity: LoadIdentity,
    token: UUID,
    item: HistoryItem,
    now: Callable[[], datetime],
    within_actor_time: Callable[[], bool],
    validated_response: bool,
) -> ReservedCall | BusyItem | ReservationDecision | WeatherPurchaseAttempt:
    locked = identity.lock()
    if locked is None:
        return ReservationDecision.LOST
    load, plant = locked
    sampled = now()
    if not owns(load, token, WeatherHistoryStatus.LOADING, sampled):
        return ReservationDecision.LOST
    if previous := pending_attempt(load):
        if previous.status in ACTIVE_CLAIMS:
            return previous if previous.claim_expires_at <= sampled else ReservationDecision.PAUSE
        reconcile_pending_load_attempt(load, previous)
        if load.status != WeatherHistoryStatus.LOADING:
            return ReservationDecision.LOST
    if not request_fits_lease(load.lease_expires_at, sampled) or not within_actor_time():
        return ReservationDecision.PAUSE
    scope = delivery_scope(load, plant, sampled, remember_meter_days=True)
    if scope is None:
        cancel_load(load, sampled)
        return ReservationDecision.LOST
    if not item_in_scope(scope, load, item):
        return ReservationDecision.SKIP
    hold = WeatherHistoryHold.objects.select_for_update().get(pk=1)
    if hold_blocks(hold, now()):
        return ReservationDecision.PAUSE
    settings = WeatherHistorySettings.objects.select_for_update().get(pk=1)
    sampled = now()
    if _request_closed(load, hold, sampled, within_actor_time) or live_priority(sampled):
        return ReservationDecision.PAUSE
    month = month_start(sampled)
    allowance = lock_allowance(month)
    receipt = lock_item(scope.site.point, load.mode, item)
    purchase = pending_purchase(scope, load, item, now(), own=receipt.active_claim_token)
    if purchase is None:
        return ReservationDecision.SKIP
    if receipt.active_claim_token:
        active = WeatherPurchaseAttempt.objects.get(token=receipt.active_claim_token)
        return active if active.claim_expires_at <= now() else BusyItem(active.claim_expires_at)
    if live_priority(now()):
        return ReservationDecision.PAUSE
    sampled = now()
    if _request_closed(load, hold, sampled, within_actor_time):
        return ReservationDecision.PAUSE
    if month != month_start(sampled):
        raise MonthChangedError
    if load.calls >= settings.calls_per_load or allowance.calls >= monthly_history_limit(
        settings.calls_per_month
    ):
        _limit(load, validated_response=validated_response)
        return ReservationDecision.LIMIT
    trial = load.next_trial_at is not None
    purpose = (
        AttemptPurpose.RECHECK
        if purchase.recheck
        else AttemptPurpose.REPAIR
        if purchase.version > 1
        else AttemptPurpose.INITIAL
    )
    attempt = reserve_attempt(
        receipt,
        purchase.version,
        sampled,
        purpose=purpose,
        opportunity=load.created_at,
        month=month,
    )
    allowance.calls += 1
    allowance.save(update_fields=("calls",))
    load.pending_attempt_token = attempt.token
    load.pending_attempt_trial = trial
    load.pending_attempt_recheck = purchase.recheck
    load.pending_attempt_prev_trial_at = load.next_trial_at
    load.calls += 1
    if trial:
        load.next_trial_at = next_history_trial_at(now())
    load.save(update_fields=("calls", "next_trial_at", *PENDING_FIELDS))
    final = now()
    if _request_closed(load, hold, final, within_actor_time):
        transaction.set_rollback(True)
        return ReservationDecision.PAUSE
    if month != month_start(final):
        raise MonthChangedError
    return ReservedCall(purchase.version, sampled, attempt.token, month, trial, purchase.recheck)


class MonthChangedError(Exception):
    pass


def arm_history(
    identity: LoadIdentity,
    token: UUID,
    item: HistoryItem,
    reservation: ReservedCall,
    now: Callable[[], datetime],
    within_actor_time: Callable[[], bool],
) -> None:
    with transaction.atomic(durable=True):
        locked = identity.lock()
        hold = WeatherHistoryHold.objects.select_for_update().get(pk=1)
        WeatherHistorySettings.objects.select_for_update().get(pk=1)
        lock_allowance(reservation.debit_month)
        attempt = lock_attempt(reservation.token)
        allowed = False
        if locked:
            load, plant = locked
            scope = delivery_scope(load, plant, now(), remember_meter_days=True)
            if (
                scope
                and load.pending_attempt_token == attempt.token
                and item_in_scope(scope, load, item)
            ):
                purchase = pending_purchase(scope, load, item, now(), own=attempt.token)
                allowed = bool(
                    purchase
                    and purchase.version == attempt.target_version
                    and not live_priority(now())
                )
        sampled = now()
        allowed = bool(
            allowed
            and locked
            and owns(locked[0], token, WeatherHistoryStatus.LOADING, sampled)
            and request_fits_lease(locked[0].lease_expires_at, sampled)
            and within_actor_time()
            and not in_update_window(sampled)
            and not in_month_end_guard(sampled)
            and month_start(sampled) == reservation.debit_month
            and not hold_blocks(hold, sampled)
        )
        if arm_attempt(attempt, sampled, allowed=allowed):
            return
        if locked and locked[0].pending_attempt_token == attempt.token:
            reconcile_pending_load_attempt(locked[0], attempt)
    raise RequestNotSentError
