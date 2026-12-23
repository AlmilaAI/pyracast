import logging
import time
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta
from functools import partial
from typing import TypedDict, cast
from uuid import UUID

from django.db import transaction
from django.db.models import Exists, Q, Subquery
from django.utils import timezone

from pyracast.accounts.fairness import advance_turn, band
from pyracast.accounts.models import Tenant
from pyracast.background.claims import claim_unless_contended
from pyracast.background.deadlines import LEASE
from pyracast.background.failures import log_failure
from pyracast.background.lease import held, holding, owns, release, take
from pyracast.background.retry_policy import METHOD_ISSUE
from pyracast.forecast_method.contract import Member, PlantFacts
from pyracast.forecasts.timing import update_start
from pyracast.hosted_weather.capacity import provider_denial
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
from pyracast.openmeteo.access import Mode, configured_access
from pyracast.openmeteo.client import OpenMeteoError
from pyracast.plants.capacity import begun_by, capacity_rows, latest_capacity
from pyracast.plants.layout import layout_refusal
from pyracast.plants.models import (
    MethodIssue,
    MethodIssueOrigin,
    MethodIssueStatus,
    Plant,
    PlantCapacity,
    PlantConfiguration,
    PlantMethodFacts,
)
from pyracast.plants.morning_work import available_slots
from pyracast.provider_retry import next_retry_at
from pyracast.regions.models import Region, RegionStatus
from pyracast.update_clock import (
    catch_up_checks,
    is_morning,
    is_shadow_slot,
    morning_of,
    qualified_zone,
    update_windows,
    window_checks,
)

from . import issue, morning_opportunities
from .assemble import CoverageIndex, daylight_starts, horizons, hours_on, morning_day_over, slot_day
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
    KEY_REFUSED,
    LAST_REQUEST_START,
    LeaseLostError,
    RunCheck,
    RunOutcome,
    RunRecord,
    aligned_checks,
)
from .gate import gate_run, target_candidates
from .inputs import (
    WeatherSite,
    history_refusal,
    latest_site_facts,
    prepare,
    site_epoch_facts_queryset,
    undated_plant_facts,
    valid_site_facts_queryset,
    visible_weather_snapshot,
)
from .models import MethodCheck, MethodSlotJob, SlotPhase, SlotStatus
from .morning_opportunities import OpportunityBusy, ensure_sealed_opportunity
from .morning_schedule import morning_opportunity_open, opportunity
from .retrospective_throttle import live_work_open
from .slots import WAITING, due_slot_jobs, issuable, refusal_cleared
from .version_comparison import forecast_beside, leave_usual_version

logger = logging.getLogger(__name__)


