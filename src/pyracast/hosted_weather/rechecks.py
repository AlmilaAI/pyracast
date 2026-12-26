from datetime import UTC, datetime, timedelta
from enum import Enum, auto
from itertools import takewhile

from django.db.models import QuerySet

from pyracast.background.lease import release
from pyracast.openmeteo.access import OPEN_FILES, Mode
from pyracast.openmeteo.series import Model

from .answers import compatible, physical_runs, usable_run
from .completeness import SETTLED_AFTER
from .models import (
    HISTORY_NO_DATA_THRESHOLD,
    AttemptBuyer,
    AttemptOutcome,
    AttemptStatus,
    HostedRunAvailability,
    HostedRunRecheck,
    RecheckCause,
    WeatherFeed,
    WeatherFeedStatus,
    WeatherHistoryStop,
    WeatherPurchaseAttempt,
)
from .plan import DAY, run_published_at
from .selection import active_contracts
from .withdrawals import coverage_without

HISTORY_RECHECK_INTERVAL = timedelta(days=30)
MAX_FAILURES = 6
FAULTY_ITEM_GAPS = (timedelta(hours=1), timedelta(hours=6), timedelta(hours=24))
FAULTS = (AttemptOutcome.MALFORMED_RESPONSE, AttemptOutcome.TRANSIENT_FAILURE)
ABSENCE = (AttemptOutcome.EXPLICIT_EMPTY, AttemptOutcome.VERIFIED_ABSENCE)


def grace_end(model: str, start: datetime) -> datetime:
    return run_published_at(Model(model), start) + DAY


def observe(
    attempt: WeatherPurchaseAttempt,
    now: datetime,
    *,
    usable: bool | None = None,
    fetched_at: datetime | None = None,
) -> None:
    item = attempt.item
    if fetched_at is not None:
        item.last_confirmed_fetched_at = max(
            fetched_at, item.last_confirmed_fetched_at or fetched_at
        )
    repair = item.cause == RecheckCause.WITHDRAWN_REPAIR
    if (repair or not usable) and attempt.generation < item.last_validated_generation:
        if fetched_at is not None:
            item.save(update_fields=("last_confirmed_fetched_at",))
        return
    rows = [] if usable else physical_runs(item)
    if repair or any(hasattr(row, "withdrawal") for row in rows):
        item.last_validated_generation = attempt.generation
        item.last_validated_outcome = attempt.outcome
        if repair and attempt.armed_at and item.due_at and attempt.armed_at >= item.due_at:
            item.cause = ""
            item.due_at = None
            item.recorded_at = now
            item.recovery_observed_at = now
        item.save()
        return
    covered = usable or any(compatible(row, item) and usable_run(row) for row in rows)
    if covered and attempt.outcome == AttemptOutcome.UNSUPPORTED_REQUEST:
        return
    item.last_validated_generation = max(attempt.generation, item.last_validated_generation)
    item.last_validated_outcome = attempt.outcome
    if attempt.outcome == AttemptOutcome.UNSUPPORTED_REQUEST:
        item.save(update_fields=("last_validated_generation", "last_validated_outcome"))
        return
    item.recorded_at = now
    if attempt.target_version > 1:
        item.recovery_observed_at = max(now, item.recovery_observed_at or now)
    if covered or (fetched_at and item.kind != "single_run"):
        item.cause = ""
        item.due_at = None
        item.retry_after_until = None
    elif item.kind == "single_run" and (
        fetched_at < item.first_hour + SETTLED_AFTER
        if fetched_at
        else attempt.armed_at is not None
        and attempt.armed_at < grace_end(item.model, item.first_hour)
    ):
        item.cause = RecheckCause.YOUNG_DEFERRAL
        item.due_at = grace_end(item.model, item.first_hour)
    else:
        item.cause = (
            RecheckCause.MATURE_UNUSABLE_STORED
            if fetched_at
            else RecheckCause.MATURE_CONFIRMED_ABSENCE
        )
        item.due_at = max(now + HISTORY_RECHECK_INTERVAL, item.due_at or now)
    item.save()


def set_aside_items() -> QuerySet[HostedRunRecheck]:
    return HostedRunRecheck.objects.filter(
        active_contracts(Mode.PAID, ""),
        mode=Mode.PAID,
        last_validated_outcome__in=FAULTS,
        due_at__isnull=False,
    ).order_by("latitude", "longitude", "model", "-first_hour")


