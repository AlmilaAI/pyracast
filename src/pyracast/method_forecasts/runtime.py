import logging
import time
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timedelta
from functools import partial
from typing import Literal, TypedDict, cast
from uuid import UUID

from django.db import DatabaseError, OperationalError, transaction
from django.db.models import Exists, Q, Subquery
from django.utils import timezone

from pyracast.accounts.fairness import advance_turn, band
from pyracast.accounts.models import Tenant
from pyracast.background.claims import claim_unless_contended, is_lock_contention
from pyracast.background.deadlines import (
    DATABASE_LOCK_SECONDS,
    DATABASE_STATEMENT_SECONDS,
    LEASE,
    TIME_LIMIT,
)
from pyracast.background.failures import log_failure
from pyracast.background.lease import held, owns, release, take
from pyracast.background.retry_policy import METHOD_ISSUE
from pyracast.forecast_method.contract import Member, PlantFacts
from pyracast.forecast_method.levels import METER_LAG_DAYS
from pyracast.hosted_weather.contracts import feed_contract_sha256
from pyracast.hosted_weather.models import HostedRun, HostedRunWithdrawal, MorningOpportunity
from pyracast.hosted_weather.points import coordinate_decimal, rounded_point
from pyracast.hosted_weather.selection import summaries, summary
from pyracast.incidents.models import (
    IncidentRevision,
    OutageCandidate,
    OutageCandidateKind,
    OutageReviewStatus,
)
from pyracast.links.hours import current_use, latest_use
from pyracast.openmeteo.access import Mode
from pyracast.openmeteo.client import OpenMeteoError
from pyracast.plants.capacity import begun_by, capacity_rows, history_start, latest_capacity
from pyracast.plants.forecast_update_wakes import request_forward_forecast_update
from pyracast.plants.layout import layout_refusal
from pyracast.plants.models import (
    FAILED_VERSIONS,
    MethodIssue,
    MethodIssueOrigin,
    MethodIssueStatus,
    Plant,
    PlantCapacity,
    PlantConfiguration,
    PlantMethodFacts,
)
from pyracast.plants.morning_work import morning_phase
from pyracast.provider_retry import next_retry_at
from pyracast.regions.models import Region, RegionStatus
from pyracast.regions.review import began_at
from pyracast.stored_data import log_fault
from pyracast.update_clock import (
    catch_up_checks,
    is_morning,
    is_refresh_slot,
    morning_reference,
    qualified_zone,
    window_checks,
)

from . import issue, morning_opportunities, yesterday
from .checking import (
    MorningCheck,
    Progress,
    check_label,
    checked_days,
    due_check,
    late_claim_at,
    meter_day_complete,
    next_catch_up,
    next_check,
)
from .fetching import (
    COMPUTE_START_LIMIT,
    LAST_REQUEST_START,
    LeaseLostError,
    RunCheck,
    RunOutcome,
    RunRecord,
    aligned_checks,
)
from .gate import horizons, morning_day_over, slot_day
from .inputs import (
    PreparedCall,
    SharedWork,
    WeatherSite,
    ended_since_the_morning,
    history_refusal,
    latest_site_facts,
    prepare,
    prepare_evidence,
    site_epoch_facts_queryset,
    undated_plant_facts,
    valid_site_facts_queryset,
)
from .kept_past import PastChangedError, Trial
from .models import MethodCheck, MethodSlotJob, SlotPhase, SlotStatus
from .morning_opportunities import OpportunityBusy, ensure_sealed_opportunity
from .morning_schedule import morning_opportunity_open, opportunity
from .refresh import DAY, RefreshPlan, newer_for_day, recorded, refresh_paused
from .refresh_reads import (
    Meter,
    lost_centres,
    meter_states,
    newest_shown_issues,
    refresh_open,
    refresh_plans,
    withdrawn_runs,
)
from .slots import WAITING, due_slot_jobs

logger = logging.getLogger(__name__)
_COMMIT_RETRY_DELAYS = (0.25, 1.0)
_CONTENTION_RETRY_DELAY = timedelta(seconds=5)


def lock_plant_for_forecast(
    tenant_id: int, region_id: int, plant_id: int, *, nowait: bool = False
) -> Plant | None:
    tenant = Tenant.objects.select_for_update(nowait=nowait).filter(pk=tenant_id).first()
    if tenant is None:
        return None
    region = (
        Region.objects.active()
        .select_for_update(nowait=nowait)
        .filter(pk=region_id, tenant=tenant)
        .first()
    )
    if region is None:
        return None
    region.tenant = tenant
    plant = (
        Plant.objects.select_for_update(nowait=nowait)
        .annotate(linked_use=latest_use(plant_id))
        .get(pk=plant_id, region=region)
    )
    plant.region = region
    return plant


def plant_facts(region: Region, facts: PlantMethodFacts) -> PlantFacts:
    return undated_plant_facts(region.latitude, region.longitude, region.timezone, facts)


def refusal(
    configuration: PlantConfiguration | None,
    capacity: PlantCapacity | None,
    facts: PlantMethodFacts,
    region: Region,
    day: date,
) -> MethodIssueStatus | None:
    """Why the day cannot be computed. A capacity row that begins later says nothing about it."""
    if configuration is None:
        return MethodIssueStatus.NO_CONFIGURATION
    if capacity is None:
        return MethodIssueStatus.FACTS_INCOMPLETE
    rows = begun_by(capacity_rows(capacity), day)
    if (reason := layout_refusal(rows, configuration.measurement_basis)) is not None:
        return reason
    if (facts.latitude, facts.longitude) != (region.latitude, region.longitude):
        return MethodIssueStatus.FACTS_INCOMPLETE
    return None


@dataclass(frozen=True)
class Scope:
    job_id: int
    plant_id: int
    region_id: int
    tenant_id: int

    def lock(
        self,
        verify: tuple[Lease, CheckAttempt | tuple[int, ...]] | None = None,
        *,
        nowait: bool = False,
    ) -> MethodSlotJob | None:
        plant = lock_plant_for_forecast(
            self.tenant_id, self.region_id, self.plant_id, nowait=nowait
        )
        if plant is None:
            return None
        jobs = MethodSlotJob.objects.select_for_update(nowait=nowait).filter(pk=self.job_id)
        if verify:
            lease, target = verify
            weather_ids = target.weather_ids if isinstance(target, CheckAttempt) else target
            now = timezone.now()
            cutoff = lease.started_at if is_refresh_slot(lease.job.slot_at) else lease.job.slot_at
            current_facts = (
                valid_site_facts_queryset(cutoff, withdrawal_as_of=now)
                .filter(plant=plant)
                .order_by("-revision")
            )
            latest_cap = PlantCapacity.objects.filter(plant_id=self.plant_id).order_by("-revision")
            newer_inc = (
                IncidentRevision.objects.filter(incident__plant_id=self.plant_id)
                .filter(Q(pk__gt=lease.claimed_incident_revision_id) | Q(created_at__gt=cutoff))
                .order_by("-pk")
            )
            verified = jobs.annotate(
                current_facts_id=Subquery(current_facts.values("pk")[:1]),
                withdrawn=Exists(
                    HostedRunWithdrawal.objects.filter(
                        run_id__in=weather_ids, withdrawn_at__lte=now
                    )
                ),
                latest_cap_revision=Subquery(latest_cap.values("revision")[:1]),
                newer_inc_id=Subquery(newer_inc.values("pk")[:1]),
                newer_stop_answer=Exists(
                    OutageCandidate.objects.filter(
                        plant_id=self.plant_id,
                        kind=OutageCandidateKind.FULL_STOP,
                        review_status=OutageReviewStatus.REJECTED,
                        reviewed_at__gt=cutoff,
                    )
                ),
            ).first()
            if verified is None:
                return None
            verified.plant = plant
            return verified
        latest_inc = IncidentRevision.objects.filter(incident__plant_id=self.plant_id).order_by(
            "-pk"
        )
        job = jobs.annotate(
            latest_incident_revision_id=Subquery(latest_inc.values("pk")[:1])
        ).first()
        if job is not None:
            job.plant = plant
        return job


