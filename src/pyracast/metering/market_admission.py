import logging
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from functools import partial
from uuid import UUID, uuid4

from django.contrib.auth.models import User
from django.db import close_old_connections, connection, transaction
from django.db.models import F, Q, Value
from django.db.models.functions import Greatest
from django.utils import timezone

from pyracast.accounts.authorization import is_platform_admin
from pyracast.background.clock import Clock
from pyracast.background.deadlines import (
    DISPATCH_POLL_SECONDS,
    DISPATCH_RESERVATION,
    LAST_REQUEST_START,
)
from pyracast.background.failures import BACK_OFF
from pyracast.epias import (
    CallAllowance,
    EpiasCredentialsError,
    EpiasError,
    SendEvent,
    barred_status,
    guard_requests,
)
from pyracast.metering.market_priority import (
    CONSOLE,
    DIRECTORY,
    DISCOVERY,
    JOBS,
    METER,
    PLAN,
    PUBLICATION,
    Candidate,
    ExtraLiveDue,
    candidate_for,
    candidate_outranks,
    history_window_open,
    leading_unpaused,
    provider_pause_ended,
)
from pyracast.metering.models import (
    MarketAccount,
    MarketDispatchCleanup,
    MeterRequirement,
    OfficialRequest,
    OfficialScheduleJob,
    ScheduleDiscoveryJob,
)
from pyracast.provider_retry import MAX_RETRY_AT, next_retry_at, rate_limit_retry_after

logger = logging.getLogger(__name__)
SOURCE_LOCK = 0x4B475550
CONSOLE_WAITING_LOCK = 0x4B475551
OUTAGE_PAUSE = timedelta(seconds=60)
UNREACHABLE = ("timeout", "network", "slow_body")
# A page of another server where the service's JSON or ticket belongs.
NOT_THE_SERVICE = ("invalid_epias_json", "invalid_epias_ticket")
PERSON_WAIT_SECONDS = 10.0
PERSON_POLL_SECONDS = 0.2
SCHEDULE_JOBS: dict[str, type[OfficialScheduleJob | ScheduleDiscoveryJob | OfficialRequest]] = {
    PLAN: OfficialScheduleJob,
    PUBLICATION: OfficialRequest,
    DISCOVERY: ScheduleDiscoveryJob,
}


def provider_cooldown(now: datetime, error: Exception | None) -> tuple[datetime | None, bool]:
    if not isinstance(error, EpiasError):
        return None, False
    if isinstance(error, EpiasCredentialsError):
        return now + BACK_OFF, False
    rate_limited = error.http_status == 429
    delay = (
        max(DISPATCH_POLL_SECONDS, rate_limit_retry_after(error.retry_after_seconds))
        if rate_limited
        else error.retry_after_seconds
    )
    if delay is None:
        return None, False
    start = min(now.astimezone(UTC), MAX_RETRY_AT)
    return start + min(timedelta(seconds=delay), MAX_RETRY_AT - start), rate_limited


def refusal_pause(now: datetime, error: EpiasError) -> datetime | None:
    """How long the whole account rests after what the source has just answered."""
    pause, _ = provider_cooldown(now, error)
    status = error.http_status
    if (status is not None and barred_status(status)) or error.args[0] in NOT_THE_SERVICE:
        rest = BACK_OFF
    elif error.transport in UNREACHABLE or (
        status is not None and (status in (408, 425) or status >= 500)
    ):
        rest = OUTAGE_PAUSE
    else:
        return pause
    return max(pause or now, now + rest)


def record_refusal(clock: Clock, error: EpiasError) -> None:
    pause = refusal_pause(clock.now(), error)
    if pause is None:
        return
    account = MarketAccount.objects.filter(pk=1)
    if isinstance(error, EpiasCredentialsError):
        account = account.exclude(kind=CONSOLE)
    # PostgreSQL's GREATEST passes over a pause that was never set.
    account.update(provider_pause_until=Greatest(F("provider_pause_until"), Value(pause)))
    if error.args[0] in NOT_THE_SERVICE and error.call is not None:
        # No status tells this refusal; it stands, like the others, until a call is answered.
        account.update(last_call=error.call, last_call_status="200")
    logger.warning(
        "market_account_paused call=%s status=%s until=%s", *refused_call(error), pause.isoformat()
    )


def pause_scheduled(clock: Clock, allowance: CallAllowance) -> None:
    """Leaves the last calls of the source's window to console checks; the pause ends by itself."""
    # The source rounds the seconds down.
    pause = clock.now() + timedelta(seconds=allowance.resets_in_seconds + 1)
    MarketAccount.objects.filter(pk=1).update(
        history_paused_until=Greatest(F("history_paused_until"), Value(pause))
    )
    logger.info(
        "market_history_paused remaining=%s limit=%s until=%s",
        allowance.remaining,
        allowance.limit,
        pause.isoformat(),
    )