def lock_plant_for_forecast(
    tenant_id: int, region_id: int, plant_id: int, *, nowait: bool = False
) -> Plant | None:
    tenant = Tenant.objects.select_for_update(nowait=nowait).get(pk=tenant_id)
    region = (
        Region.objects.active()
        .select_for_update(nowait=nowait)
        .filter(pk=region_id, tenant=tenant)
        .first()
    )
    if region is None:
        return None
    region.tenant = tenant
    plant = Plant.objects.select_for_update(nowait=nowait).get(pk=plant_id, region=region)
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

    def lock(self, verify: tuple[Lease, CheckAttempt] | None = None) -> MethodSlotJob | None:
        plant = lock_plant_for_forecast(self.tenant_id, self.region_id, self.plant_id)
        if plant is None:
            return None
        jobs = MethodSlotJob.objects.select_for_update()
        if verify:
            lease, attempt = verify
            now = timezone.now()
            current_facts = (
                valid_site_facts_queryset(lease.job.slot_at, withdrawal_as_of=now)
                .filter(plant=plant)
                .order_by("-revision")
            )
            latest_cap = PlantCapacity.objects.filter(plant_id=self.plant_id).order_by("-revision")
            newer_inc = (
                IncidentRevision.objects.filter(incident__plant_id=self.plant_id)
                .filter(
                    Q(pk__gt=lease.claimed_incident_revision_id)
                    | Q(created_at__gt=lease.job.slot_at)
                )
                .order_by("-pk")
            )
            verified = jobs.annotate(
                current_facts_id=Subquery(current_facts.values("pk")[:1]),
                withdrawn=Exists(
                    HostedRunWithdrawal.objects.filter(
                        run_id__in=attempt.weather_ids, withdrawn_at__lte=now
                    )
                ),
                latest_cap_revision=Subquery(latest_cap.values("revision")[:1]),
                newer_inc_id=Subquery(newer_inc.values("pk")[:1]),
                newer_stop_answer=Exists(
                    OutageCandidate.objects.filter(
                        plant_id=self.plant_id,
                        kind=OutageCandidateKind.FULL_STOP,
                        review_status=OutageReviewStatus.REJECTED,
                        reviewed_at__gt=lease.job.slot_at,
                    )
                ),
            ).get(pk=self.job_id)
            if owns(verified, lease.token, SlotStatus.RUNNING, now) and (
                verified.withdrawn or verified.current_facts_id != lease.facts.pk
            ):
                raise WeatherChangedError(current_facts.first())
            verified.plant = plant
            return verified
        latest_inc = IncidentRevision.objects.filter(incident__plant_id=self.plant_id).order_by(
            "-pk"
        )
        job = jobs.annotate(latest_incident_revision_id=Subquery(latest_inc.values("pk")[:1])).get(
            pk=self.job_id
        )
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
    claimed_incident_revision_id: int = 0

    def current(self, attempt: CheckAttempt | None = None) -> tuple[MethodSlotJob, datetime] | None:
        job = self.scope.lock((self, attempt) if attempt else None)
        now = timezone.now()
        if job is None or not owns(job, self.token, SlotStatus.RUNNING, now):
            return None
        region = job.plant.region
        start = update_start(region)
        if region.revision != self.region_revision or start is None or start > job.slot_at:
            _end(job, SlotStatus.STALE, now, "region_changed")
            return None
        if morning_day_over(job.slot_at, region.timezone, now):
            _end(job, SlotStatus.STALE, now, "superseded")
            return None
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
            "key_refused",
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


def _conclude(job: MethodSlotJob, status: SlotStatus, now: datetime, error: str = "") -> None:
    if job.key_refused and refusal_cleared(job.slot_at, now):
        job.key_refused = False
        _schedule_check(job, catch_up_checks(job.slot_at)[0], SlotPhase.CATCH_UP)
    else:
        _end(job, status, now, error)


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
    if due is not None:
        if fresh and not job.key_refused and (started is None or due > started):
            return due
        if job.key_refused or (fresh and job.last_error and due == started):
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
        if job.phase == SlotPhase.WINDOW and not job.key_refused
        else None
    )
    if following is None:
        _conclude(job, SlotStatus.FAILED, now, error)
    else:
        _schedule_check(job, following, SlotPhase.CATCH_UP)


def _configuration(job: MethodSlotJob) -> PlantConfiguration | None:
    return (
        PlantConfiguration.objects.filter(plant_id=job.plant_id, created_at__lte=job.slot_at)
        .order_by("-revision")
        .first()
    )


def _access_outcomes(job: MethodSlotJob) -> dict[str, str]:
    if not job.key_refused:
        return {}
    if job.check_retry and (saved := job.check_retry["outcomes"].get("access")):
        return {"access": saved}
    try:
        mode = configured_access().mode
    except OpenMeteoError:
        mode = Mode.PAID
    return {"access": provider_denial(mode) or KEY_REFUSED}


def _await_weather(job: MethodSlotJob, now: datetime) -> None:
    window = window_checks(job.slot_at)
    job.check_retry = None
    if following := next_check((*window, *catch_up_checks(job.slot_at)), now):
        _schedule_check(
            job, following, SlotPhase.WINDOW if following in window else SlotPhase.CATCH_UP
        )
    else:
        _end(job, SlotStatus.STALE, now, "waiting_for_weather")


def _withdrawn(ids: list[int] | tuple[int, ...], now: datetime) -> bool:
    return HostedRunWithdrawal.objects.filter(run_id__in=ids, withdrawn_at__lte=now).exists()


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


