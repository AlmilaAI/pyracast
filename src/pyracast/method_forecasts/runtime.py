import logging
import time
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import date, datetime
from functools import partial
from typing import TypedDict, cast
from uuid import UUID

from django.db import transaction
from django.utils import timezone

from pyracast.accounts.models import Tenant
from pyracast.background.claims import claim_unless_contended
from pyracast.background.deadlines import LEASE
from pyracast.background.failures import log_failure
from pyracast.background.lease import held, owns, release, take
from pyracast.background.retry_policy import METHOD_ISSUE
from pyracast.forecast_method.contract import Member, PlantFacts, Site
from pyracast.forecasts.timing import update_start
from pyracast.openmeteo.access import Mode, configured_access
from pyracast.openmeteo.client import OpenMeteoError
from pyracast.plants.capacity import latest_capacity
from pyracast.plants.models import (
    MethodIssue,
    MethodIssueOrigin,
    MethodIssueStatus,
    MountingType,
    Plant,
    PlantCapacity,
    PlantConfiguration,
    PlantMethodFacts,
)
from pyracast.provider_retry import next_retry_at
from pyracast.regions.models import Region, RegionStatus
from pyracast.update_clock import (
    catch_up_checks,
    check_deadline,
    is_morning,
    qualified_zone,
    window_checks,
)

from . import issue
from .assemble import horizons, morning_day_over, slot_day
from .checking import (
    MorningCheck,
    Progress,
    check_label,
    checked_days,
    meter_day_complete,
    next_check,
)
from .fetching import COMPUTE_START_LIMIT, KEY_REFUSED, Fetches, RunCheck, RunOutcome, RunRecord
from .inputs import WeatherSite, dated_facts, prepare, recorded_in_cell
from .models import MethodCheck, MethodSlotJob, SlotPhase, SlotStatus
from .slots import WAITING

logger = logging.getLogger(__name__)


def lock_plant_for_forecast(
    tenant_id: int, region_id: int, plant_id: int, *, nowait: bool = False
) -> Plant | None:
    Tenant.objects.select_for_update(nowait=nowait).get(pk=tenant_id)
    region = Region.objects.active().select_for_update(nowait=nowait).filter(pk=region_id).first()
    if region is None:
        return None
    plant = Plant.objects.select_for_update(nowait=nowait).get(pk=plant_id, region=region)
    plant.region = region
    return plant


def plant_facts(region: Region, facts: PlantMethodFacts, capacity: PlantCapacity) -> PlantFacts:
    return PlantFacts(
        Site(region.latitude, region.longitude, facts.altitude_m),
        region.timezone,
        dated_facts(capacity),
    )


def refusal(
    configuration: PlantConfiguration | None,
    capacity: PlantCapacity | None,
    facts: PlantMethodFacts,
    region: Region,
) -> MethodIssueStatus | None:
    if configuration is None:
        return MethodIssueStatus.NO_CONFIGURATION
    if configuration.mounting_type != MountingType.TRACKING:
        return MethodIssueStatus.UNSUPPORTED_MOUNTING
    if capacity is None or not recorded_in_cell(facts, region.latitude, region.longitude):
        return MethodIssueStatus.FACTS_INCOMPLETE
    return None


@dataclass(frozen=True)
class Scope:
    job_id: int
    plant_id: int
    region_id: int
    tenant_id: int

    def lock(self) -> MethodSlotJob | None:
        plant = lock_plant_for_forecast(self.tenant_id, self.region_id, self.plant_id)
        if plant is None:
            return None
        job = MethodSlotJob.objects.select_for_update().get(pk=self.job_id)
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
    paid_check: bool
    recovery: bool

    def current(self) -> tuple[MethodSlotJob, datetime] | None:
        job = self.scope.lock()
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
    runs: list[RunRecord]
    outcomes: dict[str, str]


@dataclass(frozen=True)
class CheckAttempt:
    check_at: datetime
    started_at: datetime
    runs: tuple[RunCheck, ...]
    outcomes: dict[str, str]

    def record(self) -> CheckAttemptRecord:
        return {
            "check_at": self.check_at.isoformat(),
            "started_at": self.started_at.isoformat(),
            "runs": [run.record() for run in self.runs],
            "outcomes": self.outcomes,
        }

    @classmethod
    def from_record(cls, record: CheckAttemptRecord) -> CheckAttempt:
        return cls(
            datetime.fromisoformat(record["check_at"]),
            datetime.fromisoformat(record["started_at"]),
            tuple(map(RunCheck.from_record, record["runs"])),
            record["outcomes"],
        )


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
        )
    )


def _retry_check(job: MethodSlotJob, at: datetime, error: str) -> None:
    _wait_until(job, at, error=error)


def _schedule_check(job: MethodSlotJob, at: datetime, phase: SlotPhase) -> None:
    job.phase = phase
    _wait_until(job, at, error="")