def job_retry_at(
    now: datetime, attempts: int, provider_pause_until: datetime | None, *, minimum: timedelta
) -> datetime:
    return max(
        provider_pause_until or now,
        next_retry_at(now, attempts, minimum_seconds=int(minimum.total_seconds())),
    )


def shared_provider_pause_until(now: datetime) -> datetime:
    pause = (
        MarketAccount.objects.filter(pk=1).values_list("provider_pause_until", flat=True).first()
    )
    return max(now, pause or now)


def account_paused(now: datetime) -> bool:
    return MarketAccount.objects.filter(pk=1, provider_pause_until__gt=now).exists()


def account_free(now: datetime) -> bool:
    """Read without a lock: a worker that finds the account locked drops its message, and the
    account then rests until the reservation ends."""
    taken = (
        Q(provider_pause_until__gt=now) | Q(lease_expires_at__gt=now) | Q(reserved_until__gt=now)
    )
    return not MarketAccount.objects.filter(taken, pk=1).exists()


def scheduled_account_free(now: datetime) -> bool:
    taken = (
        Q(provider_pause_until__gt=now)
        | Q(history_paused_until__gt=now)
        | Q(lease_expires_at__gt=now)
        | Q(reserved_until__gt=now)
    )
    return not MarketAccount.objects.filter(taken, pk=1).exists()


def _allowance_paused(account: MarketAccount, now: datetime) -> bool:
    return account.history_paused_until is not None and account.history_paused_until > now


def _account() -> MarketAccount | None:
    with connection.cursor() as cursor:
        cursor.execute("SELECT pg_try_advisory_xact_lock(%s)", [SOURCE_LOCK])
        if cursor.fetchone() != (True,):
            return None
    account = MarketAccount.objects.select_for_update(skip_locked=True).filter(pk=1).first()
    if account is not None or MarketAccount.objects.filter(pk=1).exists():
        return account
    account, _ = MarketAccount.objects.select_for_update().get_or_create(pk=1)
    return account


def _busy(account: MarketAccount, now: datetime) -> bool:
    return any(
        value is not None and value > now
        for value in (account.provider_pause_until, account.lease_expires_at)
    )


def _reserved(account: MarketAccount, now: datetime) -> bool:
    return account.reserved_until is not None and account.reserved_until > now


@transaction.atomic
def _set_dispatch_time(kind: str, work_id: int, at: datetime) -> bool:
    jobs = SCHEDULE_JOBS[kind].objects.filter(pk=work_id).filter(provider_pause_ended(at))
    if not jobs.select_for_update(skip_locked=True).exists():
        return False
    return bool(jobs.update(dispatched_at=at))


def _record_dispatch_cleanup(kind: str, work_id: int, dispatched_at: datetime) -> None:
    MarketDispatchCleanup.objects.bulk_create(
        [MarketDispatchCleanup(kind=kind, work_id=work_id, dispatched_at=dispatched_at)],
        ignore_conflicts=True,
    )


def _apply_dispatch_cleanup(cleanup_id: int) -> None:
    with transaction.atomic():
        for cleanup in MarketDispatchCleanup.objects.select_for_update(skip_locked=True).filter(
            pk=cleanup_id
        ):
            rows = SCHEDULE_JOBS[cleanup.kind].objects.filter(pk=cleanup.work_id)
            if rows.select_for_update(skip_locked=True).exists():
                rows.filter(dispatched_at=cleanup.dispatched_at).update(dispatched_at=None)
                cleanup.delete()
            elif not rows.exists():
                cleanup.delete()


def flush_reservation_cleanups() -> None:
    if connection.in_atomic_block:
        return
    for cleanup_id in list(
        MarketDispatchCleanup.objects.order_by("pk").values_list("pk", flat=True)
    ):
        _apply_dispatch_cleanup(cleanup_id)


def _clear_reservation(account: MarketAccount) -> None:
    kind, work_id = account.kind, account.work_id
    if kind == METER and work_id is not None:
        MeterRequirement.objects.filter(pk=work_id, dispatched_at__isnull=False).update(
            dispatched_at=None
        )
    model = SCHEDULE_JOBS.get(kind)
    if model is not None and work_id is not None:
        stamp = model.objects.filter(pk=work_id).values_list("dispatched_at", flat=True).first()
        if stamp is not None:
            _record_dispatch_cleanup(kind, work_id, stamp)
            transaction.on_commit(flush_reservation_cleanups)
    account.reserved_until = None
    account.kind = ""
    account.work_id = None
    account.save(update_fields=("kind", "work_id", "reserved_until"))


