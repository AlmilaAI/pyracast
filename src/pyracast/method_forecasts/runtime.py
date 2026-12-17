import logging
import time
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import date, datetime
from functools import partial
from typing import TypedDict, cast
from uuid import UUID

from django.db import transaction
from django.db.models import Exists, Subquery
from django.utils import timezone

from pyracast.accounts.fairness import advance_turn, band
from pyracast.accounts.models import Tenant
from pyracast.background.claims import claim_unless_contended
from pyracast.background.deadlines import LEASE
from pyracast.background.failures import log_failure
from pyracast.background.lease import held, owns, release, take
from pyracast.background.retry_policy import METHOD_ISSUE
from pyracast.forecast_method.contract import Member, PlantFacts
from pyracast.forecasts.timing import update_start
from pyracast.hosted_weather.capacity import provider_denial
from pyracast.hosted_weather.models import HostedRunWithdrawal
from pyracast.openmeteo.access import Mode, configured_access
from pyracast.openmeteo.client import OpenMeteoError
from pyracast.plants.capacity import capacity_rows, latest_capacity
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
from pyracast.provider_retry import next_retry_at
from pyracast.regions.models import Region, RegionStatus
from pyracast.update_clock import (
    catch_up_checks,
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
    due_check,
    late_claim_at,
    meter_day_complete,
    next_catch_up,
    next_check,
)
from .fetching import (
    COMPUTE_START_LIMIT,
    KEY_REFUSED,
    Fetches,
    LeaseLostError,
    RunCheck,
    RunOutcome,
    RunRecord,
)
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
from .slots import WAITING, due_slot_jobs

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
) -> MethodIssueStatus | None:
    if configuration is None:
        return MethodIssueStatus.NO_CONFIGURATION
    if capacity is None:
        return MethodIssueStatus.FACTS_INCOMPLETE
    if (
        reason := layout_refusal(capacity_rows(capacity), configuration.measurement_basis)
    ) is not None:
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
            verified = jobs.annotate(
                current_facts_id=Subquery(current_facts.values("pk")[:1]),
                withdrawn=Exists(
                    HostedRunWithdrawal.objects.filter(
                        run_id__in=attempt.weather_ids, withdrawn_at__lte=now
                    )
                ),
            ).get(pk=self.job_id)
            if owns(verified, lease.token, SlotStatus.RUNNING, now) and (
                verified.withdrawn or verified.current_facts_id != lease.facts.pk
            ):
                raise WeatherChangedError(current_facts.first())
            verified.plant = plant
            return verified
        job = jobs.get(pk=self.job_id)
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

    def deadline(self) -> datetime | None:
        current = self.current()
        return current[0].lease_expires_at if current else None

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


def _select_check(job: MethodSlotJob, now: datetime) -> tuple[datetime, bool] | None:
    if job.check_retry is not None:
        return datetime.fromisoformat(job.check_retry["check_at"]), False
    started = job.started_check_at
    phase = SlotPhase(job.phase)
    due = due_check(job.slot_at, phase, now)
    fresh = job.status != SlotStatus.RUNNING
    if due is not None:
        if fresh and not job.key_refused and (started is None or due > started):
            return due, not job.plant.region.tenant.is_internal
        if job.key_refused or (fresh and job.last_error and due == started):
            return due, False
    catch_up = catch_up_checks(job.slot_at)
    checks = window_checks(job.slot_at) if phase == SlotPhase.WINDOW else catch_up
    if (future := next_check(checks, now)) is not None:
        _schedule_check(job, future, phase)
        return None
    if phase == SlotPhase.WINDOW and now < catch_up[0]:
        return checks[-1], False
    if (following := next_catch_up(job.slot_at, now, started)) is not None:
        _schedule_check(job, following, phase)
        return None
    return catch_up[-1], False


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
        _end(job, SlotStatus.FAILED, now, error)
    else:
        _schedule_check(job, following, SlotPhase.CATCH_UP)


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
        internal = region.tenant.is_internal
        if (
            internal
            and due_slot_jobs(now).filter(plant__region__tenant__is_internal=False).exists()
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
        configuration = (
            PlantConfiguration.objects.filter(plant_id=job.plant_id, created_at__lte=job.slot_at)
            .order_by("-revision")
            .first()
        )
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
        if (check := _select_check(job, now)) is None:
            return None
        check_at, paid_check = check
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
            )
        )
        advance_turn(
            band("method", internal),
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
            check_at,
            paid_check,
        )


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
        if current := lease.current(attempt):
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