def _claim(scope: Scope, prepared: Preparation | None = None) -> Lease | Repeek | None:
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
        start = update_start(region)
        if start is None:
            return None
        if not is_morning(job.slot_at):
            _end(job, SlotStatus.STALE, now, "schedule_changed")
            return None
        if morning_day_over(job.slot_at, region.timezone, now):
            _end(job, SlotStatus.STALE, now, "superseded")
            return None
        if start > job.slot_at:
            _end(job, SlotStatus.STALE, now, "region_changed")
            return None
        configuration = _configuration(job)
        if configuration is not None and configuration.region_revision != region.revision:
            _end(job, SlotStatus.STALE, now, "region_changed")
            return None
        facts = latest_site_facts(job.plant_id, region, as_of=job.slot_at, withdrawal_as_of=now)
        if facts is None:
            if (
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
        if job.check_retry and _withdrawn(job.check_retry["weather_ids"], now):
            job.check_retry = None
            job.save(update_fields=("check_retry",))
        capacity = latest_capacity(job.plant_id, as_of=job.slot_at)
        if capacity is None:
            _end(job, SlotStatus.FAILED, now, MethodIssueStatus.FACTS_INCOMPLETE)
            return None
        facts.plant = job.plant
        if METHOD_ISSUE.exhausted(job.attempts):
            site = _site(job, facts, capacity, Mode.PAID, configuration)
            days = checked_days(site, configuration, late_claim_at(job.slot_at, now))
            unwritten = Progress(_held_issues(job)).unwritten(days)
            _exhaust(job, site, configuration, unwritten, _access_outcomes(job), now)
            return None
        check = _peek_check(job, now)
        if isinstance(check, DeferredCheck):
            _schedule_check(job, check.at, check.phase)
            return None
        check_at = check
        if prepared and job.check_retry is None:
            view = prepared.view
            if view is not None:
                if not _matches(view, region, check_at, prepared.mode):
                    return Repeek()
                job.key_refused |= view.key_refused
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
        token = take(job, SlotStatus.RUNNING, now, LEASE)
        job.save(
            update_fields=(
                "status",
                "attempts",
                "lease_token",
                "lease_expires_at",
                "started_check_at",
                "key_refused",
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
            claimed_inc_rev,
        )


class ComputationError(Exception):
    pass


class ComputeBudgetError(Exception):
    pass


def _held_issues(job: MethodSlotJob) -> list[MethodIssue]:
    return list(
        MethodIssue.objects.filter(
            plant_id=job.plant_id, reference_at=job.slot_at, origin=MethodIssueOrigin.LIVE
        )
        .only("target_date", "slot_at", "status", "inputs", "version")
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


def _store(lease: Lease, rows: list[MethodIssue], attempt: CheckAttempt) -> None:
    if not rows:
        return
    with transaction.atomic():
        if current := lease.current(attempt):
            job, now = current
            MethodIssue.objects.bulk_create(rows)
            _wake_forecast_updates_if_behind(job, lease, rows, now)
            job.check_retry = attempt.record()
            job.save(update_fields=("check_retry",))
            return
    raise LeaseLostError


def _compute_start(elapsed: Callable[[], float]) -> float:
    started = elapsed()
    if started >= COMPUTE_START_LIMIT:
        raise ComputeBudgetError
    return started


def _compute(
    lease: Lease,
    check: MorningCheck,
    attempt: CheckAttempt,
    days: tuple[date, ...],
    elapsed: Callable[[], float],
) -> list[MethodIssue]:
    if not days:
        return []
    _compute_start(elapsed)
    prepared = prepare(
        check.site,
        check.as_of,
        check.outcomes,
        weather_ids=list(attempt.weather_ids),
        target_days=days,
    )
    started = _compute_start(elapsed)
    rows = issue.compute_rows(
        check.site,
        cast(PlantConfiguration, lease.configuration),
        prepared,
        lambda: elapsed() - started,
        label=attempt.label(lease.job.slot_at),
    )
    if all(row.status == MethodIssueStatus.METHOD_ERROR for row in rows):
        raise ComputationError
    return [
        row
        for row in rows
        if (row.status == MethodIssueStatus.ISSUED or check.ends_window)
        and check.progress.accepts(row, check.catch_up)
    ]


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
    with transaction.atomic():
        current = lease.current(attempt)
        if current is None:
            return
        job, now = current
        now = max(now, lease.started_at, attempt.started_at)
        if rows:
            MethodIssue.objects.bulk_create(rows)
            _wake_forecast_updates_if_behind(job, lease, rows, now)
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
            if not check.refused and (check.catch_up or check.ends_window)
            else set()
        )
        if following := check.following(now, gaps):
            phase, at = following
            _schedule_check(job, at, phase)
        else:
            _conclude(job, SlotStatus.SUCCEEDED, now)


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
    with transaction.atomic():
        current = lease.current()
        if current is None:
            return
        job, now = current
        progress = Progress(_held_issues(job))
        if not retry:
            missing = tuple(
                day for day in writable.days if not progress.committed(day, writable.label)
            )
            _record_missing(
                job, site, lease.configuration, status, outcomes, writable.label, missing
            )
            job.attempts -= 1
            _conclude(job, SlotStatus.FAILED, now, error)
        elif METHOD_ISSUE.exhausted(job.attempts):
            unwritten = progress.unwritten(writable.days)
            _exhaust(
                job, site, lease.configuration, unwritten, outcomes, now, status=status, error=error
            )
        else:
            if attempt is not None:
                job.check_retry = attempt.record()
            _retry_check(job, next_retry_at(now, job.attempts), error)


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
    outcomes: dict[str, str],
    label: datetime,
    unwritten: tuple[date, ...],
) -> None:
    if not unwritten:
        return
    with transaction.atomic():
        if current := lease.current():
            job, _ = current
            for day in unwritten:
                _record_missing(
                    job, site, lease.configuration, refused[day], outcomes, label, (day,)
                )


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
    removed = set(
        HostedRunWithdrawal.objects.filter(
            run_id__in=attempt.weather_ids, withdrawn_at__lte=now
        ).values_list("run_id", flat=True)
    )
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
    while True:
        try:
            _deliver_check(lease, prepared, elapsed, override=override)
            return
        except WeatherChangedError as changed:
            with transaction.atomic():
                if not (current := lease.current()):
                    return
                job, now = current
                base = (
                    CheckAttempt.from_record(job.check_retry)
                    if job.check_retry is not None
                    else _attempt(prepared.view)
                )
                job.check_retry = None
                if changed.facts is None:
                    job.attempts -= 1
                    _await_weather(job, now)
                    return
                if refreshed:
                    _retry_check(job, next_retry_at(now, job.attempts), "weather_withdrawn")
                    return
                job.save(update_fields=("check_retry",))
                changed.facts.plant = job.plant
                lease = replace(lease, job=job, facts=changed.facts)
                refreshed = True
            site = _site(job, lease.facts, lease.capacity, prepared.mode, lease.configuration)
            override = _without_withdrawn(base, site, now)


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
    errors = _access_outcomes(job)
    refused = _refused_days(lease, days)
    if refused and len(refused) == len(days):
        reason = refused[days[0]]
        _fail(lease, site, Writable(days, label), reason, errors, error=reason)
        return
    _record_refused_days(lease, site, refused, errors, label, progress.unwritten(refused))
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
            (errors or {"access": fault.code}) if isinstance(fault, OpenMeteoError) else errors,
            error=fault.code if isinstance(fault, OpenMeteoError) else "method_error",
            retry=True,
        )
        return
    attempt = override or replay or _attempt(prepared.view)
    label = attempt.label(job.slot_at)
    errors = attempt.outcomes
    try:
        catch_up = job.phase == SlotPhase.CATCH_UP
        needed = progress.needed(site, label, catch_up, days)
        if replay is None:
            as_of = attempt.snapshot_at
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
                    refused=job.key_refused,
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
                check.progress.add(rows)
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
            refused=job.key_refused,
            days=days,
        )
        _check(lease, check, attempt, check.ready(needed), elapsed)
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
) -> None:
    site = check.site
    today = slot_day(site.slot, site.plant.timezone)
    ahead = tuple(day for day in horizons(site.slot, site.plant.timezone) if day in ready)
    earlier = _compute(lease, check, attempt, ahead, elapsed)
    _store(lease, earlier, attempt)
    rows = _compute(lease, check, attempt, (today,) if today in ready else (), elapsed)
    check.progress.add([*earlier, *rows])
    _finish(lease, check, rows, meter_day_complete(site), attempt)