def withdraw_reservation(kind: str, work_id: int, reserved_at: datetime) -> None:
    """Frees the account for the next turn when a job was not handed over; the expiry is for
    crashes. A claim ends the reservation first, so a message that did arrive keeps its permit."""
    if not connection.in_atomic_block:
        # The database session may have ended too; a dead one is replaced here.
        close_old_connections()
    with transaction.atomic():
        withdrawn = MarketAccount.objects.filter(
            pk=1, kind=kind, work_id=work_id, reserved_until=reserved_at + DISPATCH_RESERVATION
        ).update(kind="", work_id=None, reserved_until=None)
        if withdrawn and kind in SCHEDULE_JOBS:
            _record_dispatch_cleanup(kind, work_id, reserved_at)
    flush_reservation_cleanups()


def _probe_unlocked(kind: str, work_id: int) -> bool:
    # Always roll back the probe transaction or savepoint so its row lock never outlives the probe.
    with transaction.atomic():
        unlocked = JOBS[kind].filter(pk=work_id).select_for_update(skip_locked=True).exists()
        transaction.set_rollback(True)
        return unlocked


def _confirm_reservation(kind: str, work_id: int, now: datetime) -> bool:
    if kind in SCHEDULE_JOBS:
        if not _set_dispatch_time(kind, work_id, now):
            return False
        if MarketAccount.objects.filter(
            pk=1, kind=kind, work_id=work_id, reserved_until=now + DISPATCH_RESERVATION
        ).exists():
            return True
        _record_dispatch_cleanup(kind, work_id, now)
        flush_reservation_cleanups()
        return False
    if kind == DIRECTORY:
        return True
    return _probe_unlocked(kind, work_id)


def _locked_ahead(
    kind: str,
    work_id: int,
    now: datetime,
    extra_live_due: ExtraLiveDue | None,
) -> dict[str, list[int]]:
    skipped: dict[str, list[int]] = {}
    for _ in range(5):
        choice = leading_unpaused(
            now,
            reserved=(kind, work_id),
            extra_live_due=extra_live_due,
            skipped=skipped,
        )
        if (
            choice is None
            or choice.kind == DIRECTORY
            or (choice.kind, choice.work_id) == (kind, work_id)
            or _probe_unlocked(choice.kind, choice.work_id)
        ):
            break
        skipped.setdefault(choice.kind, []).append(choice.work_id)
    return skipped


def probe_reserved(
    kind: str,
    work_id: int,
    now: datetime,
    *,
    extra_live_due: ExtraLiveDue | None = None,
) -> dict[str, list[int]]:
    flush_reservation_cleanups()
    if MarketAccount.objects.filter(
        pk=1, kind=kind, work_id=work_id, reserved_until__gt=now
    ).exists():
        return _locked_ahead(kind, work_id, now, extra_live_due)
    return {}


def _unlocked_leader(
    now: datetime,
    extra_live_due: ExtraLiveDue | None,
    *,
    reserved: tuple[str, int],
) -> Candidate | None:
    skipped = _locked_ahead(reserved[0], reserved[1], now, extra_live_due)
    return leading_unpaused(
        now,
        reserved=reserved,
        extra_live_due=extra_live_due,
        skipped=skipped,
    )


def reserve(
    now: datetime,
    kind: str | None = None,
    *,
    extra_live_due: ExtraLiveDue | None = None,
) -> tuple[str, int] | None:
    flush_reservation_cleanups()
    if not scheduled_account_free(now):
        return None
    skipped: dict[str, list[int]] = {}
    for _ in range(6):
        chosen: tuple[str, int] | None = None
        try:
            with transaction.atomic():
                chosen = _reserve_account(now, kind, extra_live_due=extra_live_due, skipped=skipped)
            if chosen is None:
                return None
            if _confirm_reservation(*chosen, now):
                return chosen
        except Exception:
            # Set even when only the answer to the commit was lost.
            if chosen is not None:
                withdraw_reservation(*chosen, now)
            raise
        # A purge, row lock or cooldown can win between the account reservation and the job update.
        withdraw_reservation(*chosen, now)
        skipped.setdefault(chosen[0], []).append(chosen[1])
    return None