@dataclass(frozen=True)
class Lease:
    scope: Scope
    job: MethodSlotJob
    facts: PlantMethodFacts
    capacity: PlantCapacity
    configuration: PlantConfiguration | None
    token: UUID
    region_revision: int
    started_at: datetime
    check_at: datetime
    expires_at: datetime
    claimed_incident_revision_id: int = 0
    trial: Trial = field(default_factory=Trial, compare=False)
    monotonic: Callable[[], float] = field(default=time.monotonic, compare=False)
    wait: Callable[[float], None] = field(default=time.sleep, compare=False)
    deadline: float = field(default=0.0, compare=False)

    def _validate_locked(
        self, job: MethodSlotJob | None, *, verify: bool
    ) -> tuple[MethodSlotJob, datetime] | Literal["stale", "ownership_lost"]:
        now = timezone.now()
        if job is None or not owns(job, self.token, SlotStatus.RUNNING, now):
            return "ownership_lost"
        if verify and (
            getattr(job, "withdrawn", False)
            or getattr(job, "current_facts_id", None) != self.facts.pk
        ):
            cutoff = self.started_at if is_refresh_slot(self.job.slot_at) else self.job.slot_at
            facts = (
                valid_site_facts_queryset(cutoff, withdrawal_as_of=now)
                .filter(plant=job.plant)
                .order_by("-revision")
                .first()
            )
            raise WeatherChangedError(facts)
        region = job.plant.region
        start = began_at(region, now)
        if region.revision != self.region_revision or start is None or start > job.slot_at:
            _end(job, SlotStatus.STALE, now, "region_changed")
            return "stale"
        if morning_day_over(job.slot_at, region.timezone, now):
            _end(job, SlotStatus.STALE, now, "superseded")
            return "stale"
        return job, now


class CheckAttemptRecord(TypedDict):
    check_at: str
    started_at: str
    snapshot_at: str
    weather_ids: list[int]
    runs: list[RunRecord]
    outcomes: dict[str, str]


@dataclass(frozen=True)
class CheckAttempt:
    check_at: datetime
    started_at: datetime
    snapshot_at: datetime
    weather_ids: tuple[int, ...]
    runs: tuple[RunCheck, ...]
    outcomes: dict[str, str]

    def record(self) -> CheckAttemptRecord:
        return {
            "check_at": self.check_at.isoformat(),
            "started_at": self.started_at.isoformat(),
            "snapshot_at": self.snapshot_at.isoformat(),
            "weather_ids": list(self.weather_ids),
            "runs": [run.record() for run in self.runs],
            "outcomes": self.outcomes,
        }

    @classmethod
    def from_record(cls, record: CheckAttemptRecord) -> CheckAttempt:
        return cls(
            datetime.fromisoformat(record["check_at"]),
            datetime.fromisoformat(record["started_at"]),
            datetime.fromisoformat(record["snapshot_at"]),
            tuple(record["weather_ids"]),
            tuple(map(RunCheck.from_record, record["runs"])),
            record["outcomes"],
        )

    def label(self, slot_at: datetime) -> datetime:
        return check_label(slot_at, self.check_at, self.started_at, self.snapshot_at)


def _end(job: MethodSlotJob, status: SlotStatus, now: datetime, error: str = "") -> None:
    job.status = status
    job.last_error = error
    job.finished_at = now
    if not is_refresh_slot(job.slot_at):
        job.check_retry = None
    release(job)
    job.save(
        update_fields=(
            "status",
            "last_error",
            "finished_at",
            "lease_token",
            "lease_expires_at",
            "attempts",
            "check_retry",
        )
    )


def _wait_until(job: MethodSlotJob, at: datetime, *, error: str) -> None:
    job.status = SlotStatus.RETRY
    job.last_error = error
    job.available_at = at
    release(job)
    job.save(
        update_fields=(
            "status",
            "last_error",
            "phase",
            "available_at",
            "lease_token",
            "lease_expires_at",
            "attempts",
            "check_retry",
        )
    )


def _retry_check(job: MethodSlotJob, at: datetime, error: str) -> None:
    _wait_until(job, at, error=error)


def _schedule_check(job: MethodSlotJob, at: datetime, phase: SlotPhase) -> None:
    if phase != job.phase:
        job.attempts = 0
        job.check_retry = None
    job.phase = phase
    _wait_until(job, at, error="")


@dataclass(frozen=True)
class DeferredCheck:
    at: datetime
    phase: SlotPhase


def _peek_check(job: MethodSlotJob, now: datetime) -> datetime | DeferredCheck:
    if job.check_retry is not None:
        return datetime.fromisoformat(job.check_retry["check_at"])
    started = job.started_check_at
    phase = SlotPhase(job.phase)
    due = due_check(job.slot_at, phase, now)
    fresh = job.status != SlotStatus.RUNNING
    if (
        due is not None
        and fresh
        and (started is None or due > started or (job.last_error and due == started))
    ):
        return due
    catch_up = catch_up_checks(job.slot_at)
    checks = window_checks(job.slot_at) if phase == SlotPhase.WINDOW else catch_up
    if (future := next_check(checks, now)) is not None:
        return DeferredCheck(future, phase)
    if phase == SlotPhase.WINDOW and now < catch_up[0]:
        return checks[-1]
    if (following := next_catch_up(job.slot_at, now, started)) is not None:
        return DeferredCheck(following, phase)
    return catch_up[-1]


def _exhaust(
    job: MethodSlotJob,
    site: WeatherSite,
    configuration: PlantConfiguration | None,
    unwritten: tuple[date, ...],
    outcomes: dict[str, str],
    now: datetime,
    *,
    status: MethodIssueStatus = MethodIssueStatus.ATTEMPTS_EXHAUSTED,
    error: str = "attempts_exhausted",
) -> None:
    _record_missing(job, site, configuration, status, outcomes, job.slot_at, unwritten)
    following = (
        next_catch_up(job.slot_at, now, job.started_check_at)
        if job.phase == SlotPhase.WINDOW
        else None
    )
    if following is None:
        _end(job, SlotStatus.FAILED, now, error)
    else:
        _schedule_check(job, following, SlotPhase.CATCH_UP)


def _configuration(job: MethodSlotJob, as_of: datetime | None = None) -> PlantConfiguration | None:
    return (
        PlantConfiguration.objects.filter(
            plant_id=job.plant_id, created_at__lte=as_of or job.slot_at
        )
        .order_by("-revision")
        .first()
    )


def _declared_by(job: MethodSlotJob, check: datetime | DeferredCheck) -> datetime:
    """A catch-up takes the capacity corrected before it, so a day refused for a wrong entry is
    forecast the same morning. Outages are read as of the morning: once one was edited since, the
    corrected stations may no longer fit them, and the morning's capacity stays."""
    if not isinstance(check, datetime) or check not in catch_up_checks(job.slot_at):
        return job.slot_at
    outage_edited = IncidentRevision.objects.filter(
        incident__plant_id=job.plant_id, created_at__gt=job.slot_at, created_at__lte=check
    ).exists()
    return job.slot_at if outage_edited else check


def _await_weather(job: MethodSlotJob, now: datetime) -> None:
    window = window_checks(job.slot_at)
    job.check_retry = None
    if following := next_check((*window, *catch_up_checks(job.slot_at)), now):
        _schedule_check(
            job, following, SlotPhase.WINDOW if following in window else SlotPhase.CATCH_UP
        )
    else:
        _end(job, SlotStatus.STALE, now, "waiting_for_weather")


class WeatherChangedError(Exception):
    def __init__(self, facts: PlantMethodFacts | None) -> None:
        self.facts = facts


@dataclass(frozen=True)
class Repeek:
    pass


@dataclass(frozen=True)
class Preparation:
    mode: Mode = Mode.PAID
    view: MorningOpportunity | None = None
    fault: OpenMeteoError | ValueError | None = None