def _prepare_check(
    job: MethodSlotJob,
    elapsed: Callable[[], float],
    wait_budget: timedelta,
    wait: Callable[[float], None],
) -> Preparation | OpportunityBusy | Repeek:
    region = job.plant.region
    now = timezone.now()
    start = update_start(region)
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
        latest_capacity(job.plant_id, as_of=job.slot_at),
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


@transaction.atomic
def _yield_busy(job_id: int, retry_at: datetime) -> None:
    job = MethodSlotJob.objects.select_for_update().filter(pk=job_id, status__in=WAITING).first()
    if job and job.available_at < retry_at:
        job.available_at = retry_at
        job.save(update_fields=("available_at",))


def _shadow_days(slot_at: datetime, zone: str) -> tuple[date, ...]:
    return (slot_day(slot_at, zone), *horizons(slot_at, zone))


def _shadow_committed_days(job: MethodSlotJob) -> set[date]:
    return set(
        MethodIssue.objects.filter(
            plant_id=job.plant_id,
            reference_at=job.slot_at,
            slot_at=job.slot_at,
            origin=MethodIssueOrigin.SHADOW,
        ).values_list("target_date", flat=True)
    )


def _prune_withdrawn_ids(
    weather_ids: list[int] | tuple[int, ...], now: datetime
) -> tuple[int, ...]:
    removed = set(
        HostedRunWithdrawal.objects.filter(
            run_id__in=weather_ids, withdrawn_at__lte=now
        ).values_list("run_id", flat=True)
    )
    return tuple(pk for pk in weather_ids if pk not in removed)