def _reserve_account(
    now: datetime,
    kind: str | None,
    *,
    extra_live_due: ExtraLiveDue | None = None,
    skipped: dict[str, list[int]] | None = None,
) -> tuple[str, int] | None:
    account = _account()
    if (
        account is None
        or _busy(account, now)
        or _reserved(account, now)
        or _allowance_paused(account, now)
    ):
        return None
    choice = leading_unpaused(
        now,
        extra_live_due=extra_live_due,
        skipped=skipped,
    )
    if choice is None or (kind is not None and choice.kind != kind) or console_waiting():
        return None
    account.kind, account.work_id = choice.kind, choice.work_id
    account.reserved_until = now + DISPATCH_RESERVATION
    account.lease_token = account.lease_expires_at = None
    account.save(
        update_fields=("kind", "work_id", "reserved_until", "lease_token", "lease_expires_at")
    )
    return choice.kind, choice.work_id


def may_claim(
    kind: str,
    work_id: int,
    now: datetime,
    *,
    require_reservation: bool = False,
    extra_live_due: ExtraLiveDue | None = None,
    skipped: dict[str, list[int]] | None = None,
    continuation: bool = False,
) -> bool:
    account = _account()
    if account is None or _busy(account, now):
        return False
    reserved = _reserved(account, now)
    if require_reservation and not reserved:
        return False
    if reserved and (kind, work_id) != (account.kind, account.work_id):
        return False
    if reserved:
        _clear_reservation(account)
    if kind != CONSOLE and _allowance_paused(account, now):
        return False
    return _claim_has_priority(
        kind,
        work_id,
        now,
        reserved,
        extra_live_due=extra_live_due,
        skipped=skipped,
        continuation=continuation,
    )


def _claim_has_priority(
    kind: str,
    work_id: int,
    now: datetime,
    reserved: bool,
    *,
    extra_live_due: ExtraLiveDue | None = None,
    skipped: dict[str, list[int]] | None = None,
    continuation: bool = False,
) -> bool:
    if kind == CONSOLE:
        return True
    job = candidate_for(kind, work_id, now)
    if job is None:
        return False
    if (job.internal or job.priority >= 4 or kind == DIRECTORY) and not history_window_open(
        now, extra_live_due=extra_live_due
    ):
        return False
    if reserved and skipped is None:
        ahead = _unlocked_leader(now, extra_live_due, reserved=(kind, work_id))
    else:
        ahead = leading_unpaused(
            now,
            reserved=(kind, work_id) if reserved else None,
            extra_live_due=extra_live_due,
            skipped=skipped,
        )
    if ahead is None or (ahead.kind, ahead.work_id) == (kind, work_id):
        return True
    if reserved and ahead.internal == job.internal and ahead.priority == job.priority:
        return False
    return candidate_outranks(job, ahead, now, continuation=continuation)


def release_reservation(kind: str, work_id: int) -> None:
    """For work that ended while its message waited: the account would rest for minutes."""
    MarketAccount.objects.filter(
        pk=1, kind=kind, work_id=work_id, reserved_until__isnull=False
    ).update(kind="", work_id=None, reserved_until=None)


def grant(kind: str, work_id: int, token: UUID, expires_at: datetime) -> None:
    MarketAccount.objects.filter(pk=1).update(
        kind=kind,
        work_id=work_id,
        lease_token=token,
        lease_expires_at=expires_at,
        reserved_until=None,
    )


def claim_schedule[T](
    kind: str,
    job_id: int,
    now: datetime,
    duration: timedelta,
    claim: Callable[[int, datetime, UUID], T | None],
    *,
    extra_live_due: ExtraLiveDue | None = None,
) -> T | None:
    skipped = probe_reserved(kind, job_id, now, extra_live_due=extra_live_due)
    token = uuid4()
    with transaction.atomic():
        if not may_claim(kind, job_id, now, extra_live_due=extra_live_due, skipped=skipped):
            return None
        grant(kind, job_id, token, now + duration)
    lease = None
    try:
        lease = claim(job_id, now, token)
        return lease
    finally:
        if lease is None:
            finish_permit(token, now)


@transaction.atomic
def next_unit_turn(token: UUID, now: datetime) -> None:
    """Keeps the permit unless more urgent work is due; then the caller still holds it to finish."""
    account = MarketAccount.objects.filter(pk=1, lease_token=token).first()
    if (
        not account
        or not account.work_id
        or not account.lease_expires_at
        or not finish_permit(token, now)
    ):
        raise EpiasError("market_request_cancelled", retryable=False)
    if not may_claim(account.kind, account.work_id, now, skipped={}, continuation=True):
        raise EpiasError("market_account_unavailable")
    grant(account.kind, account.work_id, token, account.lease_expires_at)


