from datetime import date, datetime
from zoneinfo import ZoneInfo

from pyracast.hosted_weather.completeness import SETTLED_AFTER
from pyracast.hosted_weather.models import RecheckCause
from pyracast.hosted_weather.plan import DAY, EVENING_MODELS, NAMED_RUN_LOOKBACK, HistoryItem
from pyracast.hosted_weather.selection import HeldItem
from pyracast.openmeteo.series import HOUR


def candidate_days(item: HistoryItem, zone: ZoneInfo) -> tuple[date, ...]:
    start = item.window.start
    candidates: tuple[date, ...]
    if item.run_time is None:
        candidates = tuple(
            dict.fromkeys(at.astimezone(zone).date() for at in (start, item.window.end - HOUR))
        )
    else:
        # The morning gate for evening models precedes their midnight run's publication.
        first_offset = 1 if start.hour == 18 or item.model in EVENING_MODELS else 0
        candidates = tuple(
            start.date() + i * DAY for i in range(first_offset, NAMED_RUN_LOOKBACK.days + 1)
        )
    return candidates


def eligible(held: HeldItem, before: datetime) -> bool:
    receipt = held.coordination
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