def _matches(view: MorningOpportunity, region: Region, check_at: datetime, mode: Mode) -> bool:
    return (
        view.check_at == check_at
        and view.mode == mode
        and view.feed_contract_sha256 == feed_contract_sha256(mode)
        and view.latitude == coordinate_decimal(region.latitude)
        and view.longitude == coordinate_decimal(region.longitude)
        and view.timezone == region.timezone
    )


def _take_lease(
    scope: Scope,
    job: MethodSlotJob,
    facts: PlantMethodFacts,
    capacity: PlantCapacity,
    configuration: PlantConfiguration | None,
    now: datetime,
    check_at: datetime,
) -> Lease:
    region = job.plant.region
    internal = region.tenant.is_internal
    token = take(job, SlotStatus.RUNNING, now, LEASE)
    job.save(
        update_fields=(
            "status",
            "attempts",
            "lease_token",
            "lease_expires_at",
            "started_check_at",
            "requests_blocked_until",
        )
    )
    advance_turn(
        band("method", internal),
        workspace_id=region.tenant_id,
        item_id=job.plant_id,
        is_internal=internal,
        now=now,
    )
    claimed_inc_rev = getattr(job, "latest_incident_revision_id", None) or 0
    return Lease(
        scope,
        job,
        facts,
        capacity,
        configuration,
        token,
        region.revision,
        now,
        check_at,
        cast(datetime, job.lease_expires_at),
        claimed_inc_rev,
        deadline=time.monotonic() + TIME_LIMIT.total_seconds(),
    )


def _claim(scope: Scope, prepared: Preparation | None = None) -> Lease | Repeek | None:  # noqa: C901
    with transaction.atomic():
        job = scope.lock()
        now = timezone.now()
        if (
            job is None
            or job.status not in (*WAITING, SlotStatus.RUNNING)
            or job.available_at > now
            or held(job, SlotStatus.RUNNING, now)
        ):
            return None
        region = job.plant.region
        internal = region.tenant.is_internal
        if internal and (
            due_slot_jobs(now).filter(plant__region__tenant__is_internal=False).exists()
            or morning_opportunity_open(now, now)
        ):
            return None
        if region.status == RegionStatus.PENDING or (
            job.status in WAITING
            and region.status != RegionStatus.SUSPENDED
            and not qualified_zone(region.timezone)
        ):
            _end(job, SlotStatus.STALE, now, "region_changed")
            return None
        start = began_at(region, now)
        if start is None:
            return None
        refresh = is_refresh_slot(job.slot_at)
        if not refresh and not is_morning(job.slot_at):
            _end(job, SlotStatus.STALE, now, "schedule_changed")
            return None
        if morning_day_over(job.slot_at, region.timezone, now):
            _end(job, SlotStatus.STALE, now, "superseded")
            return None
        if refresh and refresh_paused(now):
            return None
        if start > job.slot_at:
            _end(job, SlotStatus.STALE, now, "region_changed")
            return None
        as_of = now if refresh else job.slot_at
        configuration = _configuration(job, as_of)
        facts = latest_site_facts(job.plant_id, region, as_of=as_of, withdrawal_as_of=now)
        if facts is None:
            if refresh:
                _end(job, SlotStatus.NO_NEW_RUN, now, MethodIssueStatus.FACTS_INCOMPLETE)
            elif (
                site_epoch_facts_queryset()
                .filter(plant_id=job.plant_id, recorded_at__lte=job.slot_at)
                .exists()
            ):
                _await_weather(job, now)
            elif PlantMethodFacts.objects.filter(
                plant_id=job.plant_id, recorded_at__lte=job.slot_at
            ).exists():
                _end(job, SlotStatus.STALE, now, "region_changed")
            return None
        if refresh:
            capacity = latest_capacity(job.plant_id, as_of=now)
            if capacity is None:
                _end(job, SlotStatus.NO_NEW_RUN, now, MethodIssueStatus.FACTS_INCOMPLETE)
                return None
            facts.plant = job.plant
            if configuration is None:
                _end(job, SlotStatus.FAILED, now, MethodIssueStatus.NO_CONFIGURATION)
                return None
            if METHOD_ISSUE.exhausted(job.attempts):
                _end(job, SlotStatus.FAILED, now, "attempts_exhausted")
                return None
            return _take_lease(scope, job, facts, capacity, configuration, now, job.slot_at)
        if job.check_retry and withdrawn_runs(job.check_retry["weather_ids"], now):
            job.check_retry = None
            job.save(update_fields=("check_retry",))
        check = _peek_check(job, now)
        capacity = latest_capacity(job.plant_id, as_of=_declared_by(job, check))
        if capacity is None:
            _end(job, SlotStatus.FAILED, now, MethodIssueStatus.FACTS_INCOMPLETE)
            return None
        facts.plant = job.plant
        if METHOD_ISSUE.exhausted(job.attempts):
            site = _site(job, facts, capacity, Mode.PAID, configuration)
            days = checked_days(site, configuration, late_claim_at(job.slot_at, now))
            unwritten = Progress(_held_issues(job)).unwritten(days)
            _exhaust(job, site, configuration, unwritten, {}, now)
            return None
        if isinstance(check, DeferredCheck):
            _schedule_check(job, check.at, check.phase)
            return None
        check_at = check
        if prepared and job.check_retry is None:
            view = prepared.view
            if view is not None:
                if not _matches(view, region, check_at, prepared.mode):
                    return Repeek()
                if view.blocked_until:
                    job.requests_blocked_until = max(
                        job.requests_blocked_until or view.blocked_until, view.blocked_until
                    )
            elif (
                not prepared.fault
                and refusal(
                    configuration, capacity, facts, region, slot_day(job.slot_at, region.timezone)
                )
                is None
            ):
                return Repeek()
        if job.started_check_at is None or check_at > job.started_check_at:
            job.started_check_at = check_at
        return _take_lease(scope, job, facts, capacity, configuration, now, check_at)


class ComputationError(Exception):
    pass


class ComputeBudgetError(Exception):
    pass


class _DeliveryStoppedError(Exception):
    pass


class _RefreshReadError(Exception):
    pass


@dataclass(frozen=True, slots=True)
class _Contended:
    error_type: str


@dataclass(frozen=True, slots=True)
class _DeferPolicy:
    stage: str
    refund_attempt: bool = True
    error: str = "lock_contended"
    clear_check_retry: bool = False
    save_attempt: CheckAttempt | None = None
    overwrite_check_retry: bool = False
    preserve_final_reason: bool = False


def _commit_budget_seconds(lease: Lease) -> float:
    actor_left = lease.deadline - lease.monotonic()
    lease_left = (lease.expires_at - timezone.now()).total_seconds()
    return min(actor_left, lease_left)


def _defer_contended(
    lease: Lease,
    policy: _DeferPolicy,
) -> Literal["deferred", "ownership_lost", "lease_fallback"]:
    try:
        with transaction.atomic():
            job = (
                MethodSlotJob.objects.select_for_update(skip_locked=True)
                .filter(pk=lease.scope.job_id)
                .first()
            )
            if job is None:
                return (
                    "lease_fallback"
                    if MethodSlotJob.objects.filter(pk=lease.scope.job_id).exists()
                    else "ownership_lost"
                )
            now = timezone.now()
            if not owns(job, lease.token, SlotStatus.RUNNING, now):
                return "ownership_lost"
            exhausted = METHOD_ISSUE.exhausted(job.attempts)
            if policy.refund_attempt or (exhausted and policy.preserve_final_reason):
                job.attempts = max(0, job.attempts - 1)
                retry_at = now + _CONTENTION_RETRY_DELAY
            else:
                retry_at = next_retry_at(now, job.attempts)
            if policy.clear_check_retry:
                job.check_retry = None
            elif policy.save_attempt is not None and (
                policy.overwrite_check_retry or job.check_retry is None
            ):
                job.check_retry = policy.save_attempt.record()
            _retry_check(job, retry_at, policy.error)
            return "deferred"
    except DatabaseError as error:
        if is_lock_contention(error):
            return "lease_fallback"
        raise


