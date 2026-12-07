from dataclasses import dataclass
from datetime import UTC, datetime, time, timedelta

from django.db.models import QuerySet

from pyracast.connections.models import ProviderAccount, SiteBinding
from pyracast.forecasts.models import (
    CollectionEndpoint,
    CollectionJob,
    CollectionJobError,
    CollectionJobStatus,
)
from pyracast.regions.models import Region, RegionStatus
from pyracast.update_clock import MORNING_UTC, qualified_zone

HISTORY_REQUESTS_PER_DAY = 1


@dataclass(frozen=True)
class ForecastTiming:
    moments: tuple[time, ...]
    effective_from: datetime
    first_job_id: int


def forecast_time_limit(daily_quota: int) -> int:
    return max(daily_quota - HISTORY_REQUESTS_PER_DAY, 0)


def _forecast_jobs_by_creation() -> QuerySet[CollectionJob]:
    # Approval creates a binding's first forecasts job (plants.approval.approve_region)
    # and the binding's schedule starts at its slot. Restored collections are created later
    # with earlier slots, so creation order, not the slot, finds it.
    return CollectionJob.objects.filter(endpoint=CollectionEndpoint.FORECASTS).order_by(
        "created_at", "pk"
    )


def approval_job(binding_id: int) -> tuple[int, datetime] | None:
    return (
        _forecast_jobs_by_creation()
        .filter(binding_id=binding_id)
        .values_list("pk", "scheduled_for")
        .first()
    )


def latest_forecast_job(binding_id: int, moment: datetime) -> QuerySet[CollectionJob]:
    return CollectionJob.objects.filter(
        binding_id=binding_id,
        endpoint=CollectionEndpoint.FORECASTS,
        reference_import__isnull=True,
        scheduled_for__lte=moment,
    ).order_by("-scheduled_for", "-pk")


def on_the_schedule(job: CollectionJob, timing: ForecastTiming) -> bool:
    return job.scheduled_for >= timing.effective_from and (
        job.pk == timing.first_job_id
        or job.scheduled_for.astimezone(UTC).timetz() in timing.moments
    )


def awaits_validation(binding: SiteBinding, account: ProviderAccount) -> bool:
    """A validation of the binding can still reopen its job refused for the key: the binding is
    not validated with the account's key, or that key is recorded as rejected."""
    return (
        binding.validated_credential_revision != account.credential_revision
        or account.authentication_failed_revision == account.credential_revision
    )


def armed_again_by_validation(
    job: CollectionJob,
    timing: ForecastTiming,
    due: datetime | None,
    *,
    awaited: bool,
) -> bool:
    return (
        awaited
        and job.status == CollectionJobStatus.FAILED
        and job.last_error == CollectionJobError.PROVIDER_AUTHENTICATION_FAILED
        and on_the_schedule(job, timing)
        and (due is None or job.scheduled_for >= due)
    )


def forecast_timing(
    binding: SiteBinding, *, daily_quota: int | None = None
) -> ForecastTiming | None:
    first = approval_job(binding.pk)
    if first is None:
        return None
    first_job_id, first_slot = first
    limit = forecast_time_limit(
        binding.provider_account.daily_quota if daily_quota is None else daily_quota
    )
    return ForecastTiming((MORNING_UTC,)[:limit], first_slot, first_job_id)


def latest_forecast_slot(now: datetime, timing: ForecastTiming) -> datetime | None:
    today = now.astimezone(UTC).date()
    return max(
        (
            slot
            for day in (today - timedelta(days=1), today)
            for clock in timing.moments
            if timing.effective_from <= (slot := datetime.combine(day, clock)) <= now
        ),
        default=None,
    )


def next_forecast_slot(now: datetime, timing: ForecastTiming) -> datetime | None:
    first_day = max(now, timing.effective_from).astimezone(UTC).date()
    return min(
        (
            slot
            for day in (first_day, first_day + timedelta(days=1))
            for clock in timing.moments
            if now < (slot := datetime.combine(day, clock)) and timing.effective_from <= slot
        ),
        default=None,
    )


def update_start(region: Region) -> datetime | None:
    if (
        region.deleted_at is not None
        or region.status != RegionStatus.APPROVED
        or region.approved_revision != region.revision
        or not qualified_zone(region.timezone)
    ):
        return None
    return region.approved_at