def _claim_shadow(scope: Scope) -> Lease | None:
    with transaction.atomic():
        job = scope.lock()
        now = timezone.now()
        if (
            job is None
            or job.phase != SlotPhase.SHADOW
            or job.status not in (*WAITING, SlotStatus.RUNNING)
            or job.available_at > now
            or held(job, SlotStatus.RUNNING, now)
        ):
            return None
        region = job.plant.region
        internal = region.tenant.is_internal
        if (
            region.status == RegionStatus.PENDING
            or (
                region.status == RegionStatus.APPROVED
                and region.approved_revision != region.revision
            )
            or (
                job.status in WAITING
                and region.status != RegionStatus.SUSPENDED
                and not qualified_zone(region.timezone)
            )
        ):
            _end(job, SlotStatus.STALE, now, "region_changed")
            return None
        start = update_start(region)
        if start is None:
            return None
        if not is_shadow_slot(job.slot_at):
            _end(job, SlotStatus.STALE, now, "schedule_changed")
            return None
        if morning_day_over(job.slot_at, region.timezone, now):
            _end(job, SlotStatus.STALE, now, "superseded")
            return None
        if start > job.slot_at:
            _end(job, SlotStatus.STALE, now, "region_changed")
            return None
        configuration = _configuration(job)
        if configuration is not None and configuration.region_revision != region.revision:
            _end(job, SlotStatus.STALE, now, "region_changed")
            return None
        if (
            update_windows(now, LEASE)
            or live_work_open(now)
            or MethodSlotJob.objects.filter(
                holding(SlotStatus.RUNNING, now), phase=SlotPhase.SHADOW
            )
            .exclude(pk=job.pk)
            .exists()
        ):
            return None
        if (
            internal
            and MethodSlotJob.objects.filter(
                available_slots(now),
                issuable(),
                phase=SlotPhase.SHADOW,
                plant__region__tenant__is_internal=False,
            ).exists()
        ):
            return None
        facts = latest_site_facts(job.plant_id, region, as_of=job.slot_at, withdrawal_as_of=now)
        if facts is None:
            if (
                site_epoch_facts_queryset()
                .filter(plant_id=job.plant_id, recorded_at__lte=job.slot_at)
                .exists()
            ):
                _end(job, SlotStatus.STALE, now, "waiting_for_weather")
            elif PlantMethodFacts.objects.filter(
                plant_id=job.plant_id, recorded_at__lte=job.slot_at
            ).exists():
                _end(job, SlotStatus.STALE, now, "region_changed")
            return None
        if job.check_retry and _withdrawn(job.check_retry["weather_ids"], now):
            job.check_retry = {
                **job.check_retry,
                "weather_ids": list(_prune_withdrawn_ids(job.check_retry["weather_ids"], now)),
            }
            job.save(update_fields=("check_retry",))
        capacity = latest_capacity(job.plant_id, as_of=job.slot_at)
        if capacity is None:
            _end(job, SlotStatus.FAILED, now, MethodIssueStatus.FACTS_INCOMPLETE)
            return None
        facts.plant = job.plant
        if METHOD_ISSUE.exhausted(job.attempts):
            site = _site(job, facts, capacity, Mode.PAID, configuration)
            committed = _shadow_committed_days(job)
            unwritten = tuple(
                day for day in _shadow_days(job.slot_at, region.timezone) if day not in committed
            )
            if unwritten:
                MethodIssue.objects.bulk_create(
                    issue.failure_rows(
                        site,
                        configuration,
                        MethodIssueStatus.ATTEMPTS_EXHAUSTED,
                        {},
                        days=unwritten,
                        label=job.slot_at,
                        origin=MethodIssueOrigin.SHADOW,
                    )
                )
            _end(job, SlotStatus.FAILED, now, "attempts_exhausted")
            return None
        job.started_check_at = job.slot_at
        token = take(job, SlotStatus.RUNNING, now, LEASE)
        job.save(
            update_fields=(
                "status",
                "attempts",
                "lease_token",
                "lease_expires_at",
                "started_check_at",
            )
        )
        advance_turn(
            band("shadow_method", internal),
            workspace_id=region.tenant_id,
            item_id=job.plant_id,
            is_internal=internal,
            now=now,
        )
        return Lease(
            scope,
            job,
            facts,
            capacity,
            configuration,
            token,
            region.revision,
            now,
            job.slot_at,
        )