def _commit_fallback(
    lease: Lease,
    policy: _DeferPolicy,
) -> Literal["deferred", "ownership_lost", "lease_fallback"]:
    if lease.expires_at <= timezone.now():
        return "ownership_lost"
    if _commit_budget_seconds(lease) <= DATABASE_LOCK_SECONDS:
        return "lease_fallback"
    return _defer_contended(lease, policy)


def _retry_lock_step[T](
    lease: Lease,
    policy: _DeferPolicy,
    step: Callable[
        [bool], tuple[Literal["ok"], T] | Literal["stale", "ownership_lost"] | _Contended
    ],
) -> tuple[Literal["ok"], T] | Literal["stale", "ownership_lost"]:
    if lease.expires_at <= timezone.now():
        return "ownership_lost"
    outcome = step(_commit_budget_seconds(lease) <= DATABASE_LOCK_SECONDS)
    if not isinstance(outcome, _Contended):
        return outcome
    last_error = outcome.error_type
    retries = 0
    for delay in _COMMIT_RETRY_DELAYS:
        if _commit_budget_seconds(lease) <= delay + DATABASE_STATEMENT_SECONDS:
            break
        lease.wait(delay)
        if _commit_budget_seconds(lease) <= DATABASE_STATEMENT_SECONDS:
            break
        retries += 1
        outcome = step(True)
        if outcome == "ownership_lost":
            logger.warning(
                "job_finish_contended kind=method job_id=%s error_type=%s "
                "retries=%s outcome=ownership_lost stage=%s",
                lease.scope.job_id,
                last_error,
                retries,
                policy.stage,
            )
            raise _DeliveryStoppedError
        if not isinstance(outcome, _Contended):
            logger.info(
                "job_finish_recovered kind=method job_id=%s error_type=%s retries=%s stage=%s",
                lease.scope.job_id,
                last_error,
                retries,
                policy.stage,
            )
            return outcome
        last_error = outcome.error_type
    deferred = _commit_fallback(lease, policy)
    logger.warning(
        "job_finish_contended kind=method job_id=%s error_type=%s retries=%s outcome=%s stage=%s",
        lease.scope.job_id,
        last_error,
        retries,
        deferred,
        policy.stage,
    )
    raise _DeliveryStoppedError


def _run_locked[T](
    lease: Lease,
    policy: _DeferPolicy,
    body: Callable[[MethodSlotJob, datetime], T],
    *,
    verify: CheckAttempt | tuple[int, ...] | None = None,
) -> tuple[Literal["ok"], T] | Literal["stale", "ownership_lost"]:
    def step(
        nowait: bool,
    ) -> tuple[Literal["ok"], T] | Literal["stale", "ownership_lost"] | _Contended:
        acquired = False
        try:
            with transaction.atomic():
                job = lease.scope.lock(
                    (lease, verify) if verify is not None else None, nowait=nowait
                )
                acquired = True
                current = lease._validate_locked(job, verify=verify is not None)
                if not isinstance(current, tuple):
                    return current
                return "ok", body(*current)
        except DatabaseError as error:
            if acquired or not is_lock_contention(error):
                raise
            return _Contended(type(error.__cause__).__name__)

    return _retry_lock_step(lease, policy, step)


def _stamp_refresh(lease: Lease, stamp: CheckAttempt) -> bool:
    def step(
        nowait: bool,
    ) -> tuple[Literal["ok"], None] | Literal["ownership_lost"] | _Contended:
        acquired = False
        try:
            with transaction.atomic():
                job = (
                    MethodSlotJob.objects.select_for_update(nowait=nowait)
                    .filter(pk=lease.scope.job_id)
                    .first()
                )
                acquired = True
                now = timezone.now()
                if job is None or not owns(job, lease.token, SlotStatus.RUNNING, now):
                    return "ownership_lost"
                job.check_retry = stamp.record()
                job.save(update_fields=("check_retry",))
                return "ok", None
        except DatabaseError as error:
            if acquired or not is_lock_contention(error):
                raise
            return _Contended(type(error.__cause__).__name__)

    return _retry_lock_step(lease, _DeferPolicy("refresh_stamp"), step) != "ownership_lost"


def _held_issues(job: MethodSlotJob) -> list[MethodIssue]:
    return list(
        MethodIssue.objects.filter(
            plant_id=job.plant_id, reference_at=job.slot_at, origin=MethodIssueOrigin.LIVE
        )
        .only("target_date", "slot_at", "status", "inputs", "version", "capacity_id")
        .order_by("slot_at", "target_date", "version")
    )


def _wake_forecast_updates_if_behind(
    job: MethodSlotJob, lease: Lease, rows: list[MethodIssue], now: datetime
) -> None:
    """Wake forecast-update reconciliation if live issues published behind newer edits."""
    live_rows = [
        row
        for row in rows
        if row.origin == MethodIssueOrigin.LIVE
        and row.status == MethodIssueStatus.ISSUED
        and row.mode == "paid"
    ]
    if not live_rows:
        return
    plant_id = lease.job.plant_id
    latest_cap_rev = getattr(job, "latest_cap_revision", None)
    behind_cap = latest_cap_rev is not None and any(
        row.capacity.revision < latest_cap_rev for row in live_rows
    )
    newer_inc_id = getattr(job, "newer_inc_id", None)
    behind_inc = newer_inc_id is not None and any(
        isinstance(row.inputs, dict)
        and newer_inc_id not in row.inputs.get("incident_revision_ids", ())
        for row in live_rows
    )
    behind_configuration = any(
        row.configuration_id != job.plant.current_configuration_id for row in live_rows
    )
    behind_answer = getattr(job, "newer_stop_answer", False)
    if behind_cap or behind_inc or behind_configuration or behind_answer:
        Plant.objects.filter(pk=plant_id, forecast_updates_dirty_since__isnull=True).update(
            forecast_updates_dirty_since=now
        )
        request_forward_forecast_update(plant_id)


def _tells_more(row: MethodIssue) -> bool:
    """Whether a refused first forecast says anything that the plant's last one did not."""
    last = (
        MethodIssue.objects.filter(
            plant_id=row.plant_id, target_date=row.target_date, origin=MethodIssueOrigin.LIVE
        )
        .order_by("-reference_at", "-slot_at")
        .first()
    )
    return (
        last is None
        or any(
            getattr(last, name) != getattr(row, name)
            for name in ("status", "configuration_id", "capacity_id", "facts_id")
        )
        or last.diagnostics.get("history_progress") != row.diagnostics.get("history_progress")
    )


def _first_day_refusal(row: MethodIssue, plan: RefreshPlan, now: datetime) -> str:
    """Why a day that shows no forecast gets none; empty where the row is its first."""
    if row.target_date not in plan.first:
        return "no_morning_forecast"
    if row.status != MethodIssueStatus.ISSUED:
        return row.status
    daylight = frozenset(map(datetime.fromisoformat, row.inputs["daylight"]))
    if not refresh_open(row.target_date, now, daylight, meter_changed=False, first=True):
        return "gate_closed"
    return ""


def _readings_changed(lease: Lease, rows: list[MethodIssue], cutoff: datetime) -> bool:
    read = [row for row in rows if "meter_state" in row.inputs]
    if not lease.configuration or not read:
        return False
    meter = _meter_at(lease, lease.configuration.measurement_basis, cutoff)
    return any(
        meter.through(row.target_date - METER_LAG_DAYS * DAY) != row.inputs["meter_state"]
        for row in read
    )