def owns_permit(token: UUID, now: datetime, *, lock: bool = False) -> bool:
    accounts = MarketAccount.objects.select_for_update() if lock else MarketAccount.objects.all()
    return accounts.filter(pk=1, lease_token=token, lease_expires_at__gt=now).exists()


@contextmanager
def request_scope(
    token: UUID,
    clock: Clock,
    current: Callable[[], bool],
    *,
    on_send: Callable[[SendEvent], None] | None = None,
    on_allowance: Callable[[CallAllowance | None], None] | None = None,
    honor_allowance: bool = False,
) -> Iterator[None]:
    def check() -> None:
        now = clock.now()
        if not owns_permit(token, now) or not current():
            raise EpiasError("market_request_cancelled", retryable=False)
        paused = (
            Q(provider_pause_until__gt=now) | Q(history_paused_until__gt=now)
            if honor_allowance
            else Q(provider_pause_until__gt=now)
        )
        if MarketAccount.objects.filter(paused, pk=1).exists():
            raise EpiasError("market_account_unavailable")
        if clock.elapsed() >= LAST_REQUEST_START.total_seconds():
            raise EpiasError("epias_deadline_exceeded")

    with guard_requests(
        check,
        on_send,
        partial(record_refusal, clock),
        partial(pause_scheduled, clock),
        on_allowance,
    ):
        check()
        yield


@transaction.atomic
def finish_permit(token: UUID, now: datetime, error: Exception | None = None) -> bool:
    clock = Clock(now)
    account = (
        MarketAccount.objects.select_for_update()
        .filter(pk=1, lease_token=token, lease_expires_at__gt=now)
        .first()
    )
    if (
        account is None
        or account.lease_expires_at is None
        or account.lease_expires_at <= clock.now()
    ):
        return False
    pause, _ = provider_cooldown(now, error)
    if pause is not None and not (
        account.kind == CONSOLE and isinstance(error, EpiasCredentialsError)
    ):
        account.provider_pause_until = max(pause, account.provider_pause_until or now)
    call, status = refused_call(error)
    if call or error is None:
        account.last_call, account.last_call_status = call, status
    account.kind, account.work_id = "", None
    account.lease_token = account.lease_expires_at = account.reserved_until = None
    account.save()
    return True


@contextmanager
def _waiting_for_console() -> Iterator[None]:
    with connection.cursor() as cursor:
        cursor.execute("SELECT pg_advisory_lock_shared(%s)", [CONSOLE_WAITING_LOCK])
    try:
        yield
    finally:
        with connection.cursor() as cursor:
            cursor.execute("SELECT pg_advisory_unlock_shared(%s)", [CONSOLE_WAITING_LOCK])


def console_waiting() -> bool:
    """Whether an operator is waiting in `manual_request` for the shared market account."""
    with transaction.atomic(), connection.cursor() as cursor:
        cursor.execute("SELECT pg_try_advisory_xact_lock(%s)", [CONSOLE_WAITING_LOCK])
        return bool(cursor.fetchone() != (True,))


def _permit_for_person(actor_id: int) -> tuple[UUID, Clock]:
    started = time.monotonic()
    with _waiting_for_console():
        while True:
            clock = Clock(timezone.now())
            if account_free(clock.now()):
                token = uuid4()
                with transaction.atomic():
                    if may_claim(CONSOLE, actor_id, clock.now()):
                        grant(CONSOLE, actor_id, token, clock.now() + DISPATCH_RESERVATION)
                        return token, clock
            if account_paused(clock.now()) or time.monotonic() - started >= PERSON_WAIT_SECONDS:
                raise EpiasError("market_account_unavailable", retryable=False)
            time.sleep(PERSON_POLL_SECONDS)


@contextmanager
def manual_request(
    actor_id: int, *, current: Callable[[], bool] | None = None
) -> Iterator[tuple[UUID, Clock]]:
    """Waits a few seconds for the request that is running, never for a pause of the source."""
    token, clock = _permit_for_person(actor_id)

    def authorized() -> bool:
        actor = User.objects.filter(pk=actor_id).first()
        return actor is not None and is_platform_admin(actor) and (current is None or current())

    try:
        with request_scope(token, clock, authorized, honor_allowance=False):
            yield token, clock
    except Exception as error:
        finish_permit(token, clock.now(), error)
        raise
    else:
        if not finish_permit(token, clock.now()) or not authorized():
            raise EpiasError("market_account_unavailable", retryable=False)


def refused_call(error: Exception | None) -> tuple[str, str]:
    if isinstance(error, EpiasError) and error.call is not None:
        if error.transport is not None:
            return error.call, error.transport
        if error.http_status is not None and 100 <= error.http_status <= 999:
            return error.call, str(error.http_status)
    return "", ""
