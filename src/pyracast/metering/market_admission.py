from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from functools import partial
from uuid import UUID, uuid4

from django.contrib.auth.models import User
from django.db import connection, transaction
from django.utils import timezone

from pyracast.accounts.authorization import is_platform_admin
from pyracast.background.clock import Clock
from pyracast.background.deadlines import (
    DISPATCH_POLL_SECONDS,
    DISPATCH_RESERVATION,
    LAST_REQUEST_START,
)
from pyracast.background.failures import BACK_OFF
from pyracast.epias import EpiasCredentialsError, EpiasError, SendEvent, guard_requests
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
    history_allowed,
    internal_job,
    leading,
    meter_priority,
    provider_pause_ended,
)
from pyracast.metering.models import (
    MarketAccount,
    MeterRequirement,
    OfficialRequest,
    OfficialScheduleJob,
    ScheduleDiscoveryJob,
)
from pyracast.provider_retry import MAX_RETRY_AT, next_retry_at, rate_limit_retry_after

SOURCE_LOCK = 0x4B475550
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


def _account() -> MarketAccount | None:
    with connection.cursor() as cursor:
        cursor.execute("SELECT pg_try_advisory_xact_lock(%s)", [SOURCE_LOCK])
        if cursor.fetchone() != (True,):
            return None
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
def _set_dispatch_time(kind: str, work_id: int | None, at: datetime | None) -> bool:
    model = SCHEDULE_JOBS.get(kind)
    if model is None or work_id is None:
        return True
    jobs = model.objects.filter(pk=work_id)
    if at is not None:
        jobs = jobs.filter(provider_pause_ended(at))
    if not jobs.select_for_update(skip_locked=True).exists():
        return False
    return bool(jobs.update(dispatched_at=at))


def _clear_reservation(account: MarketAccount) -> None:
    transaction.on_commit(partial(_set_dispatch_time, account.kind, account.work_id, None))
    account.reserved_until = None
    account.kind = ""
    account.work_id = None
    account.save(update_fields=("kind", "work_id", "reserved_until"))


@transaction.atomic
def _row_unlocked(kind: str, work_id: int) -> bool:
    return JOBS[kind].filter(pk=work_id).select_for_update(skip_locked=True).exists()


def _confirm_reservation(kind: str, work_id: int, now: datetime) -> bool:
    if kind in SCHEDULE_JOBS:
        return _set_dispatch_time(kind, work_id, now)
    if kind == DIRECTORY:
        return True
    return _row_unlocked(kind, work_id)


def _locked_ahead(
    kind: str,
    work_id: int,
    now: datetime,
    extra_live_due: ExtraLiveDue | None,
) -> dict[str, list[int]]:
    skipped: dict[str, list[int]] = {}
    for _ in range(5):
        choice = leading(
            now,
            reserved=(kind, work_id),
            extra_live_due=extra_live_due,
            skipped=skipped,
        )
        if choice is None or choice.kind == DIRECTORY or _row_unlocked(choice.kind, choice.work_id):
            break
        skipped.setdefault(choice.kind, []).append(choice.work_id)
    return skipped


def _probe_unlocked(kind: str, work_id: int) -> bool:
    # Roll back the savepoint so the skip-locked probe releases its row lock before
    # the caller's outer transaction takes locks in its own lock order.
    savepoint = transaction.savepoint_create()
    try:
        return JOBS[kind].filter(pk=work_id).select_for_update(skip_locked=True).exists()
    finally:
        transaction.savepoint_rollback(savepoint)
        transaction.savepoint_commit(savepoint)


def _unlocked_leader(
    now: datetime,
    extra_live_due: ExtraLiveDue | None,
    *,
    reserved: tuple[str, int] | None = None,
) -> Candidate | None:
    skipped: dict[str, list[int]] = {}
    for _ in range(5):
        choice = leading(
            now,
            reserved=reserved,
            extra_live_due=extra_live_due,
            skipped=skipped,
        )
        if choice is None or choice.kind == DIRECTORY or (choice.kind, choice.work_id) == reserved:
            return choice
        if _probe_unlocked(choice.kind, choice.work_id):
            return choice
        skipped.setdefault(choice.kind, []).append(choice.work_id)
    return None


def reserve(
    now: datetime,
    kind: str | None = None,
    *,
    background_meter_id: int | None = None,
    extra_live_due: ExtraLiveDue | None = None,
) -> tuple[str, int] | None:
    skipped: dict[str, list[int]] = {}
    for _ in range(5):
        chosen = _reserve_account(
            now,
            kind,
            background_meter_id,
            extra_live_due=extra_live_due,
            skipped=skipped,
        )
        if not chosen:
            return None
        if _confirm_reservation(*chosen, now):
            return chosen
        # A purge, row lock or cooldown can win between the account reservation and the job update.
        MarketAccount.objects.filter(
            pk=1, kind=chosen[0], work_id=chosen[1], reserved_until=now + DISPATCH_RESERVATION
        ).update(kind="", work_id=None, reserved_until=None)
        skipped.setdefault(chosen[0], []).append(chosen[1])
    return None