def linked_hours_changed(plant: Plant, rows: list[MethodIssue]) -> bool:
    # The plant lock fences decisions. Collectors and disconnects serialize on the grants.
    if not getattr(plant, "linked_use", None):
        return any("linked_hours" in row.inputs for row in rows)
    reads = [row for row in rows if "measurement_selection_policy" in row.inputs]
    if not reads:
        return False
    first = reads[0]
    configuration = first.configuration
    if configuration is None:
        return True
    cutoff = datetime.fromisoformat(
        first.inputs.get("meter_known_by", first.reference_at.isoformat())
    )
    scope = current_use(
        plant.pk, configuration.pk, configuration.measurement_basis, cutoff, lock=True
    )
    if not scope:
        return any("linked_hours" in row.inputs for row in reads)
    return any(
        row.inputs.get("linked_hours", {}).get("decision") != scope.use.pk
        or row.inputs.get("linked_hours", {}).get("revision") != scope.revision
        for row in reads
    )


def _publish(
    lease: Lease,
    job: MethodSlotJob,
    rows: list[MethodIssue],
    now: datetime,
    plan: RefreshPlan | None = None,
) -> str:
    """Recheck the visible issues while lease.current still holds the plant lock."""
    if linked_hours_changed(job.plant, rows) or _readings_changed(
        lease, rows, lease.started_at if plan else job.slot_at
    ):
        raise ComputationError if plan else PastChangedError
    current = newest_shown_issues([job.plant_id], [r.target_date for r in rows])
    ids = [p.get("id") for r in current.values() for p in (r.inputs["target_runs"] or {}).values()]
    withdrawn = withdrawn_runs(ids, now) if plan else set()
    reason = ""
    for row in rows.copy():
        prior = current.get((job.plant_id, row.target_date))
        if plan and (prior is None or row.target_date in plan.first):
            reason = _first_day_refusal(row, plan, now)
            if reason and not (reason == row.status and _tells_more(row)):
                rows.remove(row)
            continue
        if prior is None or row.status != MethodIssueStatus.ISSUED:
            if plan:
                rows.remove(row)
                reason = row.status
            continue
        try:
            change = newer_for_day(
                row.target_date,
                morning_reference(job.slot_at).date() + DAY,
                prior,
                recorded(row.inputs),
                row.inputs["meter_state"],
                calculated={**row.inputs, "capacity_id": row.capacity_id},
                withdrawn=withdrawn,
                lost=lost_centres(prior) if plan else (),
                morning=None if plan else job.slot_at,
            )
            if plan and not refresh_open(
                row.target_date,
                now,
                frozenset(map(datetime.fromisoformat, row.inputs["daylight"])),
                change.meter_changed,
            ):
                rows.remove(row)
                reason = "gate_closed"
            elif change.reason:
                rows.remove(row)
                reason = change.reason
                if plan and reason == "not_newer" and row.target_date in plan.missing:
                    reason = "point_missing"
            elif plan and job.check_retry and plan.days[row.target_date].sources <= change.sources:
                # The shown row is the evidence of success. Remember only refusals, including
                # a point the calculation skipped when it could still use a meter correction.
                job.check_retry["outcomes"].pop(row.target_date.isoformat(), None)
        except (LookupError, AttributeError, TypeError, ValueError) as error:
            log_fault("plant", job.plant_id, row.target_date, "publish", error)
            rows.remove(row)
    if rows:
        for row in rows:
            # What stood at a market deadline is read from this: when customers could see it.
            row.issued_at = max(row.issued_at, now)
        MethodIssue.objects.bulk_create(rows)
        _wake_forecast_updates_if_behind(job, lease, rows, now)
    return reason


def _store(lease: Lease, rows: list[MethodIssue], attempt: CheckAttempt) -> None:
    if not rows:
        lease.trial.candidates.clear()
        return

    def commit(job: MethodSlotJob, now: datetime) -> None:
        lease.trial.verify()
        _publish(lease, job, rows, now)
        job.check_retry = attempt.record()
        job.save(update_fields=("check_retry",))

    outcome = _run_locked(
        lease, _DeferPolicy("store", save_attempt=attempt), commit, verify=attempt
    )
    if not isinstance(outcome, tuple):
        raise LeaseLostError


def _compute_start(elapsed: Callable[[], float]) -> float:
    started = elapsed()
    if started >= COMPUTE_START_LIMIT:
        raise ComputeBudgetError
    return started


def _meter(lease: Lease, site: WeatherSite) -> Meter:
    return _meter_at(lease, site.measurement_basis, lease.job.slot_at)


def _meter_at(lease: Lease, basis: str | None, cutoff: datetime) -> Meter:
    pk = lease.job.plant_id
    return meter_states(
        {pk: history_start(lease.facts.history_from, lease.capacity)},
        morning_reference(lease.job.slot_at).date(),
        cutoff,
        {pk: basis},
    )[pk]


def _compute_group(
    site: WeatherSite,
    lease: Lease,
    prepared: PreparedCall,
    label: datetime,
    elapsed: Callable[[], float],
    *,
    since: float | None = None,
) -> list[MethodIssue]:
    begun = _compute_start(elapsed)
    started = begun if since is None else since
    cutoff = lease.started_at if is_refresh_slot(site.slot) else site.slot
    prepared = lease.trial.begin(site, prepared, cutoff)
    rows = issue.compute_rows(
        site,
        cast(PlantConfiguration, lease.configuration),
        prepared,
        lambda: elapsed() - started,
        retry_database_errors=is_refresh_slot(site.slot),
        label=label,
    )
    lease.trial.finish(prepared)
    return rows


def _compute(
    lease: Lease,
    check: MorningCheck,
    attempt: CheckAttempt,
    days: tuple[date, ...],
    elapsed: Callable[[], float],
    *,
    shared: SharedWork,
) -> list[MethodIssue]:
    if not days:
        return []
    _compute_start(elapsed)
    # Before the readings: one stored in between is then new to the state, never hidden by it.
    meter = _meter(lease, check.site)
    shared.follow_meter(meter.values)
    prepare_inputs = prepare_evidence if lease.trial.may_serve(lease.job.plant_id) else prepare
    prepared = prepare_inputs(
        check.site,
        check.as_of,
        check.outcomes,
        weather_ids=list(attempt.weather_ids),
        target_days=days,
        shared=shared,
    )
    rows = _compute_group(check.site, lease, prepared, attempt.label(lease.job.slot_at), elapsed)
    if all(row.status == MethodIssueStatus.METHOD_ERROR for row in rows):
        raise ComputationError
    accepted: list[MethodIssue] = []
    for row in rows:
        row.inputs["meter_state"] = meter.through(row.target_date - METER_LAG_DAYS * DAY)
        if (
            (row.status == MethodIssueStatus.ISSUED or check.ends_window)
            and check.progress.accepts(row, check.catch_up)
        ) or (check.catch_up and check.progress.newly_refused(row)):
            accepted.append(row)
    return accepted


def _previous_permanent_gaps(job: MethodSlotJob, before: datetime) -> set[tuple[date, Member]]:
    history = MethodCheck.objects.filter(job=job, check_at__lt=before)
    return {
        (date.fromisoformat(day["day"]), Member(member))
        for issued in history.values_list("issued", flat=True)
        for day in issued
        for member, reason in day["fallbacks"].items()
        if reason == RunOutcome.PERMANENT_GAP
    }


def _committed_issues(job: MethodSlotJob, check_at: datetime, label: datetime) -> list[MethodIssue]:
    previous = MethodCheck.objects.filter(job=job, check_at__lt=check_at)
    recorded = {
        date.fromisoformat(day["day"])
        for issued in previous.values_list("issued", flat=True)
        for day in issued
        if day["label"] == label.isoformat()
    }
    return list(
        MethodIssue.objects.filter(
            plant_id=job.plant_id,
            reference_at=job.slot_at,
            slot_at=label,
            origin=MethodIssueOrigin.LIVE,
        )
        .exclude(target_date__in=recorded)
        .only("target_date", "slot_at", "status", "inputs")
    )


