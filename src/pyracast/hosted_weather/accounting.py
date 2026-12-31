from collections.abc import Callable
from datetime import datetime, timedelta
from decimal import Decimal
from uuid import UUID, uuid4

from django.db import transaction

from pyracast.background.deadlines import PROVIDER_REQUEST
from pyracast.openmeteo.access import OPEN_FILES, Mode
from pyracast.openmeteo.client import ExchangeOutcome, ExchangeSpec

from .capacity import ZERO, Admission, lock_service
from .incidents import observe_exchange
from .models import (
    ACTIVE_CLAIMS,
    OPERATIONS,
    RECEIPT_TIMES,
    SATELLITE_USAGES,
    AttemptStatus,
    ChargeBucket,
    HostedRunRecheck,
    Usage,
    WeatherPeriod,
    WeatherPointRepairAllowance,
    WeatherPointSpend,
    WeatherPurchaseAttempt,
    WeatherReceipt,
    WeatherService,
    WeatherUsage,
)

PRE_SEND_CLAIM_TTL = timedelta(seconds=10)
ARMED_CLAIM_TTL = PROVIDER_REQUEST + PRE_SEND_CLAIM_TTL
SATELLITE_PURPOSES = {
    Usage.SATELLITE: "outage_scan",
    Usage.SATELLITE_BACKFILL: "outage_backfill",
}


def _post(
    receipt: WeatherReceipt,
    *,
    calls: int = 0,
    billed: Decimal = ZERO,
    reported: Decimal = ZERO,
    ambiguous: int = 0,
) -> None:
    total, _ = WeatherUsage.objects.get_or_create(
        service_id=receipt.service_id, utc_date=receipt.utc_date, usage_class=receipt.usage_class
    )
    total.calls += calls
    total.billed_weight += billed
    total.reported_weight += reported
    total.ambiguous_calls += ambiguous
    total.ambiguous_weight += receipt.estimated_weight * ambiguous
    total.save()
    period = receipt.period
    if not period and ambiguous < 0:
        # A statement may have incorporated the expired request before its answer arrived.
        period = (
            WeatherPeriod.objects.filter(
                service_id=receipt.service_id,
                starts_at__date__lte=receipt.utc_date,
                ends_at__date__gte=receipt.utc_date,
                opening_verified=True,
            )
            .order_by("-starts_at")
            .first()
        )
    if period:
        if receipt.usage_class in OPERATIONS:
            period.ops_calls += calls
            period.ops_weight += billed
            period.ops_reported_weight += reported
        else:
            period.non_ops_calls += calls
            period.non_ops_weight += billed
            period.non_ops_reported_weight += reported
        period.ambiguous_calls += ambiguous
        period.ambiguous_weight += receipt.estimated_weight * ambiguous
        period.save()


def _is_part(receipt: WeatherReceipt) -> bool:
    """Of a request that another receipt counts and pays for."""
    return (
        receipt.attempt_id is not None
        and not receipt.estimated_weight
        and receipt.service.mode not in OPEN_FILES
    )


def reserve_receipt(
    service: WeatherService,
    decision: Admission,
    spec: ExchangeSpec,
    usage: Usage,
    at: datetime,
    *,
    attempt: WeatherPurchaseAttempt | None = None,
    bucket: str = "",
    purpose: str = "diagnostic",
    request_points: list[tuple[float, float]] | None = None,
) -> WeatherReceipt:
    receipt = WeatherReceipt(
        service=service,
        terms=decision.terms,
        period=decision.period,
        token=attempt.token if attempt else uuid4(),
        attempt=attempt,
        credential_generation=service.credential_generation,
        utc_date=at.date(),
        usage_class=usage,
        purpose=attempt.purpose if attempt else SATELLITE_PURPOSES.get(usage, purpose),
        request_points=request_points,
        endpoint=spec.endpoint,
        exchange_kind=spec.kind,
        site_scoped=usage in SATELLITE_USAGES,
        estimated_weight=decision.weight,
        billed_weight=decision.weight,
        reserved_at=at,
        expires_at=at + PRE_SEND_CLAIM_TTL,
    )
    if bucket and attempt:
        receipt.point_latitude = attempt.item.latitude
        receipt.point_longitude = attempt.item.longitude
        receipt.point_mode = attempt.item.mode
        receipt.debit_month = attempt.debit_month
        receipt.charge_bucket = bucket
    _post(receipt, calls=int(not _is_part(receipt)), billed=decision.weight)
    receipt.save()
    return receipt


def point_charge(
    receipt: WeatherReceipt, *, lock: bool
) -> WeatherPointSpend | WeatherPointRepairAllowance | None:
    if receipt.charge_bucket not in (ChargeBucket.ENTRY, ChargeBucket.REPAIR):
        return None
    lat, lon = receipt.point_latitude, receipt.point_longitude
    if lat is None or lon is None:
        raise ValueError("Missing point on charged receipt")
    if receipt.charge_bucket == ChargeBucket.ENTRY:
        entries = WeatherPointSpend.objects.all()
        if lock:
            entries = entries.select_for_update()
        return entries.get(latitude=lat, longitude=lon, mode=receipt.point_mode)
    if receipt.debit_month is None:
        raise ValueError("Missing repair month")
    repairs = WeatherPointRepairAllowance.objects.all()
    if lock:
        WeatherPointSpend.objects.select_for_update().get(
            latitude=lat, longitude=lon, mode=receipt.point_mode
        )
        repairs = repairs.select_for_update()
    return repairs.get(
        latitude=lat, longitude=lon, mode=receipt.point_mode, month=receipt.debit_month
    )