def _has_newer_run(
    site: WeatherSite,
    index: CoverageIndex,
    slot_at: datetime,
    day_reference: datetime,
    day: date,
    previous: MethodIssue,
) -> bool:
    prev_runs = previous.inputs.get("target_runs", {})
    daylight = daylight_starts(site.plant.site, hours_on(day, site.plant.timezone))
    for member in Member:
        selected = next(
            index.complete(member, target_candidates(member, slot_at, day).ordered, daylight),
            None,
        )
        if selected is None:
            continue
        prev_entry = prev_runs.get(member.value)
        prev_init = (
            datetime.fromisoformat(prev_entry["initialised_at"])
            if isinstance(prev_entry, dict) and isinstance(prev_entry.get("initialised_at"), str)
            else gate_run(member, day_reference)
        )
        if selected.first_hour > prev_init:
            return True
    return False


def _compute_shadow(
    lease: Lease,
    site: WeatherSite,
    attempt: CheckAttempt,
    days: tuple[date, ...],
    prev_by_day: dict[date, MethodIssue],
    elapsed: Callable[[], float],
) -> list[MethodIssue]:
    if not days:
        return []
    _compute_start(elapsed)
    prepared = prepare(
        site,
        attempt.snapshot_at,
        {},
        weather_ids=list(attempt.weather_ids),
        target_days=days,
    )
    started = _compute_start(elapsed)
    rows = issue.compute_rows(
        site,
        cast(PlantConfiguration, lease.configuration),
        prepared,
        lambda: elapsed() - started,
        label=lease.job.slot_at,
        origin=MethodIssueOrigin.SHADOW,
    )
    if all(row.status == MethodIssueStatus.METHOD_ERROR for row in rows):
        raise ComputationError
    for row in rows:
        row.diagnostics["previous_issue_id"] = prev_by_day[row.target_date].pk
    return rows


def _finish_shadow(
    lease: Lease,
    rows: list[MethodIssue],
    attempt: CheckAttempt,
    status: SlotStatus,
    *,
    error: str = "",
) -> None:
    with transaction.atomic():
        current = lease.current(attempt)
        if current is None:
            return
        job, now = current
        if rows:
            MethodIssue.objects.bulk_create(rows)
        job.attempts -= 1
        _end(job, status, now, error)