def _select_check(job: MethodSlotJob, now: datetime) -> tuple[datetime, bool] | None:
    if job.check_retry is not None:
        return datetime.fromisoformat(job.check_retry["check_at"]), False
    phase = SlotPhase(job.phase)
    checks = (
        window_checks(job.slot_at) if phase == SlotPhase.WINDOW else catch_up_checks(job.slot_at)
    )
    past = max((at for at in checks if at <= now), default=None)
    future = next_check(checks, now)
    interrupted = job.status == SlotStatus.RUNNING
    if past is not None and (
        job.key_refused or job.last_error or METHOD_ISSUE.exhausted(job.attempts)
    ):
        return past, False
    if (
        past is not None
        and past >= job.available_at
        and not interrupted
        and now < check_deadline(job.slot_at, past)
    ):
        return past, True
    if future is not None:
        _schedule_check(job, future, phase)
    elif phase == SlotPhase.WINDOW:
        return checks[-1], False
    else:
        _end(job, SlotStatus.SUCCEEDED, now)
    return None


def _claim(scope: Scope) -> Lease | None:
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
        configuration = (
            PlantConfiguration.objects.filter(plant_id=job.plant_id, created_at__lte=job.slot_at)
            .order_by("-revision")
            .first()
        )
        if configuration is not None and configuration.region_revision != region.revision:
            _end(job, SlotStatus.STALE, now, "region_changed")
            return None
        facts = (
            PlantMethodFacts.objects.filter(plant_id=job.plant_id, recorded_at__lte=job.slot_at)
            .order_by("-revision")
            .first()
        )
        if facts is None or (check := _select_check(job, now)) is None:
            return None
        capacity = latest_capacity(job.plant_id, as_of=job.slot_at)
        if capacity is None:
            _end(job, SlotStatus.FAILED, now, MethodIssueStatus.FACTS_INCOMPLETE)
            return None
        facts.plant = job.plant
        recovery = METHOD_ISSUE.exhausted(job.attempts)
        token = take(job, SlotStatus.RUNNING, now, LEASE)
        if recovery:
            job.attempts -= 1
        job.save(update_fields=("status", "attempts", "lease_token", "lease_expires_at"))
        return Lease(
            scope,
            job,
            facts,
            capacity,
            configuration,
            token,
            region.revision,
            now,
            *check,
            recovery,
        )


class LeaseLostError(Exception):
    pass


class ComputationError(Exception):
    pass


class ComputeBudgetError(Exception):
    pass


def _remember(lease: Lease, blocked_until: datetime | None = None) -> None:
    with transaction.atomic():
        if current := lease.current():
            job, _ = current
            if blocked_until is None:
                job.key_refused = True
                job.save(update_fields=("key_refused",))
            else:
                previous = job.requests_blocked_until
                job.requests_blocked_until = (
                    blocked_until if previous is None else max(previous, blocked_until)
                )
                job.save(update_fields=("requests_blocked_until",))
            return
    raise LeaseLostError


def _held_issues(job: MethodSlotJob) -> list[MethodIssue]:
    return list(
        MethodIssue.objects.filter(
            plant_id=job.plant_id, reference_at=job.slot_at, origin=MethodIssueOrigin.LIVE
        )
        .only("target_date", "slot_at", "status", "inputs", "version")
        .order_by("slot_at", "target_date", "version")
    )