def lock_receipt(token: UUID, *, refund: bool = False) -> WeatherReceipt:
    pin = WeatherReceipt.objects.select_related("service").get(token=token)
    if refund and pin.status == AttemptStatus.RESERVED:
        point_charge(pin, lock=True)
    service = lock_service(pin.service.mode)
    receipt = (
        WeatherReceipt.objects.select_related("terms", "period")
        .select_for_update(of=("self",))
        .get(token=token)
    )
    receipt.service = service
    return receipt


def _close(receipt: WeatherReceipt, now: datetime, status: AttemptStatus) -> None:
    receipt.status = status
    receipt.processing_released = True
    receipt.processing_released_at = receipt.processing_released_at or now
    if receipt.site_scoped:
        for field in RECEIPT_TIMES:
            setattr(receipt, field, None)
    receipt.save()


def refund_unsent(receipt: WeatherReceipt, now: datetime, status: AttemptStatus) -> None:
    # The point row is already locked before the service, even when the feed was replaced.
    point = point_charge(receipt, lock=False)
    if isinstance(point, WeatherPointSpend):
        point.entry_calls -= 1
        point.save(update_fields=["entry_calls"])
    elif point:
        point.calls -= 1
        point.save(update_fields=["calls"])
    _post(receipt, calls=-int(not _is_part(receipt)), billed=-receipt.billed_weight)
    receipt.charge_refunded = True
    receipt.refunded_at = now
    receipt.billed_weight = ZERO
    receipt.outcome = status
    _close(receipt, now, status)


def _record_free_satellite_charge(
    service: WeatherService, at: datetime, weight: Decimal, now: datetime
) -> None:
    cutoff = now.timestamp() - 86400
    kept = [entry for entry in service.free_satellite_charges if entry["at"] > cutoff]
    kept.append({"at": at.timestamp(), "w": str(weight)})
    service.free_satellite_charges = kept
    service.save(update_fields=["free_satellite_charges"])


def arm_receipt(receipt: WeatherReceipt, now: datetime) -> None:
    receipt.status = AttemptStatus.ARMED
    receipt.armed_at = now
    receipt.expires_at = now + ARMED_CLAIM_TTL
    receipt.possible_transmission = True
    receipt.save()
    if receipt.site_scoped and receipt.service.mode == Mode.FREE and receipt.billed_weight > 0:
        _record_free_satellite_charge(receipt.service, now, receipt.billed_weight, now)


def expire_armed(receipt: WeatherReceipt, now: datetime) -> None:
    _post(receipt, ambiguous=int(not _is_part(receipt)))
    receipt.outcome = AttemptStatus.EXPIRED_IN_FLIGHT
    _close(receipt, now, AttemptStatus.EXPIRED_IN_FLIGHT)


def settle_receipt(
    receipt: WeatherReceipt,
    result: ExchangeOutcome,
    now: datetime,
    *,
    item: HostedRunRecheck | None = None,
) -> None:
    if receipt.status not in (AttemptStatus.ARMED, AttemptStatus.EXPIRED_IN_FLIGHT):
        return
    part = _is_part(receipt)
    reported = None if part else result.reported_cost
    delta = ZERO
    if reported is not None:
        receipt.reported_weight = reported
        receipt.reported_cost_status = "valid"
        receipt.weight_reconciled = True
        receipt.weight_reconciled_at = now
        if reported > receipt.estimated_weight:
            receipt.reported_cost_status = "exceeded_estimate"
            delta = reported - receipt.estimated_weight
            receipt.billed_weight = reported
    elif result.reported_cost_invalid:
        receipt.reported_cost_status = "invalid_header"
    late = receipt.status == AttemptStatus.EXPIRED_IN_FLIGHT
    if late or reported is not None:
        _post(receipt, billed=delta, reported=reported or ZERO, ambiguous=-int(late and not part))
    if delta > 0 and receipt.site_scoped and receipt.service.mode == Mode.FREE:
        _record_free_satellite_charge(receipt.service, receipt.armed_at or now, delta, now)
    receipt.http_status = result.status_code
    receipt.outcome = result.error_code or "success"
    receipt.settled_at = now
    observe_exchange(receipt.service, receipt, result, now, item)
    _close(receipt, now, AttemptStatus.SETTLED)


@transaction.atomic(durable=True)
def expire_standalone_receipt(token: UUID, clock: Callable[[], datetime]) -> None:
    receipt = lock_receipt(token)
    now = clock()
    if receipt.status not in ACTIVE_CLAIMS or not receipt.expires_at or receipt.expires_at > now:
        return
    if receipt.status == AttemptStatus.RESERVED:
        refund_unsent(receipt, now, AttemptStatus.ABANDONED_UNSENT)
    else:
        expire_armed(receipt, now)