def _fail_shadow(
    lease: Lease,
    site: WeatherSite | None,
    days: tuple[date, ...],
    status: MethodIssueStatus,
    *,
    error: str,
    retry: bool = False,
    attempt: CheckAttempt | None = None,
) -> None:
    with transaction.atomic():
        current = lease.current()
        if current is None:
            return
        job, now = current
        committed = _shadow_committed_days(job)
        unwritten = tuple(day for day in days if day not in committed)
        if not retry or METHOD_ISSUE.exhausted(job.attempts):
            if site is not None and unwritten:
                MethodIssue.objects.bulk_create(
                    issue.failure_rows(
                        site,
                        lease.configuration,
                        status,
                        {},
                        days=unwritten,
                        label=job.slot_at,
                        origin=MethodIssueOrigin.SHADOW,
                    )
                )
            if not retry:
                job.attempts -= 1
            _end(job, SlotStatus.FAILED, now, error)
        else:
            if attempt is not None:
                job.check_retry = attempt.record()
            _retry_check(job, next_retry_at(now, job.attempts), error)


def _deliver_shadow_attempt(
    lease: Lease, mode: Mode, attempt: CheckAttempt, elapsed: Callable[[], float]
) -> None:
    job = lease.job
    site = _site(job, lease.facts, lease.capacity, mode, lease.configuration)
    zone = site.plant.timezone
    today = slot_day(job.slot_at, zone)
    ahead = horizons(job.slot_at, zone)
    all_days = (today, *ahead)
    committed = _shadow_committed_days(job)
    refused = _refused_days(lease, all_days)
    remaining = tuple(day for day in all_days if day not in committed and day not in refused)
    if not remaining:
        _finish_shadow(lease, [], attempt, SlotStatus.SUCCEEDED)
        return
    day_reference = morning_of(job.slot_at)
    prev_by_day = {
        row.target_date: row
        for row in MethodIssue.objects.filter(
            Q(origin=MethodIssueOrigin.LIVE)
            | Q(origin=MethodIssueOrigin.SHADOW, reference_at__gt=day_reference),
            plant_id=job.plant_id,
            status=MethodIssueStatus.ISSUED,
            mode=site.mode.value,
            reference_at__gte=day_reference,
            slot_at__lt=job.slot_at,
            target_date__in=all_days,
        )
        .only("pk", "target_date", "inputs")
        .order_by("target_date", "-slot_at", "-issued_at", "-pk")
        .distinct("target_date")
    }
    if not prev_by_day:
        _finish_shadow(lease, [], attempt, SlotStatus.NO_NEW_RUN, error="no_baseline")
        return
    snapshot = tuple(
        map(summary, summaries(HostedRun.objects.filter(pk__in=attempt.weather_ids).order_by("pk")))
    )
    index = CoverageIndex(snapshot)
    eligible_days = tuple(
        day
        for day in remaining
        if day in prev_by_day
        and _has_newer_run(site, index, job.slot_at, day_reference, day, prev_by_day[day])
    )
    if not eligible_days:
        if not committed:
            _finish_shadow(lease, [], attempt, SlotStatus.NO_NEW_RUN)
        else:
            _finish_shadow(lease, [], attempt, SlotStatus.SUCCEEDED)
        return
    try:
        if (
            refusals := history_refusal(
                site,
                eligible_days,
                issue.HISTORY_THRESHOLDS,
                as_of=attempt.snapshot_at,
                weather_ids=list(attempt.weather_ids),
            )
        ) is not None:
            rows = issue.history_refusal_rows(
                site,
                lease.configuration,
                refusals,
                {},
                label=job.slot_at,
                origin=MethodIssueOrigin.SHADOW,
            )
            _finish_shadow(lease, rows, attempt, SlotStatus.SUCCEEDED)
            return
        ahead_days = tuple(day for day in ahead if day in eligible_days)
        today_days = (today,) if today in eligible_days else ()
        ahead_rows = _compute_shadow(lease, site, attempt, ahead_days, prev_by_day, elapsed)
        if today_days:
            _store(lease, ahead_rows, attempt)
            final_rows = _compute_shadow(lease, site, attempt, today_days, prev_by_day, elapsed)
        else:
            final_rows = ahead_rows
        _finish_shadow(lease, final_rows, attempt, SlotStatus.SUCCEEDED)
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
        _fail_shadow(lease, site, eligible_days, status, error=code, retry=True, attempt=attempt)