def _deliver(lease: Lease, elapsed: Callable[[], float]) -> None:
    refreshed = False
    while True:
        try:
            _deliver_check(lease, elapsed)
            return
        except WeatherChangedError as changed:
            with transaction.atomic():
                if not (current := lease.current()):
                    return
                job, now = current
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
                lease = replace(lease, job=job, facts=changed.facts, paid_check=False)
                refreshed = True


def _deliver_check(lease: Lease, elapsed: Callable[[], float]) -> None:
    job = lease.job
    progress = Progress(_held_issues(job))
    site = _site(job, lease.facts, lease.capacity, Mode.PAID, lease.configuration)
    days = checked_days(site, lease.configuration, late_claim_at(job.slot_at, lease.started_at))
    replay = None if job.check_retry is None else CheckAttempt.from_record(job.check_retry)
    label = (
        check_label(job.slot_at, lease.check_at, lease.started_at, lease.started_at)
        if replay is None
        else replay.label(job.slot_at)
    )
    errors = _access_outcomes(job)
    refused = refusal(lease.configuration, lease.capacity, lease.facts, job.plant.region)
    if refused is not None:
        _fail(lease, site, Writable(days, label), refused, errors, error=refused)
        return
    try:
        access = configured_access()
    except OpenMeteoError as error:
        _fail(
            lease,
            site,
            Writable(days, label),
            MethodIssueStatus.ATTEMPTS_EXHAUSTED,
            errors or {"access": error.code},
            error=error.code,
            retry=True,
        )
        return
    site = _site(job, lease.facts, lease.capacity, access.mode, lease.configuration)
    fetches = Fetches(
        access,
        site,
        lease.check_at,
        elapsed,
        lease_deadline=lease.deadline,
        clock=timezone.now,
        wait=time.sleep,
        refuse_key=partial(_remember, lease),
        block_requests=partial(_remember, lease),
        key_refused=job.key_refused,
        blocked=(
            job.requests_blocked_until is not None and lease.started_at < job.requests_blocked_until
        ),
        paid_check=lease.paid_check,
        outcomes=errors,
    )
    attempt = replay
    try:
        catch_up = job.phase == SlotPhase.CATCH_UP
        needed = progress.needed(site, label, catch_up, days)
        if replay is None and needed:
            as_of = max(timezone.now(), lease.started_at)
            if (
                refusals := history_refusal(
                    site, tuple(needed), issue.HISTORY_THRESHOLDS, as_of=as_of
                )
            ) is not None:
                attempt = CheckAttempt(lease.check_at, lease.started_at, as_of, (), (), errors)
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
        attempt = attempt or _observe(lease, fetches, needed)
        check = MorningCheck(
            site,
            lease.check_at,
            attempt.snapshot_at,
            progress,
            attempt.runs,
            attempt.outcomes,
            catch_up=catch_up,
            refused=fetches.key_refused,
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
            Writable(days, label if attempt is None else attempt.label(job.slot_at)),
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
    runs = fetches.run(needed)
    snapshot_at = max(timezone.now(), lease.started_at)
    snapshot = visible_weather_snapshot(fetches.site, as_of=snapshot_at)
    weather_ids = tuple(row.id for row in snapshot)
    runs = fetches.align(runs, snapshot, snapshot_at)
    if not lease.paid_check:
        runs = _remember_misses(lease.job, runs)
    return CheckAttempt(
        lease.check_at, lease.started_at, snapshot_at, weather_ids, runs, fetches.outcomes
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