def _faulty_gap(attempt: WeatherPurchaseAttempt) -> timedelta | None:
    earlier = (
        attempt.item.attempts.filter(
            buyer=AttemptBuyer.HISTORY,
            status=AttemptStatus.SETTLED,
            generation__lt=attempt.generation,
        )
        .exclude(weatherreceipt__service__mode__in=OPEN_FILES)
        .order_by("-generation")
        .values_list("outcome", "settled_at")[: MAX_FAILURES + len(FAULTY_ITEM_GAPS)]
    )
    streak = list(takewhile(lambda row: row[0] in FAULTS, earlier))
    unreadable = sum(outcome == AttemptOutcome.MALFORMED_RESPONSE for outcome, _ in streak)
    if attempt.outcome == AttemptOutcome.MALFORMED_RESPONSE:
        return (*FAULTY_ITEM_GAPS, HISTORY_RECHECK_INTERVAL)[min(unreadable, len(FAULTY_ITEM_GAPS))]
    failed = len(streak) - unreadable + 1
    # While the service answers nobody, the failure is its own and not the span's.
    if (
        failed < MAX_FAILURES
        or not HostedRunAvailability.objects.filter(available_at__gt=streak[-1][1]).exists()
    ):
        return None
    return FAULTY_ITEM_GAPS[min(failed - MAX_FAILURES, len(FAULTY_ITEM_GAPS) - 1)]


def defer_faulty_item(attempt: WeatherPurchaseAttempt, now: datetime) -> None:
    """Ask for a span with bad answers later, so that it cannot hold up the rest of the history."""
    item = attempt.item
    if attempt.outcome not in FAULTS or attempt.generation < item.last_validated_generation:
        return
    gap = _faulty_gap(attempt)
    if gap is None:
        return
    item.last_validated_generation = attempt.generation
    item.last_validated_outcome = attempt.outcome
    if item.cause in ("", RecheckCause.YOUNG_DEFERRAL):
        item.cause = RecheckCause.LEGACY_AMBIGUOUS_RECHECK
    item.recorded_at = now
    item.due_at = now + gap
    item.save()


HISTORY_TRIAL_INTERVAL = timedelta(hours=1)


class DeliveryOutcome(Enum):
    NEUTRAL = auto()
    VALIDATED_HELD = auto()
    NEW_VERSION_STORED = auto()


def next_history_trial_at(now: datetime) -> datetime:
    return now.astimezone(UTC) + HISTORY_TRIAL_INTERVAL


def _count_first_miss(feed: WeatherFeed, observed: datetime) -> None:
    feed.no_data_count = min(HISTORY_NO_DATA_THRESHOLD, feed.no_data_count + 1)
    if feed.no_data_count == HISTORY_NO_DATA_THRESHOLD:
        due = next_history_trial_at(observed)
        feed.next_trial_at = max(feed.next_trial_at or due, due)


def apply_history_response(
    feed: WeatherFeed, attempt: WeatherPurchaseAttempt, *, recheck: bool
) -> DeliveryOutcome:
    outcome = DeliveryOutcome.NEUTRAL
    result = attempt.outcome
    if result == AttemptOutcome.UNSUPPORTED_REQUEST:
        feed.status = WeatherFeedStatus.STOPPED
        feed.stop_generation += 1
        feed.stopped_at = attempt.settled_at
        feed.next_work_at = feed.next_work_tier = None
        feed.stop_reason = WeatherHistoryStop.REQUEST_REFUSED
        release(feed)
        feed.next_attempt_at = None
        feed.dispatched_at = None
    elif result == AttemptOutcome.STORED_USABLE or (
        result == AttemptOutcome.REUSED_EQUAL
        and attempt.stored_run
        and usable_run(attempt.stored_run)
    ):
        # Historical migration models predate withdrawals and use the original outcome rules.
        if recheck and isinstance(attempt, WeatherPurchaseAttempt) and attempt.settled_at:
            withdrawn = next(
                (row for row in physical_runs(attempt.item) if hasattr(row, "withdrawal")), None
            )
            if withdrawn and not coverage_without(withdrawn, feed, attempt.settled_at).ready:
                return DeliveryOutcome.NEUTRAL
        feed.no_data_count = 0
        feed.next_trial_at = None
        outcome = (
            DeliveryOutcome.NEW_VERSION_STORED
            if result == AttemptOutcome.STORED_USABLE
            else DeliveryOutcome.VALIDATED_HELD
        )
    elif not recheck and attempt.settled_at:
        mature = attempt.item.kind != "single_run" or (
            attempt.armed_at
            and attempt.armed_at >= grace_end(attempt.item.model, attempt.item.first_hour)
        )
        if (result in ABSENCE and mature) or result in (
            AttemptOutcome.STORED_UNUSABLE,
            AttemptOutcome.REUSED_EQUAL,
        ):
            _count_first_miss(feed, attempt.settled_at)
    return outcome
