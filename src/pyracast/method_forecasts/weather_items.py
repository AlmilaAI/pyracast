from datetime import datetime

from pyracast.hosted_weather.completeness import SETTLED_AFTER
from pyracast.hosted_weather.models import RecheckCause
from pyracast.hosted_weather.selection import HeldItem


def eligible(held: HeldItem, before: datetime) -> bool:
    receipt = held.coordination
    if held.withdrawn_at:
        return bool(receipt and receipt.cause == RecheckCause.WITHDRAWN_REPAIR and receipt.due_at)
    if held.invalid_fetched_at is not None:
        if not receipt or not receipt.due_at:
            return False
        if held.invalid_fetched_at - receipt.first_hour < SETTLED_AFTER:
            return (
                receipt.cause == RecheckCause.YOUNG_DEFERRAL
                and receipt.due_at > held.invalid_fetched_at
            )
        return bool(
            receipt.cause != RecheckCause.YOUNG_DEFERRAL
            and receipt.recorded_at
            and receipt.recorded_at >= held.invalid_fetched_at
        )
    if held.buyable(before):
        return True
    return bool(
        receipt
        and receipt.cause
        and receipt.cause != RecheckCause.YOUNG_DEFERRAL
        and receipt.recorded_at
        and held.effective_fetched_at
        and receipt.recorded_at >= held.effective_fetched_at
    )