def _deliver_shadow(lease: Lease, elapsed: Callable[[], float]) -> None:
    try:
        mode = morning_opportunities.configured_access().mode
    except OpenMeteoError as error:
        _fail_shadow(
            lease, None, (), MethodIssueStatus.ATTEMPTS_EXHAUSTED, error=error.code, retry=True
        )
        return
    job = lease.job
    site = _site(job, lease.facts, lease.capacity, mode, lease.configuration)
    days = _shadow_days(job.slot_at, site.plant.timezone)
    if reason := _refused_days(lease, days).get(days[0]):
        _fail_shadow(lease, site, days, reason, error=reason)
        return
    if job.check_retry is not None:
        attempt = CheckAttempt.from_record(job.check_retry)
    else:
        snapshot = visible_weather_snapshot(
            site, as_of=job.slot_at, withdrawal_as_of=lease.started_at
        )
        attempt = CheckAttempt(
            job.slot_at,
            lease.started_at,
            job.slot_at,
            tuple(row.id for row in snapshot),
            (),
            {},
        )
    refreshed = False
    while True:
        try:
            _deliver_shadow_attempt(lease, mode, attempt, elapsed)
            return
        except WeatherChangedError as changed:
            with transaction.atomic():
                if not (current := lease.current()):
                    return
                job, now = current
                job.check_retry = None
                if changed.facts is None:
                    job.attempts -= 1
                    _end(job, SlotStatus.STALE, now, "waiting_for_weather")
                    return
                if refreshed:
                    _retry_check(job, next_retry_at(now, job.attempts), "weather_withdrawn")
                    return
                job.save(update_fields=("check_retry",))
                changed.facts.plant = job.plant
                lease = replace(lease, job=job, facts=changed.facts)
                refreshed = True
            attempt = replace(attempt, weather_ids=_prune_withdrawn_ids(attempt.weather_ids, now))


def _keep_forecast_beside(lease: Lease, elapsed: Callable[[], float]) -> None:
    """Tried once a day: a failure costs one compared day, never the run after it."""
    job = lease.job
    if job.attempts > 1:
        return
    try:
        beside = forecast_beside(job.plant, morning_of(job.slot_at), elapsed)
        if beside is None:
            return
        with transaction.atomic():
            if not lease.current():
                raise LeaseLostError
            beside.save()
            leave_usual_version(beside)
    except Exception as error:
        log_failure(logger, "forecast_beside_failed", error, plant_id=job.plant_id)


def _deliver_shadow_job(scope: Scope, elapsed: Callable[[], float]) -> None:
    lease = claim_unless_contended("method", scope.job_id, partial(_claim_shadow, scope))
    if lease:
        _keep_forecast_beside(lease, elapsed)
        _deliver_shadow(lease, elapsed)


def deliver_method_issue(
    job_id: int,
    *,
    monotonic: Callable[[], float] = time.monotonic,
    wait_budget: timedelta = timedelta(),
    wait: Callable[[float], None] = time.sleep,
) -> None:
    started = monotonic()

    def elapsed() -> float:
        return monotonic() - started

    for attempt in range(2):
        if attempt and elapsed() >= LAST_REQUEST_START:
            return
        job = (
            MethodSlotJob.objects.select_related("plant__region__tenant").filter(pk=job_id).first()
        )
        now = timezone.now()
        if (
            job is None
            or not issue.VERSIONS
            or job.status not in (*WAITING, SlotStatus.RUNNING)
            or job.available_at > now
            or held(job, SlotStatus.RUNNING, now)
        ):
            return
        region = job.plant.region
        scope = Scope(job_id, job.plant_id, region.pk, region.tenant_id)
        if job.phase == SlotPhase.SHADOW:
            _deliver_shadow_job(scope, elapsed)
            return
        prepared = _prepare_check(job, elapsed, wait_budget, wait)
        if isinstance(prepared, OpportunityBusy):
            _yield_busy(job_id, prepared.retry_at)
            return
        if isinstance(prepared, Repeek):
            continue
        lease = claim_unless_contended("method", job_id, partial(_claim, scope, prepared))
        if isinstance(lease, Repeek):
            continue
        if lease:
            _deliver(lease, prepared, elapsed)
        return