def _finish(
    lease: Lease,
    check: MorningCheck,
    rows: list[MethodIssue],
    meter_complete: bool,
    attempt: CheckAttempt,
) -> None:
    def commit(job: MethodSlotJob, now: datetime) -> None:
        now = max(now, lease.started_at, attempt.started_at)
        lease.trial.verify()
        computed = rows.copy()
        if rows:
            _publish(lease, job, rows, now)
        check.progress.add(computed)
        if not MethodCheck.objects.filter(job=job, check_at=lease.check_at).exists():
            committed = _committed_issues(job, lease.check_at, attempt.label(job.slot_at))
            MethodCheck.objects.create(
                job=job,
                check_at=lease.check_at,
                started_at=attempt.started_at,
                finished_at=now,
                runs=[run.record() for run in check.runs],
                issued=check.issued(committed),
                late_days=check.late_days(committed),
                meter_day_complete=meter_complete,
            )
        job.attempts -= 1
        job.check_retry = None
        gaps = (
            _previous_permanent_gaps(job, lease.check_at)
            if check.catch_up or check.ends_window
            else set()
        )
        if following := check.following(now, gaps):
            phase, at = following
            _schedule_check(job, at, phase)
        else:
            _end(job, SlotStatus.SUCCEEDED, now)

    _run_locked(
        lease,
        _DeferPolicy("finish", save_attempt=attempt if attempt.runs else None),
        commit,
        verify=attempt,
    )


def _record_missing(
    job: MethodSlotJob,
    site: WeatherSite,
    configuration: PlantConfiguration | None,
    status: MethodIssueStatus,
    outcomes: dict[str, str],
    label: datetime,
    days: tuple[date, ...],
) -> None:
    if job.phase == SlotPhase.WINDOW and days:
        MethodIssue.objects.bulk_create(
            issue.failure_rows(site, configuration, status, outcomes, days=days, label=label)
        )


@dataclass(frozen=True)
class Writable:
    days: tuple[date, ...]
    label: datetime


def _fail(
    lease: Lease,
    site: WeatherSite,
    writable: Writable,
    status: MethodIssueStatus,
    outcomes: dict[str, str],
    *,
    error: str,
    retry: bool = False,
    attempt: CheckAttempt | None = None,
) -> None:
    def commit(job: MethodSlotJob, now: datetime) -> None:
        progress = Progress(_held_issues(job))
        if not retry:
            missing = tuple(
                day for day in writable.days if not progress.committed(day, writable.label)
            )
            _record_missing(
                job, site, lease.configuration, status, outcomes, writable.label, missing
            )
            job.attempts -= 1
            _end(job, SlotStatus.FAILED, now, error)
        elif METHOD_ISSUE.exhausted(job.attempts):
            unwritten = progress.unwritten(writable.days)
            _exhaust(
                job, site, lease.configuration, unwritten, outcomes, now, status=status, error=error
            )
        else:
            if attempt is not None:
                job.check_retry = attempt.record()
            _retry_check(job, next_retry_at(now, job.attempts), error)

    policy = (
        _DeferPolicy(
            "fail",
            refund_attempt=False,
            error=error,
            save_attempt=attempt,
            overwrite_check_retry=True,
            preserve_final_reason=True,
        )
        if retry
        else _DeferPolicy("fail")
    )
    _run_locked(lease, policy, commit)


def _refused_days(lease: Lease, days: tuple[date, ...]) -> dict[date, MethodIssueStatus]:
    region = lease.job.plant.region
    reasons = (
        refusal(lease.configuration, lease.capacity, lease.facts, region, day) for day in days
    )
    return {day: reason for day, reason in zip(days, reasons, strict=True) if reason is not None}


def _record_refused_days(
    lease: Lease,
    site: WeatherSite,
    refused: dict[date, MethodIssueStatus],
    label: datetime,
    unwritten: tuple[date, ...],
) -> None:
    if not unwritten:
        return

    def commit(job: MethodSlotJob, _now: datetime) -> None:
        for day in unwritten:
            _record_missing(job, site, lease.configuration, refused[day], {}, label, (day,))

    if not isinstance(_run_locked(lease, _DeferPolicy("refused_days"), commit), tuple):
        raise _DeliveryStoppedError


def _site(
    job: MethodSlotJob,
    facts: PlantMethodFacts,
    capacity: PlantCapacity,
    mode: Mode,
    configuration: PlantConfiguration | None,
) -> WeatherSite:
    plant = plant_facts(job.plant.region, facts)
    basis = configuration.measurement_basis if configuration is not None else None
    return WeatherSite(plant, facts, capacity, job.slot_at, mode, basis)


def _attempt(row: MorningOpportunity | None) -> CheckAttempt:
    if not row or not row.started_at or not row.snapshot_at or row.runs is None:
        raise ValueError("A morning check needs a sealed weather view.")
    return CheckAttempt(
        row.check_at,
        row.started_at,
        row.snapshot_at,
        tuple(row.weather_ids or ()),
        tuple(map(RunCheck.from_record, row.runs)),
        row.outcomes or {},
    )


def _without_withdrawn(attempt: CheckAttempt, site: WeatherSite, now: datetime) -> CheckAttempt:
    removed = withdrawn_runs(attempt.weather_ids, now)
    if not removed:
        return attempt
    kept = tuple(pk for pk in attempt.weather_ids if pk not in removed)
    snapshot = tuple(map(summary, summaries(HostedRun.objects.filter(pk__in=kept).order_by("pk"))))
    runs = aligned_checks(
        site.point, site.mode, site.plant.timezone, attempt.runs, snapshot, attempt.snapshot_at
    )
    return replace(attempt, weather_ids=kept, runs=runs)


def _deliver(lease: Lease, prepared: Preparation, elapsed: Callable[[], float]) -> None:
    refreshed = False
    override: CheckAttempt | None = None
    try:
        while True:
            try:
                _deliver_check(lease, prepared, elapsed, override=override)
                return
            except WeatherChangedError as changed:
                changed_facts = changed.facts
                was_refreshed = refreshed

                def handle_weather(
                    job: MethodSlotJob,
                    now: datetime,
                    *,
                    facts: PlantMethodFacts | None = changed_facts,
                    already_refreshed: bool = was_refreshed,
                ) -> tuple[MethodSlotJob, datetime, CheckAttempt, PlantMethodFacts] | None:
                    saved_retry = job.check_retry
                    job.check_retry = None
                    if facts is None:
                        job.attempts -= 1
                        _await_weather(job, now)
                        return None
                    if already_refreshed:
                        _retry_check(job, next_retry_at(now, job.attempts), "weather_withdrawn")
                        return None
                    base = (
                        CheckAttempt.from_record(saved_retry)
                        if saved_retry is not None
                        else _attempt(prepared.view)
                    )
                    job.save(update_fields=("check_retry",))
                    return job, now, base, facts

                policy = (
                    _DeferPolicy(
                        "weather",
                        refund_attempt=False,
                        error="weather_withdrawn",
                        clear_check_retry=True,
                    )
                    if was_refreshed and changed_facts is not None
                    else _DeferPolicy("weather", clear_check_retry=True)
                )
                outcome = _run_locked(lease, policy, handle_weather)
                if not isinstance(outcome, tuple) or outcome[1] is None:
                    return
                job, now, base, next_facts = outcome[1]
                next_facts.plant = job.plant
                lease = replace(lease, job=job, facts=next_facts, trial=Trial())
                refreshed = True
                site = _site(job, lease.facts, lease.capacity, prepared.mode, lease.configuration)
                override = _without_withdrawn(base, site, now)
    except _DeliveryStoppedError:
        return


