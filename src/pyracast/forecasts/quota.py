import time
from datetime import UTC, datetime, timedelta

from django.core.exceptions import ValidationError
from django.db import transaction

from pyracast.connections.contracts import ProviderError
from pyracast.connections.models import ProviderAccount, SiteBinding
from pyracast.forecasts.budget import (
    forecast_starts,
    remaining_forecast_requests,
    slot_day,
    started_jobs,
)
from pyracast.forecasts.models import (
    CollectionJob,
    RequestAttempt,
    RequestPurpose,
)
from pyracast.forecasts.timing import forecast_timing
from pyracast.provider_retry import next_provider_day, next_retry_at, rate_limit_retry_after


class QuotaExceededError(Exception):
    pass


class ForecastBudgetReservedError(QuotaExceededError):
    pass


class HistoryWindowClosedError(QuotaExceededError):
    pass


class AccountUnavailableError(QuotaExceededError):
    pass


class BindingDayExhaustedError(QuotaExceededError):
    pass


class RequestDeferredError(QuotaExceededError):
    def __init__(self, available_at: datetime | None) -> None:
        super().__init__("Provider requests are temporarily unavailable.")
        self.available_at = available_at


def deferral(account: ProviderAccount, now: datetime) -> RequestDeferredError | None:
    if account.authentication_failed_revision == account.credential_revision:
        return RequestDeferredError(None)
    if account.request_blocked_until is not None and account.request_blocked_until > now:
        return RequestDeferredError(account.request_blocked_until)
    return None


def _admit_forecast(binding: SiteBinding, account: ProviderAccount, job: CollectionJob) -> None:
    # A delayed job counts against its slot's UTC day. Retries and approval use no slot allowance.
    timing = forecast_timing(binding, daily_quota=account.daily_quota)
    if timing is None:
        raise BindingDayExhaustedError
    if job.pk in started_jobs(timing, [job.pk]):
        return
    if forecast_starts(binding.pk, timing, slot_day(job.scheduled_for)) >= len(timing.moments):
        raise BindingDayExhaustedError


def reserve_account_request(
    account: ProviderAccount,
    now: datetime,
    *,
    purpose: RequestPurpose,
    binding: SiteBinding | None = None,
    job: CollectionJob | None = None,
    keep_forecast_reserve: bool = False,
    credential_revision: int | None = None,
) -> RequestAttempt:
    """`credential_revision` names the key the caller sends; a replaced key spends nothing."""
    started = time.monotonic()
    if now.tzinfo is None:
        raise ValidationError("An aware timestamp is required.")
    if purpose not in RequestPurpose.values:
        raise ValidationError("Unknown request purpose.")
    if binding is not None and binding.provider_account_id != account.pk:
        raise ValidationError("The binding must belong to the provider account.")
    if job is not None and (binding is None or job.binding_id != binding.pk):
        raise ValidationError("The job must belong to the binding.")
    with transaction.atomic():
        account = ProviderAccount.objects.select_for_update().get(pk=account.pk)
        if credential_revision not in {None, account.credential_revision}:
            raise ValidationError("Configuration changed during validation.")
        now += timedelta(seconds=time.monotonic() - started)
        if job is not None and job.retry_until is not None and now >= job.retry_until:
            raise HistoryWindowClosedError
        if (deferred := deferral(account, now)) is not None:
            raise deferred
        if not account.enabled or account.authorized_at is None:
            raise AccountUnavailableError
        utc_day = now.astimezone(UTC).date()
        used = RequestAttempt.objects.filter(provider_account=account, utc_day=utc_day).count()
        if used >= account.daily_quota:
            raise QuotaExceededError
        if job is not None and binding is not None and purpose == RequestPurpose.FORECAST:
            _admit_forecast(binding, account, job)
        if (
            keep_forecast_reserve
            or (job is not None and purpose == RequestPurpose.ESTIMATED_ACTUALS)
        ) and used + 1 + remaining_forecast_requests(
            account, now, validating=binding if purpose == RequestPurpose.VALIDATION else None
        ) > account.daily_quota:
            raise ForecastBudgetReservedError
        return RequestAttempt.objects.create(
            provider_account=account,
            binding=binding,
            job=job,
            utc_day=utc_day,
            created_at=now,
            purpose=purpose,
        )


def reserve_request(
    binding: SiteBinding,
    now: datetime,
    *,
    purpose: RequestPurpose,
    job: CollectionJob | None = None,
    keep_forecast_reserve: bool = False,
    credential_revision: int | None = None,
) -> RequestAttempt:
    return reserve_account_request(
        binding.provider_account,
        now,
        purpose=purpose,
        binding=binding,
        job=job,
        keep_forecast_reserve=keep_forecast_reserve,
        credential_revision=credential_revision,
    )


def record_provider_failure(account: ProviderAccount, error: ProviderError, now: datetime) -> None:
    if error.status_code not in {401, 402, 429}:
        return
    with transaction.atomic():
        current = ProviderAccount.objects.select_for_update().get(pk=account.pk)
        if current.credential_revision != account.credential_revision:
            return
        if error.status_code == 401:
            current.authentication_failed_revision = account.credential_revision
        else:
            blocked_until = (
                next_provider_day(now)
                if error.status_code == 402
                else next_retry_at(now, 1, rate_limit_retry_after(error.retry_after_seconds))
            )
            current.request_blocked_until = max(current.request_blocked_until or now, blocked_until)
        current.save(update_fields=("authentication_failed_revision", "request_blocked_until"))
