import logging
from collections.abc import Callable
from datetime import date, datetime, timedelta
from decimal import Decimal
from uuid import UUID, uuid4

from django.db import close_old_connections, transaction
from django.utils import timezone

from pyracast.background.deadlines import PROVIDER_REQUEST
from pyracast.background.failures import log_failure
from pyracast.openmeteo.series import Point

from .contracts import contract_sha256
from .extension_evidence import record_extension_result
from .models import (
    ACTIVE_CLAIMS,
    AttemptBuyer,
    AttemptPurpose,
    AttemptStatus,
    HostedRunRecheck,
    WeatherHistoryAllowance,
    WeatherLiveFeedback,
    WeatherPurchaseAttempt,
)
from .plan import HistoryItem
from .points import coordinate_decimal

logger = logging.getLogger(__name__)

type Clock = Callable[[], datetime]
type PointKey = tuple[Decimal, Decimal, str]
PRE_SEND_CLAIM_TTL = timedelta(seconds=10)
ARMED_CLAIM_TTL = PROVIDER_REQUEST + PRE_SEND_CLAIM_TTL


def lock_item(point: Point, mode: str, item: HistoryItem) -> HostedRunRecheck:
    key = dict(
        latitude=coordinate_decimal(point.latitude),
        longitude=coordinate_decimal(point.longitude),
        model=item.model,
        mode=mode,
        kind=item.kind,
        first_hour=item.window.start,
        contract_sha256=contract_sha256(mode, item.model, item.kind),
    )
    HostedRunRecheck.objects.bulk_create([HostedRunRecheck(**key)], ignore_conflicts=True)
    return HostedRunRecheck.objects.select_for_update().get(**key)


def lock_allowance(month: date) -> WeatherHistoryAllowance:
    WeatherHistoryAllowance.objects.bulk_create(
        [WeatherHistoryAllowance(month=month)], ignore_conflicts=True
    )
    return WeatherHistoryAllowance.objects.select_for_update().get(month=month)


def lock_feedback(mode: str, slot: datetime) -> WeatherLiveFeedback:
    WeatherLiveFeedback.objects.bulk_create(
        [WeatherLiveFeedback(mode=mode, slot_at=slot)], ignore_conflicts=True
    )
    return WeatherLiveFeedback.objects.select_for_update().get(mode=mode, slot_at=slot)


def reserve_attempt(
    item: HostedRunRecheck,
    version: int,
    now: datetime,
    *,
    purpose: AttemptPurpose,
    opportunity: datetime,
    slot: datetime | None = None,
    month: date | None = None,
) -> WeatherPurchaseAttempt:
    attempt = WeatherPurchaseAttempt.objects.create(
        token=uuid4(),
        item=item,
        generation=item.next_generation,
        target_version=version,
        buyer=AttemptBuyer.HISTORY if month else AttemptBuyer.MORNING,
        purpose=purpose,
        opportunity_at=opportunity,
        slot_at=slot,
        debit_month=month,
        reserved_at=now,
        claim_expires_at=now + PRE_SEND_CLAIM_TTL,
        status=AttemptStatus.RESERVED,
    )
    item.next_generation += 1
    item.last_attempted_version = version
    item.active_claim_token = attempt.token
    item.active_claim_expires_at = attempt.claim_expires_at
    item.save(
        update_fields=(
            "next_generation",
            "last_attempted_version",
            "active_claim_token",
            "active_claim_expires_at",
        )
    )
    return attempt


def lock_attempt(token: UUID) -> WeatherPurchaseAttempt:
    item_id = WeatherPurchaseAttempt.objects.values_list("item_id", flat=True).get(token=token)
    item = HostedRunRecheck.objects.select_for_update().get(pk=item_id)
    attempt = WeatherPurchaseAttempt.objects.select_for_update().get(token=token)
    attempt.item = item
    return attempt


def release_claim(attempt: WeatherPurchaseAttempt) -> None:
    item = attempt.item
    if item.active_claim_token == attempt.token:
        item.active_claim_token = None
        item.active_claim_expires_at = None
        item.save(update_fields=("active_claim_token", "active_claim_expires_at"))


def _end_unsent(attempt: WeatherPurchaseAttempt, now: datetime, status: AttemptStatus) -> None:
    if attempt.debit_month is not None:
        allowance = WeatherHistoryAllowance.objects.get(month=attempt.debit_month)
        allowance.calls -= 1
        allowance.save(update_fields=("calls",))
        attempt.charge_refunded_at = now
    attempt.status = status
    attempt.settled_at = now
    attempt.save()
    release_claim(attempt)


def arm_attempt(attempt: WeatherPurchaseAttempt, now: datetime, *, allowed: bool) -> bool:
    if attempt.status != AttemptStatus.RESERVED or attempt.item.active_claim_token != attempt.token:
        return False
    if not allowed or now >= attempt.claim_expires_at:
        _end_unsent(attempt, now, AttemptStatus.CANCELLED_UNSENT)
        return False
    attempt.status = AttemptStatus.ARMED
    attempt.armed_at = now
    attempt.claim_expires_at = now + ARMED_CLAIM_TTL
    attempt.save(update_fields=("status", "armed_at", "claim_expires_at"))
    attempt.item.active_claim_expires_at = attempt.claim_expires_at
    attempt.item.save(update_fields=("active_claim_expires_at",))
    return True


def expire_weather_claim(attempt_id: int, *, clock: Clock) -> bool:
    # Leave the buyer transaction before taking a possibly different month's lock.
    with transaction.atomic(durable=True):
        current = WeatherPurchaseAttempt.objects.get(pk=attempt_id)
        if current.status == AttemptStatus.RESERVED and current.debit_month is not None:
            lock_allowance(current.debit_month)
        attempt = lock_attempt(current.token)
        now = clock()
        if attempt.status not in ACTIVE_CLAIMS or attempt.claim_expires_at > now:
            return False
        attempt.expired_at = now
        if attempt.status == AttemptStatus.RESERVED:
            _end_unsent(attempt, now, AttemptStatus.ABANDONED_UNSENT)
        else:
            attempt.status = AttemptStatus.EXPIRED_IN_FLIGHT
            attempt.save(update_fields=("status", "expired_at"))
            release_claim(attempt)
            record_extension_result(attempt, now)
        return True


def sweep_expired_weather_claims(
    *, clock: Clock | None = None, limit: int = 100
) -> frozenset[PointKey]:
    now = clock or timezone.now
    due = (
        WeatherPurchaseAttempt.objects.filter(status__in=ACTIVE_CLAIMS, claim_expires_at__lte=now())
        .order_by("claim_expires_at", "id")
        .values_list("pk", "item__latitude", "item__longitude", "item__mode")[:limit]
    )
    affected: set[PointKey] = set()
    for pk, lat, lon, mode in due:
        try:
            if expire_weather_claim(pk, clock=now):
                affected.add((lat, lon, mode))
        except Exception as error:
            log_failure(logger, "weather_claim_expiry_failed", error, attempt=pk)
            close_old_connections()
    return frozenset(affected)