def _deliver_check(
    lease: Lease,
    prepared: Preparation,
    elapsed: Callable[[], float],
    *,
    override: CheckAttempt | None = None,
) -> None:
    job = lease.job
    progress = Progress(_held_issues(job))
    site = _site(job, lease.facts, lease.capacity, prepared.mode, lease.configuration)
    days = checked_days(site, lease.configuration, late_claim_at(job.slot_at, lease.started_at))
    replay = None if job.check_retry is None else CheckAttempt.from_record(job.check_retry)
    label = (
        check_label(job.slot_at, lease.check_at, lease.started_at, lease.started_at)
        if replay is None
        else replay.label(job.slot_at)
    )
    refused = _refused_days(lease, days)
    if refused and len(refused) == len(days):
        reason = refused[days[0]]
        _fail(lease, site, Writable(days, label), reason, {}, error=reason)
        return
    _record_refused_days(lease, site, refused, label, progress.unwritten(refused))
    days = tuple(day for day in days if day not in refused)
    if prepared.fault:
        fault = prepared.fault
        access_error = isinstance(fault, OpenMeteoError)
        _fail(
            lease,
            site,
            Writable(days, label),
            MethodIssueStatus.ATTEMPTS_EXHAUSTED
            if access_error
            else MethodIssueStatus.METHOD_ERROR,
            {"access": fault.code} if isinstance(fault, OpenMeteoError) else {},
            error=fault.code if isinstance(fault, OpenMeteoError) else "method_error",
            retry=True,
        )
        return
    attempt = override or replay or _attempt(prepared.view)
    label = attempt.label(job.slot_at)
    errors = attempt.outcomes
    shared = SharedWork()
    try:
        catch_up = job.phase == SlotPhase.CATCH_UP
        needed = progress.needed(site, label, catch_up, days)
        if replay is None:
            as_of = attempt.snapshot_at
            shared.follow_meter(_meter(lease, site).values)
            attempt = replace(
                attempt,
                runs=tuple(run for run in attempt.runs if run.member in needed.get(run.day, set())),
            )
            if (
                refusals := history_refusal(
                    site,
                    tuple(needed),
                    issue.HISTORY_THRESHOLDS,
                    as_of=as_of,
                    weather_ids=list(attempt.weather_ids),
                    shared=shared,
                )
            ) is not None:
                attempt = replace(attempt, runs=())
                check = MorningCheck(
                    site,
                    lease.check_at,
                    as_of,
                    progress,
                    (),
                    errors,
                    catch_up=catch_up,
                    days=days,
                )
                commit_label = attempt.label(job.slot_at)
                unwritten = {
                    day: status
                    for day, status in refusals.items()
                    if not progress.committed(day, commit_label)
                }
                rows = (
                    issue.history_refusal_rows(
                        site, lease.configuration, unwritten, errors, label=commit_label
                    )
                    if check.ends_window and unwritten
                    else []
                )
                _finish(lease, check, rows, meter_day_complete(site), attempt)
                return
        check = MorningCheck(
            site,
            lease.check_at,
            attempt.snapshot_at,
            progress,
            attempt.runs,
            attempt.outcomes,
            catch_up=catch_up,
            days=days,
        )
        _check(lease, check, attempt, check.ready(needed), elapsed, shared=shared)
    except LeaseLostError:
        return
    except (ComputeBudgetError, ComputationError, ValueError) as error:
        code = "compute_budget" if isinstance(error, ComputeBudgetError) else "method_error"
        if isinstance(error, ValueError):
            log_failure(logger, "method_inputs_failed", error, plant_id=lease.facts.plant_id)
        status = (
            MethodIssueStatus.ATTEMPTS_EXHAUSTED
            if isinstance(error, ComputeBudgetError)
            else MethodIssueStatus.METHOD_ERROR
        )
        _fail(
            lease,
            site,
            Writable(days, label),
            status,
            errors,
            error=code,
            retry=True,
            attempt=attempt,
        )


def _check(
    lease: Lease,
    check: MorningCheck,
    attempt: CheckAttempt,
    ready: set[date],
    elapsed: Callable[[], float],
    *,
    shared: SharedWork,
) -> None:
    site = check.site
    today = slot_day(site.slot, site.plant.timezone)
    ahead = tuple(day for day in horizons(site.slot, site.plant.timezone) if day in ready)
    for final, group in ((False, ahead), (True, (today,) if today in ready else ())):
        while True:
            rows = _compute(lease, check, attempt, group, elapsed, shared=shared)
            try:
                if not final:
                    _store(lease, rows, attempt)
                    check.progress.add(rows)
                else:
                    _finish(lease, check, rows, meter_day_complete(site), attempt)
                break
            except PastChangedError:
                shared = SharedWork()


def _prepare_check(
    job: MethodSlotJob,
    elapsed: Callable[[], float],
    wait_budget: timedelta,
    wait: Callable[[float], None],
) -> Preparation | OpportunityBusy | Repeek:
    region = job.plant.region
    now = timezone.now()
    start = began_at(region, now)
    if (
        start is None
        or start > job.slot_at
        or not is_morning(job.slot_at)
        or not qualified_zone(region.timezone)
        or morning_day_over(job.slot_at, region.timezone, now)
        or METHOD_ISSUE.exhausted(job.attempts)
        or (
            region.tenant.is_internal
            and (
                due_slot_jobs(now).filter(plant__region__tenant__is_internal=False).exists()
                or morning_opportunity_open(now, now)
            )
        )
    ):
        return Preparation()
    check = _peek_check(job, now)
    if isinstance(check, DeferredCheck):
        return Preparation()
    configuration = _configuration(job)
    if configuration is None or configuration.region_revision != region.revision:
        return Preparation()
    facts = latest_site_facts(job.plant_id, region, as_of=job.slot_at, withdrawal_as_of=now)
    if facts is None or refusal(
        configuration,
        latest_capacity(job.plant_id, as_of=_declared_by(job, check)),
        facts,
        region,
        slot_day(job.slot_at, region.timezone),
    ):
        return Preparation()
    try:
        access = morning_opportunities.configured_access()
        if job.check_retry is not None:
            return Preparation(access.mode)
        key = opportunity(
            rounded_point(region.latitude, region.longitude),
            access.mode,
            region.timezone,
            job.slot_at,
            check,
        )
        view = ensure_sealed_opportunity(
            key,
            access,
            elapsed,
            wait_budget=wait_budget,
            wait=wait,
            may_collect=not region.tenant.is_internal,
            authorized=lambda: (
                not Tenant.objects.filter(pk=region.tenant_id, is_internal=True).exists()
            ),
        )
    except (OpenMeteoError, ValueError) as error:
        return Preparation(fault=error)
    if isinstance(view, OpportunityBusy):
        return view
    return Preparation(access.mode, view) if view else Repeek()


def _yield_busy(job_id: int, retry_at: datetime) -> None:
    def update() -> None:
        with transaction.atomic():
            job = (
                MethodSlotJob.objects.select_for_update(skip_locked=True)
                .filter(pk=job_id, status__in=WAITING)
                .first()
            )
            if job and job.available_at < retry_at:
                job.available_at = retry_at
                job.save(update_fields=("available_at",))

    claim_unless_contended("method", job_id, update)


def _retry_refresh(lease: Lease, error: str) -> None:
    def commit(job: MethodSlotJob, now: datetime) -> None:
        if METHOD_ISSUE.exhausted(job.attempts):
            _end(job, SlotStatus.FAILED, now, error)
        else:
            _retry_check(job, next_retry_at(now, job.attempts), error)

    _run_locked(
        lease,
        _DeferPolicy(
            "refresh_retry",
            refund_attempt=False,
            error=error,
            preserve_final_reason=True,
        ),
        commit,
    )


@dataclass
class RefreshResult:
    rows: list[MethodIssue]
    weather_ids: tuple[int, ...]


def _compute_knowing_yesterday(
    site: WeatherSite,
    lease: Lease,
    prepared: PreparedCall,
    label: datetime,
    elapsed: Callable[[], float],
    since: float,
) -> MethodIssue | yesterday.Refusal:
    if why := yesterday.unreadable(prepared):
        return why
    prepared = lease.trial.begin(site, prepared, lease.started_at)
    answer = issue.row_that_knows_yesterday(
        site,
        cast(PlantConfiguration, lease.configuration),
        prepared,
        lambda: elapsed() - since,
        label=label,
    )
    lease.trial.finish(prepared)
    return answer


