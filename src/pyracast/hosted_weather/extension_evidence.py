from datetime import datetime
from typing import cast
from zoneinfo import ZoneInfo

from pyracast.openmeteo.access import Mode
from pyracast.openmeteo.series import HourWindow, Model

from .contracts import feed_contract_sha256
from .models import (
    AttemptOutcome,
    AttemptStatus,
    WeatherExtensionDay,
    WeatherExtensionSpan,
    WeatherFeed,
    WeatherPurchaseAttempt,
)
from .models import WeatherExtensionDayStatus as Status
from .plan import DAY, HistoryItem, Kind, candidate_days, ordinary_start


def _status(attempt: WeatherPurchaseAttempt) -> Status:
    if attempt.status == AttemptStatus.EXPIRED_IN_FLIGHT:
        return Status.TRANSIENT_FAILURE
    match attempt.outcome:
        case AttemptOutcome.STORED_USABLE | AttemptOutcome.REUSED_EQUAL:
            # Availability is published after commit. Only selection can settle each local day.
            return Status.AWAITING_PUBLICATION
        case AttemptOutcome.STORED_UNUSABLE:
            return Status.UNUSABLE_STORED
        case AttemptOutcome.EXPLICIT_EMPTY | AttemptOutcome.VERIFIED_ABSENCE:
            return Status.CONFIRMED_ABSENCE
        case AttemptOutcome.SLOT_BLOCKED:
            return Status.PERMANENT_GAP
        case AttemptOutcome.FIXED_CONFLICT_RETAINED | AttemptOutcome.WITHHELD_CONFLICT:
            return Status.CONFLICT_BLOCKED
        case AttemptOutcome.WITHDRAWN_REPEAT:
            return Status.WITHDRAWN
        case (
            AttemptOutcome.UNSUPPORTED_REQUEST
            | AttemptOutcome.MALFORMED_RESPONSE
            | AttemptOutcome.ACCESS_REFUSED
            | AttemptOutcome.AUTHENTICATION_FAILED
            | AttemptOutcome.QUOTA_EXCEEDED
            | AttemptOutcome.UNKNOWN_DENIAL
        ):
            return Status.REQUEST_REFUSED
        case _:
            return Status.TRANSIENT_FAILURE


def record_extension_result(attempt: WeatherPurchaseAttempt, now: datetime) -> None:
    if attempt.slot_at is not None:
        return
    item = attempt.item
    spans = list(
        WeatherExtensionSpan.objects.filter(
            latitude=item.latitude,
            longitude=item.longitude,
            mode=item.mode,
            first_day__lte=item.first_hour.date() + 2 * DAY,
            until_day__gt=item.first_hour.date(),
        ).values_list("first_day", "until_day")
    )
    if not spans:
        return
    feed = WeatherFeed.objects.filter(
        latitude=item.latitude,
        longitude=item.longitude,
        mode=item.mode,
        contract_sha256=feed_contract_sha256(Mode(item.mode)),
    ).first()
    if not feed or item.first_hour >= ordinary_start(
        feed.entry_first_day, ZoneInfo(feed.timezone), item.kind
    ):
        return
    named = item.kind == "single_run"
    purchase = HistoryItem(
        Model(item.model),
        cast(Kind, item.kind),
        item.first_hour if named else None,
        HourWindow(item.first_hour, item.first_hour + (3 if named else 1) * DAY),
    )
    status = _status(attempt)
    for day in candidate_days(purchase, ZoneInfo(feed.timezone)):
        if not any(first <= day < end for first, end in spans):
            continue
        row, _ = WeatherExtensionDay.objects.select_for_update().get_or_create(
            latitude=item.latitude,
            longitude=item.longitude,
            mode=item.mode,
            model=item.model,
            kind=item.kind,
            first_hour=item.first_hour,
            day=day,
            defaults={"status": Status.TRANSIENT_FAILURE, "recorded_at": now},
        )
        if (
            row.resolved_contract_sha256 == item.contract_sha256
            or attempt.generation < item.last_validated_generation
        ):
            continue
        if status != Status.AWAITING_PUBLICATION or not row.last_attempt_id:
            row.status = status
            row.recorded_at = now
        row.last_attempt = attempt
        row.resolved_at = row.resolved_run = None
        row.resolved_contract_sha256 = ""
        row.save()
