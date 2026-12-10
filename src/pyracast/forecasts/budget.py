from collections import Counter
from datetime import UTC, date, datetime, timedelta

from django.db.models import Exists, F, OuterRef, Q, QuerySet

from pyracast.background.deadlines import DATABASE_LOCK_SECONDS, PROVIDER_REQUEST
from pyracast.background.lease import held
from pyracast.connections.models import ProviderAccount, SiteBinding
from pyracast.forecasts.jobs.claim import LEASE_DURATION, attempts_used_up, claimable_from
from pyracast.forecasts.models import (
    CollectionEndpoint,
    CollectionJob,
    CollectionJobStatus,
    ForecastSnapshot,
    RequestAttempt,
    RequestOutcome,
    RequestPurpose,
)
from pyracast.forecasts.scheduler import SLOT_FINAL_ERRORS
from pyracast.forecasts.timing import (
    ForecastTiming,
    armed_again_by_validation,
    awaits_validation,
    forecast_timing,
    latest_forecast_job,
    latest_forecast_slot,
    on_the_schedule,
)
from pyracast.regions.models import RegionStatus, active_region

OPEN = (CollectionJobStatus.PENDING, CollectionJobStatus.RETRY, CollectionJobStatus.RUNNING)
# An unanswered validation attempt younger than this is still in flight: the provider request
# and the region and account lock waits before its answer commits. An answer committed later
# checks the reserve again (validation.validate_binding).
VALIDATION_IN_FLIGHT = PROVIDER_REQUEST + timedelta(seconds=2 * DATABASE_LOCK_SECONDS)


def validations_in_flight(now: datetime) -> QuerySet[RequestAttempt]:
    return RequestAttempt.objects.filter(
        purpose=RequestPurpose.VALIDATION,
        outcome=RequestOutcome.UNCERTAIN,
        created_at__gt=now - VALIDATION_IN_FLIGHT,
    )


def collecting_bindings() -> QuerySet[SiteBinding]:
    """The bindings of plants that collect now or once they are revalidated with their key."""
    return SiteBinding.objects.filter(
        active_region("region__"),
        region__status=RegionStatus.APPROVED,
        region__approved_binding=F("pk"),
        region__revision=F("region_revision"),
    )


def approved_bindings(account: ProviderAccount) -> QuerySet[SiteBinding]:
    return collecting_bindings().filter(provider_account=account)


def slot_day(slot: datetime) -> date:
    """The UTC day whose bound a forecast job of the slot counts against, whenever it is sent."""
    return slot.astimezone(UTC).date()


def forecast_starts(binding_id: int, timing: ForecastTiming, utc_day: date) -> int:
    """Sent forecast jobs of the binding's slots in the UTC day; claim admits
    `len(timing.moments)`."""
    day_start = datetime.combine(utc_day, datetime.min.time(), UTC)
    return (
        RequestAttempt.objects.filter(
            binding_id=binding_id,
            purpose=RequestPurpose.FORECAST,
            job__scheduled_for__gte=day_start,
            job__scheduled_for__lt=day_start + timedelta(days=1),
        )
        .exclude(job_id=timing.first_job_id)
        .values("job_id")
        .distinct()
        .count()
    )


def started_jobs(timing: ForecastTiming, job_ids: list[int]) -> set[int]:
    """Jobs claim admits without a start of the day: the approval job and any job sent before."""
    sent = set(RequestAttempt.objects.filter(job_id__in=job_ids).values_list("job_id", flat=True))
    return {pk for pk in job_ids if pk == timing.first_job_id or pk in sent}


def _answered() -> Exists:
    """The job's provider answer is stored: collection publishes it without a request
    (jobs.collect._collect_leased)."""
    return Exists(ForecastSnapshot.objects.filter(job=OuterRef("pk")))


def _request_out() -> Exists:
    """The request a worker made since claim took the job's lease is in flight or answered. A
    lease is taken once per claim for LEASE_DURATION and never extended."""
    return Exists(
        RequestAttempt.objects.filter(
            job=OuterRef("pk"),
            outcome__in=(RequestOutcome.UNCERTAIN, RequestOutcome.SUCCEEDED),
            created_at__gte=OuterRef("lease_expires_at") - LEASE_DURATION,
        )
    )