def _compute_refresh(
    lease: Lease,
    site: WeatherSite,
    plan: RefreshPlan,
    elapsed: Callable[[], float],
    day: date,
    shared: SharedWork,
) -> RefreshResult:
    claim_now = lease.started_at
    shared.follow_meter(plan.days[day].meter)
    _compute_start(elapsed)
    prepare_inputs = prepare_evidence if lease.trial.may_serve(lease.job.plant_id) else prepare
    since: float | None = None
    label = max(lease.job.slot_at, claim_now)

    def prepared_with(read_through: date | None) -> PreparedCall:
        return prepare_inputs(
            site,
            claim_now,
            {},
            target_days=(day,),
            meter_known_by=claim_now,
            read_through=read_through,
            shared=shared,
        )

    rows: list[MethodIssue] = []
    known: yesterday.Yesterday | None = None
    if last := yesterday.teaches(site, day, claim_now):
        prepared = prepared_with(last)
        since = elapsed()
        answer = _compute_knowing_yesterday(site, lease, prepared, label, elapsed, since)
        if isinstance(answer, MethodIssue):
            rows, known = [answer], yesterday.Yesterday(last)
        else:
            known = yesterday.Yesterday(last, answer)
    if not rows:
        # As if yesterday had not been asked: its readings also decide which older ones count.
        # By the slot, so that a repetition after midnight reads the same days.
        ended = ended_since_the_morning(site.slot, site.plant.timezone, day)
        prepared = prepared_with(ended if day in plan.first else None)
        rows = _compute_group(site, lease, prepared, label, elapsed, since=since)
    for row in rows:
        if known:
            row.diagnostics["yesterday"] = known.record()
        if row.status == MethodIssueStatus.METHOD_ERROR or row.diagnostics.get(FAILED_VERSIONS):
            raise ComputationError
        row.inputs["meter_state"] = plan.days[day].meter
    plan.missing.update(prepared.missing_points)
    return RefreshResult(rows, tuple(cast(list[int], prepared.manifest["weather_ids"])))


def _refresh_day(
    lease: Lease,
    site: WeatherSite,
    plan: RefreshPlan,
    elapsed: Callable[[], float],
    day: date,
    shared: SharedWork,
    *,
    prior_retry: str = "",
) -> tuple[bool, str] | None:
    """Whether a forecast was published, and why not; None once the lease is lost."""
    try:
        result = _compute_refresh(lease, site, plan, elapsed, day, shared)
    except OperationalError as error:
        if is_lock_contention(error):
            raise
        raise _RefreshReadError from error

    def commit(job: MethodSlotJob, now: datetime) -> tuple[bool, str]:
        lease.trial.verify()
        reason = _publish(lease, job, result.rows, now, plan)
        issued = any(row.status == MethodIssueStatus.ISSUED for row in result.rows)
        if issued:
            job.save(update_fields=("check_retry",))
        return issued, reason

    policy = (
        _DeferPolicy(
            "refresh_day",
            refund_attempt=False,
            error=prior_retry,
            preserve_final_reason=True,
        )
        if prior_retry
        else _DeferPolicy("refresh_day")
    )
    try:
        outcome = _run_locked(lease, policy, commit, verify=result.weather_ids)
    except PastChangedError:
        return _refresh_day(lease, site, plan, elapsed, day, SharedWork(), prior_retry=prior_retry)
    return outcome[1] if isinstance(outcome, tuple) else None


def _refresh_days(
    lease: Lease, site: WeatherSite, plan: RefreshPlan, elapsed: Callable[[], float]
) -> None:
    region = lease.job.plant.region
    today = slot_day(lease.started_at, region.timezone)
    shared = SharedWork()
    published = False
    reason = ""
    retry = ""
    # Publish the bid before work on another day can fail or exhaust the lease.
    for day in sorted(plan.pending, key=lambda d: (d == today, d)):
        try:
            refused = refusal(lease.configuration, lease.capacity, lease.facts, region, day)
            if refused:
                reason = refused
                continue
            answer = _refresh_day(lease, site, plan, elapsed, day, shared, prior_retry=retry)
            if answer is None:
                return
            issued, reason = answer
            published = published or issued
        except (ComputationError, ValueError) as error:
            if isinstance(error, ValueError):
                log_failure(
                    logger, "refresh_method_inputs_failed", error, plant_id=lease.facts.plant_id
                )
            retry = "method_error"
        except WeatherChangedError:
            lease.trial.candidates.clear()
            retry = "weather_withdrawn"
    if retry:
        _retry_refresh(lease, retry)
        return

    def commit_finish(job: MethodSlotJob, now: datetime) -> None:
        job.attempts = max(0, job.attempts - 1)
        if published:
            _end(job, SlotStatus.SUCCEEDED, now)
        else:
            _end(job, SlotStatus.NO_NEW_RUN, now, reason or "no_new_run")

    _run_locked(lease, _DeferPolicy("refresh_finish"), commit_finish)


def _deliver_refresh(lease: Lease, elapsed: Callable[[], float]) -> None:
    morning = morning_reference(lease.job.slot_at)
    site = _site(lease.job, lease.facts, lease.capacity, Mode.PAID, lease.configuration)
    try:
        try:
            pk = lease.job.plant_id
            try:
                plan = refresh_plans(morning, lease.started_at, [pk]).get(
                    pk, RefreshPlan(lease.started_at)
                )
            except OperationalError as error:
                if is_lock_contention(error):
                    raise
                raise _RefreshReadError from error
            stamp = CheckAttempt(
                lease.job.slot_at, lease.started_at, lease.started_at, (), (), plan.outcomes
            )
            if not _stamp_refresh(lease, stamp):
                return
            _refresh_days(lease, site, plan, elapsed)
        except (ComputeBudgetError, _RefreshReadError, ValueError) as error:
            if isinstance(error, ValueError):
                log_failure(
                    logger, "refresh_method_inputs_failed", error, plant_id=lease.facts.plant_id
                )
            _retry_refresh(
                lease,
                "compute_budget" if isinstance(error, ComputeBudgetError) else "method_error",
            )
    except _DeliveryStoppedError:
        return


def deliver_method_issue(
    job_id: int,
    *,
    monotonic: Callable[[], float] = time.monotonic,
    wait_budget: timedelta = timedelta(),
    wait: Callable[[float], None] = time.sleep,
    started: float | None = None,
) -> bool:
    """Whether this call ran the job."""
    began = monotonic() if started is None else started
    deadline = began + TIME_LIMIT.total_seconds()

    def elapsed() -> float:
        return monotonic() - began

    for attempt in range(2):
        if attempt and elapsed() >= LAST_REQUEST_START:
            return False
        job = (
            MethodSlotJob.objects.select_related("plant__region__tenant")
            .filter(morning_phase(), pk=job_id)
            .first()
        )
        now = timezone.now()
        if (
            job is None
            or job.status not in (*WAITING, SlotStatus.RUNNING)
            or job.available_at > now
            or held(job, SlotStatus.RUNNING, now)
        ):
            return False
        region = job.plant.region
        scope = Scope(job_id, job.plant_id, region.pk, region.tenant_id)
        if is_refresh_slot(job.slot_at):
            lease = claim_unless_contended("method", job_id, partial(_claim, scope, None))
            if isinstance(lease, Lease):
                _deliver_refresh(
                    replace(lease, monotonic=monotonic, wait=wait, deadline=deadline), elapsed
                )
            return isinstance(lease, Lease)
        prepared = _prepare_check(job, elapsed, wait_budget, wait)
        if isinstance(prepared, OpportunityBusy):
            _yield_busy(job_id, prepared.retry_at)
            return False
        if isinstance(prepared, Repeek):
            continue
        lease = claim_unless_contended("method", job_id, partial(_claim, scope, prepared))
        if isinstance(lease, Repeek):
            continue
        if lease:
            _deliver(
                replace(lease, monotonic=monotonic, wait=wait, deadline=deadline),
                prepared,
                elapsed,
            )
        return lease is not None
    return False