def _store(lease: Lease, rows: list[MethodIssue], attempt: CheckAttempt) -> None:
    if not rows:
        return
    with transaction.atomic():
        if current := lease.current():
            job, _ = current
            MethodIssue.objects.bulk_create(rows)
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
    days: tuple[date, ...],
    elapsed: Callable[[], float],
) -> list[MethodIssue]:
    if not days:
        return []
    _compute_start(elapsed)
    prepared = prepare(check.site, check.as_of, check.outcomes, target_days=days)
    started = _compute_start(elapsed)
    rows = issue.compute_rows(
        check.site,
        cast(PlantConfiguration, lease.configuration),
        prepared,
        lambda: elapsed() - started,
        label=check_label(lease.job.slot_at, lease.check_at),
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
    started_at: datetime,
) -> None:
    with transaction.atomic():
        current = lease.current()
        if current is None:
            return
        job, now = current
        now = max(now, lease.started_at, started_at)
        if rows:
            MethodIssue.objects.bulk_create(rows)
        if not MethodCheck.objects.filter(job=job, check_at=lease.check_at).exists():
            committed = _committed_issues(
                job, lease.check_at, check_label(job.slot_at, lease.check_at)
            )
            MethodCheck.objects.create(
                job=job,
                check_at=lease.check_at,
                started_at=started_at,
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
            _end(job, SlotStatus.SUCCEEDED, now)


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


def _fail(
    lease: Lease,
    site: WeatherSite,
    progress: Progress,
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
        if retry and not METHOD_ISSUE.exhausted(job.attempts):
            if attempt is not None:
                job.check_retry = attempt.record()
            _retry_check(job, next_retry_at(now, job.attempts), error)
            return
        label = check_label(job.slot_at, lease.check_at)
        missing = tuple(day for day in checked_days(site) if not progress.committed(day, label))
        _record_missing(job, site, lease.configuration, status, outcomes, label, missing)
        if not retry and not lease.recovery:
            job.attempts -= 1
        _end(job, SlotStatus.FAILED, now, error)


def _deliver(lease: Lease, elapsed: Callable[[], float]) -> None:
    progress = Progress(_held_issues(lease.job))
    plant = plant_facts(lease.job.plant.region, lease.facts, lease.capacity)
    site = WeatherSite(plant, lease.facts, lease.capacity, lease.job.slot_at, Mode.PAID)
    errors = {"access": KEY_REFUSED} if lease.job.key_refused else {}
    if lease.recovery:
        _fail(
            lease,
            site,
            progress,
            MethodIssueStatus.ATTEMPTS_EXHAUSTED,
            errors,
            error="attempts_exhausted",
        )
        return
    refused = refusal(lease.configuration, lease.capacity, lease.facts, lease.job.plant.region)
    if refused is not None:
        _fail(lease, site, progress, refused, errors, error=refused)
        return
    try:
        access = configured_access()
    except OpenMeteoError as error:
        _fail(
            lease,
            site,
            progress,
            MethodIssueStatus.ATTEMPTS_EXHAUSTED,
            {"access": error.code},
            error=error.code,
            retry=True,
        )
        return
    site = WeatherSite(plant, lease.facts, lease.capacity, lease.job.slot_at, access.mode)
    fetches = Fetches(
        access,
        site,
        lease.check_at,
        elapsed,
        refuse_key=partial(_remember, lease),
        block_requests=partial(_remember, lease),
        key_refused=lease.job.key_refused,
        blocked=(
            lease.job.requests_blocked_until is not None
            and lease.started_at < lease.job.requests_blocked_until
        ),
        paid_check=lease.paid_check,
        outcomes=errors,
    )
    attempt = None
    try:
        catch_up = lease.job.phase == SlotPhase.CATCH_UP
        needed = progress.needed(site, check_label(lease.job.slot_at, lease.check_at), catch_up)
        attempt = _observe(lease, fetches, needed)
        check = MorningCheck(
            site,
            lease.check_at,
            timezone.now(),
            progress,
            attempt.runs,
            attempt.outcomes,
            catch_up=catch_up,
            refused=fetches.key_refused,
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
            Progress(_held_issues(lease.job)),
            status,
            fetches.outcomes if attempt is None else attempt.outcomes,
            error=code,
            retry=True,
            attempt=attempt,
        )


def _remember_misses(job: MethodSlotJob, runs: tuple[RunCheck, ...]) -> tuple[RunCheck, ...]:
    history = (
        MethodCheck.objects.filter(job=job).order_by("check_at").values_list("runs", flat=True)
    )
    previous = {
        (item["member"], item["run"], item["day"]): RunOutcome(item["outcome"])
        for records in history
        for item in records
    }
    misses = (
        RunOutcome.REFUSED,
        RunOutcome.EMPTY,
        RunOutcome.INVALID,
        RunOutcome.TRANSIENT,
        RunOutcome.BLOCKED,
    )
    remembered = []
    for run in runs:
        if run.outcome == RunOutcome.PARTIAL:
            outcome = previous.get((run.member.value, run.run.isoformat(), run.day.isoformat()))
            if outcome is not None and outcome in misses:
                run = replace(run, outcome=outcome)
            elif run.version is None:
                run = replace(run, outcome=RunOutcome.TRANSIENT)
        remembered.append(run)
    return tuple(remembered)


def _observe(lease: Lease, fetches: Fetches, needed: dict[date, set[Member]]) -> CheckAttempt:
    if lease.job.check_retry is not None:
        return CheckAttempt.from_record(lease.job.check_retry)
    runs = fetches.run(needed)
    if not lease.paid_check:
        runs = _remember_misses(lease.job, runs)
    return CheckAttempt(lease.check_at, lease.started_at, runs, fetches.outcomes)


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
    earlier = _compute(lease, check, ahead, elapsed)
    _store(lease, earlier, attempt)
    rows = _compute(lease, check, (today,) if today in ready else (), elapsed)
    check.progress.add([*earlier, *rows])
    _finish(lease, check, rows, meter_day_complete(site), attempt.started_at)


def deliver_method_issue(job_id: int, *, monotonic: Callable[[], float] = time.monotonic) -> None:
    started = monotonic()
    identity = (
        MethodSlotJob.objects.filter(pk=job_id)
        .values_list("plant_id", "plant__region_id", "plant__region__tenant_id")
        .first()
    )
    if identity is None or not issue.VERSIONS:
        return
    scope = Scope(job_id, *identity)
    lease = claim_unless_contended("method", job_id, partial(_claim, scope))
    if lease is not None:
        _deliver(lease, lambda: monotonic() - started)