@transaction.atomic
def _reserve_account(
    now: datetime,
    kind: str | None,
    background_meter_id: int | None,
    *,
    extra_live_due: ExtraLiveDue | None = None,
    skipped: dict[str, list[int]] | None = None,
) -> tuple[str, int] | None:
    account = _account()
    if account is None or _busy(account, now) or _reserved(account, now):
        return None
    choice = leading(
        now,
        background_meter_id=background_meter_id,
        extra_live_due=extra_live_due,
        skipped=skipped,
    )
    if choice is None or (kind is not None and choice.kind != kind):
        return None
    if background_meter_id is not None and (choice.kind, choice.work_id) != (
        METER,
        background_meter_id,
    ):
        return None
    account.kind, account.work_id = choice.kind, choice.work_id
    account.reserved_until = now + DISPATCH_RESERVATION
    account.lease_token = account.lease_expires_at = None
    account.save(
        update_fields=("kind", "work_id", "reserved_until", "lease_token", "lease_expires_at")
    )
    return choice.kind, choice.work_id


def reserve_ids(
    kind: str, now: datetime, *, extra_live_due: ExtraLiveDue | None = None
) -> list[int]:
    selection = reserve(now, kind, extra_live_due=extra_live_due)
    return [selection[1]] if selection else []


def _priority(kind: str, work_id: int, now: datetime) -> tuple[int, datetime | None]:
    if kind == PUBLICATION:
        row = OfficialRequest.objects.filter(pk=work_id).first()
        if row is None:
            return 5, None
        if row.purpose == "daily" and row.retry_until and row.retry_until > now:
            return 0, row.retry_until
        return {"catalogue": 2, "recheck": 3}.get(row.purpose, 4), None
    if kind == PLAN:
        deadline = (
            OfficialScheduleJob.objects.filter(pk=work_id)
            .values_list("retry_until", flat=True)
            .first()
        )
        if deadline and deadline > now:
            return 0, deadline
        if OfficialScheduleJob.objects.filter(
            pk=work_id, recheck_requested_at__isnull=False
        ).exists():
            return 3, None
        return 4, None
    if kind == METER:
        meter = MeterRequirement.objects.filter(pk=work_id).first()
        return (meter_priority(meter), meter.retry_until) if meter else (5, None)
    return (2 if kind == DISCOVERY else 3), None


def may_claim(
    kind: str,
    work_id: int,
    now: datetime,
    *,
    require_reservation: bool = False,
    extra_live_due: ExtraLiveDue | None = None,
    skipped: dict[str, list[int]] | None = None,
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
    allowed = _claim_has_priority(
        kind, work_id, now, reserved, extra_live_due=extra_live_due, skipped=skipped
    )
    if reserved and not allowed and kind == METER:
        MeterRequirement.objects.filter(pk=work_id, background=True).update(dispatched_at=None)
    return allowed


def _claim_has_priority(
    kind: str,
    work_id: int,
    now: datetime,
    reserved: bool,
    *,
    extra_live_due: ExtraLiveDue | None = None,
    skipped: dict[str, list[int]] | None = None,
) -> bool:
    if kind == CONSOLE:
        return True
    priority, deadline = _priority(kind, work_id, now)
    internal = internal_job(kind, work_id)
    if (
        internal or priority == 5 or kind == DIRECTORY or (kind == PUBLICATION and priority == 4)
    ) and not history_allowed(now, extra_live_due=extra_live_due):
        return False
    if reserved and skipped is None:
        ahead = _unlocked_leader(now, extra_live_due, reserved=(kind, work_id))
    else:
        ahead = leading(
            now,
            reserved=(kind, work_id) if reserved else None,
            extra_live_due=extra_live_due,
            skipped=skipped,
        )
    if ahead and ahead.internal != internal:
        return not internal
    if ahead is None or (ahead.kind, ahead.work_id) == (kind, work_id):
        return True
    if reserved and ahead.priority == priority:
        return False
    if deadline and priority == ahead.priority == 0:
        return (deadline, kind != PLAN) <= (ahead.due_at, ahead.kind != PLAN)
    return priority <= ahead.priority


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
    skipped: dict[str, list[int]] = {}
    if MarketAccount.objects.filter(
        pk=1, kind=kind, work_id=job_id, reserved_until__gt=now
    ).exists():
        skipped = _locked_ahead(kind, job_id, now, extra_live_due)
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


def next_unit_turn(token: UUID, now: datetime) -> None:
    account = MarketAccount.objects.filter(pk=1, lease_token=token).first()
    if (
        not account
        or not account.work_id
        or not account.lease_expires_at
        or not finish_permit(token, now)
    ):
        raise EpiasError("market_request_cancelled", retryable=False)
    with transaction.atomic():
        if not may_claim(account.kind, account.work_id, now):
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
) -> Iterator[None]:
    def check() -> None:
        if not owns_permit(token, clock.now()) or not current():
            raise EpiasError("market_request_cancelled", retryable=False)
        if clock.elapsed() >= LAST_REQUEST_START.total_seconds():
            raise EpiasError("epias_deadline_exceeded")

    with guard_requests(check, on_send):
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
def manual_request(
    actor_id: int, *, current: Callable[[], bool] | None = None
) -> Iterator[tuple[UUID, Clock]]:
    clock = Clock(timezone.now())
    token = uuid4()
    with transaction.atomic():
        if not may_claim(CONSOLE, actor_id, clock.now()):
            raise EpiasError("market_account_unavailable", retryable=False)
        grant(CONSOLE, actor_id, token, clock.now() + DISPATCH_RESERVATION)

    def authorized() -> bool:
        actor = User.objects.filter(pk=actor_id).first()
        return actor is not None and is_platform_admin(actor) and (current is None or current())

    try:
        with request_scope(token, clock, authorized):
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
