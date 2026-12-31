import logging
from collections.abc import Callable, Collection
from datetime import date, datetime
from decimal import Decimal
from functools import reduce
from operator import or_
from uuid import UUID, uuid4

from django.db import close_old_connections, transaction
from django.db.models import Q
from django.utils import timezone

from pyracast.background.failures import log_failure
from pyracast.openmeteo.series import Point

from .accounting import ARMED_CLAIM_TTL as ARMED_CLAIM_TTL
from .accounting import PRE_SEND_CLAIM_TTL as PRE_SEND_CLAIM_TTL
from .accounting import (
    arm_receipt,
    expire_armed,
    expire_standalone_receipt,
    lock_receipt,
    refund_unsent,
)
from .capacity import reservation_current
from .contracts import contract_sha256
from .extension_evidence import record_extension_result
from .models import (
    ACTIVE_CLAIMS,
    AttemptBuyer,
    AttemptPurpose,
    AttemptStatus,
    HostedRunRecheck,
    WeatherPurchaseAttempt,
    WeatherReceipt,
)
from .plan import HistoryItem
from .points import coordinate_decimal

logger = logging.getLogger(__name__)

_ITEM_KEY = (
    "latitude",
    "longitude",
    "model",
    "mode",
    "kind",
    "first_hour",
    "contract_sha256",
)

type Clock = Callable[[], datetime]
type PointKey = tuple[Decimal, Decimal, str]


def lock_items(
    point: Point, mode: str, items: Collection[HistoryItem]
) -> dict[HistoryItem, HostedRunRecheck]:
    rows = {
        item: HostedRunRecheck(
            latitude=coordinate_decimal(point.latitude),
            longitude=coordinate_decimal(point.longitude),
            model=item.model,
            mode=mode,
            kind=item.kind,
            first_hour=item.window.start,
            contract_sha256=contract_sha256(mode, item.model, item.kind),
        )
        for item in items
    }
    if not rows:
        return {}
    HostedRunRecheck.objects.bulk_create(rows.values(), ignore_conflicts=True)
    wanted = [Q(**{name: getattr(row, name) for name in _ITEM_KEY}) for row in rows.values()]
    locked = {
        tuple(getattr(row, name) for name in _ITEM_KEY): row
        for row in HostedRunRecheck.objects.filter(reduce(or_, wanted))
        .select_for_update()
        .order_by("pk")
    }
    return {
        item: locked[tuple(getattr(row, name) for name in _ITEM_KEY)] for item, row in rows.items()
    }


def lock_item(point: Point, mode: str, item: HistoryItem) -> HostedRunRecheck:
    return lock_items(point, mode, (item,))[item]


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


def _end_unsent(
    attempt: WeatherPurchaseAttempt, receipt: WeatherReceipt, now: datetime, status: AttemptStatus
) -> None:
    refund_unsent(receipt, now, status)
    if attempt.debit_month is not None:
        attempt.charge_refunded_at = now
    attempt.status = status
    attempt.settled_at = now
    attempt.save()
    release_claim(attempt)


def arm_attempt(
    attempt: WeatherPurchaseAttempt, now: datetime, *, receipt: WeatherReceipt, allowed: bool
) -> bool:
    if attempt.status != AttemptStatus.RESERVED or attempt.item.active_claim_token != attempt.token:
        return False
    if not allowed or now >= attempt.claim_expires_at or not reservation_current(receipt, now):
        _end_unsent(attempt, receipt, now, AttemptStatus.CANCELLED_UNSENT)
        return False
    arm_receipt(receipt, now)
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
        receipt = lock_receipt(current.token, refund=True)
        attempt = lock_attempt(current.token)
        now = clock()
        if attempt.status not in ACTIVE_CLAIMS or attempt.claim_expires_at > now:
            return False
        attempt.expired_at = now
        if attempt.status == AttemptStatus.RESERVED:
            _end_unsent(attempt, receipt, now, AttemptStatus.ABANDONED_UNSENT)
        else:
            expire_armed(receipt, now)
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
        WeatherReceipt.objects.filter(status__in=ACTIVE_CLAIMS, expires_at__lte=now())
        .select_related("attempt__item")
        .order_by("expires_at", "id")
        .only(
            "token",
            "attempt__id",
            "attempt__item__id",
            "attempt__item__latitude",
            "attempt__item__longitude",
            "attempt__item__mode",
        )[:limit]
    )
    affected: set[PointKey] = set()
    for receipt in due:
        attempt = receipt.attempt
        if attempt is None:
            try:
                expire_standalone_receipt(receipt.token, now)
            except Exception as error:
                log_failure(logger, "weather_receipt_expiry_failed", error)
                close_old_connections()
            continue
        item = attempt.item
        try:
            if expire_weather_claim(attempt.pk, clock=now):
                affected.add((item.latitude, item.longitude, item.mode))
        except Exception as error:
            log_failure(logger, "weather_claim_expiry_failed", error, attempt=attempt.pk)
            close_old_connections()
    return frozenset(affected)