def _jobs_still_sent(
    binding: SiteBinding, timing: ForecastTiming, now: datetime
) -> dict[datetime, CollectionJob | None]:
    day_start = datetime.combine(now.astimezone(UTC).date(), datetime.min.time(), UTC)
    day_end = day_start + timedelta(days=1)
    # The slot the scheduler opens, or opens again, once the binding is current. Claim ends an
    # unclaimed job of an older slot without a request (jobs.claim._stale_reason).
    due = latest_forecast_slot(now, timing)
    jobs = list(
        CollectionJob.objects.filter(
            Q(status__in=OPEN) | Q(scheduled_for__gte=day_start, scheduled_for__lt=day_end),
            binding=binding,
            endpoint=CollectionEndpoint.FORECASTS,
            reference_import__isnull=True,
        ).annotate(claimable=claimable_from(now), answered=_answered(), request_out=_request_out())
    )

    def sent_today(job: CollectionJob) -> bool:
        """A worker holding the job's lease sends unless its request is out; claim takes any
        other open job when it is ready and ends it unsent when it is older than the due slot, was
        taken as often as it may be or is off the collection clock. A request
        refused earlier today does not keep the job from being sent again."""
        if job.status not in OPEN or job.__dict__["answered"]:
            return False
        if held(job, CollectionJobStatus.RUNNING, now):
            return not job.__dict__["request_out"]
        return (
            job.__dict__["claimable"] < day_end
            and (due is None or job.scheduled_for >= due)
            and not attempts_used_up(job)
            and on_the_schedule(job, timing)
        )

    sent: dict[datetime, CollectionJob | None] = {
        job.scheduled_for: job for job in jobs if sent_today(job)
    }
    # The scheduler opens a slot's job once (scheduler._schedule_forecast_slot), so a slot that
    # has one is decided by it.
    taken = {job.scheduled_for for job in jobs}
    for clock in timing.moments:
        slot = datetime.combine(day_start.date(), clock)
        if max(now, timing.effective_from) <= slot and slot not in taken:
            sent.setdefault(slot, None)
    if due is not None:
        job = (
            CollectionJob.objects.filter(
                binding=binding, endpoint=CollectionEndpoint.FORECASTS, scheduled_for=due
            )
            .annotate(answered=_answered())
            .first()
        )
        if job is None or (
            job.status == CollectionJobStatus.STALE
            and job.last_error not in SLOT_FINAL_ERRORS
            and not job.__dict__["answered"]
        ):
            sent.setdefault(due, job)
    latest = latest_forecast_job(binding.pk, now).first()
    if latest is not None and armed_again_by_validation(
        latest,
        timing,
        due,
        awaited=awaits_validation(binding, binding.provider_account),
    ):
        sent[latest.scheduled_for] = latest
    return sent


def forecast_need(binding: SiteBinding, now: datetime, daily_quota: int) -> int:
    """Forecast requests the binding still sends in the UTC day of `now`, as claim admits them: a
    job not sent yet needs a start of its slot's UTC day, also when it is carried past that day."""
    timing = forecast_timing(binding, daily_quota=daily_quota)
    if timing is None:
        return 0
    sent = _jobs_still_sent(binding, timing, now)
    free = started_jobs(timing, [job.pk for job in sent.values() if job is not None])
    starts = Counter(
        slot_day(slot) for slot, job in sent.items() if job is None or job.pk not in free
    )
    return (
        len(sent)
        - starts.total()
        + sum(
            min(count, max(len(timing.moments) - forecast_starts(binding.pk, timing, day), 0))
            for day, count in starts.items()
        )
    )


def remaining_forecast_requests(
    account: ProviderAccount, now: datetime, *, validating: SiteBinding | None = None
) -> int:
    """What every plant that collects now or once revalidated still needs today, plus one
    validation request for each plant awaiting revalidation. Validating such a plant counts only
    the forecasts of the plants that collect now, of those whose validation is in flight, and of
    that plant."""
    plants = list(approved_bindings(account).select_related("region", "provider_account"))
    waiting = {
        binding.pk
        for binding in plants
        if binding.validated_credential_revision != account.credential_revision
    }
    if validating is not None and validating.pk in waiting:
        collecting = (waiting - {validating.pk}) & set(
            validations_in_flight(now)
            .filter(provider_account=account)
            .values_list("binding_id", flat=True)
        )
        return sum(
            forecast_need(binding, now, account.daily_quota)
            for binding in plants
            if binding.pk not in waiting or binding.pk in collecting | {validating.pk}
        )
    return len(waiting) + sum(
        forecast_need(binding, now, account.daily_quota) for binding in plants
    )
