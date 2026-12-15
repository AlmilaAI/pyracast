from datetime import datetime, timedelta

from pyracast.openmeteo.series import Model

from .answers import compatible, physical_runs, usable_run
from .completeness import SETTLED_AFTER
from .models import AttemptOutcome, RecheckCause, WeatherPurchaseAttempt
from .plan import DAY, run_published_at

HISTORY_RECHECK_INTERVAL = timedelta(days=30)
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
    if not usable and attempt.generation < item.last_validated_generation:
        if fetched_at is not None:
            item.save(update_fields=("last_confirmed_fetched_at",))
        return
    covered = usable or any(
        compatible(row, item) and usable_run(row) for row in physical_runs(item)
    )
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
