import time
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from functools import partial
from uuid import UUID

from django.db import transaction
from django.db.models import Max, Q
from django.utils import timezone

from pyracast.background.claims import claim_unless_contended
from pyracast.background.deadlines import LEASE
from pyracast.background.lease import held, owns, release, take
from pyracast.db import read_snapshot
from pyracast.forecast_method.contract import Member
from pyracast.hosted_weather.capacity import ACCESS_CODES
from pyracast.hosted_weather.models import (
    AttemptOutcome,
    AttemptStatus,
    IncidentKind,
    MorningOpportunity,
    WeatherIncident,
    WeatherPurchaseAttempt,
    WeatherService,
)
from pyracast.hosted_weather.models import (
    MorningOpportunityStatus as Status,
)
from pyracast.hosted_weather.roads import denied_everywhere, open_road
from pyracast.hosted_weather.selection import admissible_runs, at_point, summaries, summary
from pyracast.openmeteo.access import ROADS, Access, Mode, Road
from pyracast.openmeteo.access import configured_access as configured_access
from pyracast.openmeteo.client import Endpoint, OpenMeteoError
from pyracast.openmeteo.series import Point

from .assemble import morning_day_over
from .fetching import (
    LAST_REQUEST_START,
    SETTLED,
    Fetches,
    LeaseLostError,
    RunCheck,
    RunOutcome,
    aligned_checks,
    failure,
    morning_attempts,
    morning_days,
)
from .gate import gate_run
from .morning_schedule import (
    admitted,
    following,
    missed,
    open_check,
    refused,
    same_morning,
    settled,
)

BUSY_YIELD_DELAY = timedelta(seconds=5)


@dataclass(frozen=True)
class OpportunityBusy:
    retry_at: datetime


@dataclass(frozen=True)
class OpportunityLease:
    row: MorningOpportunity
    token: UUID | None
    paid: bool

    def deadline(self) -> datetime | None:
        row = MorningOpportunity.objects.select_for_update().get(pk=self.row.pk)
        now = timezone.now()
        if (
            self.token
            and owns(row, self.token, Status.RUNNING, now)
            and admitted(row)
            and not morning_day_over(row.reference_at, row.timezone, now)
        ):
            return row.lease_expires_at
        return None


@transaction.atomic(durable=True)
def _claim(pk: int) -> OpportunityLease | None:
    row = MorningOpportunity.objects.select_for_update().filter(pk=pk).first()
    now = timezone.now()
    if (
        row is None
        or row.status not in (Status.PENDING, Status.RUNNING)
        or row.available_at > now
        or held(row, Status.RUNNING, now)
    ):
        return None
    if row.status == Status.PENDING:
        if missed(row, now) or not admitted(row):
            row.status = Status.SUPERSEDED
            row.save(update_fields=("status",))
            return None
        row.started_at = now
        if settled(row) or refused(row):
            return OpportunityLease(row, None, False)
    paid = not row.paid_budget_spent
    row.paid_budget_spent = True
    token = take(row, Status.RUNNING, now, LEASE)
    row.save(
        update_fields=(
            "status",
            "started_at",
            "attempts",
            "paid_budget_spent",
            "lease_token",
            "lease_expires_at",
        )
    )
    return OpportunityLease(row, token, paid)


def _requirements(row: MorningOpportunity) -> tuple[RunCheck, ...]:
    return tuple(
        RunCheck(member, gate_run(member, row.reference_at), day, RunOutcome.PARTIAL, None, False)
        for member in Member
        for day in morning_days(row.reference_at, row.timezone)
    )


def _restore_misses(
    row: MorningOpportunity,
    point: Point,
    cutoff: datetime,
    checks: tuple[RunCheck, ...],
    previous: list[RunCheck],
) -> tuple[RunCheck, ...]:
    prior = {(check.member, check.run, check.day): check.outcome for check in previous}
    losses = {
        (attempt.item.model, attempt.item.first_hour): failure(AttemptOutcome(attempt.outcome))
        for attempt in morning_attempts(point, Mode(row.mode), row.reference_at)
        .filter(
            status=AttemptStatus.SETTLED,
            opportunity_at=row.check_at,
            settled_at__lte=cutoff,
            stored_run__isnull=True,
        )
        .select_related("item")
        .order_by("settled_at", "pk")
    }
    restored = []
    for check in checks:
        if check.outcome == RunOutcome.PARTIAL:
            outcome = losses.get((check.member, check.run))
            if not outcome:
                if row.key_refused:
                    outcome = RunOutcome.KEY_REFUSED
                elif row.blocked_until and row.blocked_until > cutoff:
                    outcome = RunOutcome.BLOCKED
                elif row.paid_budget_spent:
                    outcome = prior.get((check.member, check.run, check.day))
            if outcome and outcome not in SETTLED:
                check = replace(check, outcome=outcome)
        restored.append(check)
    return tuple(restored)


def _road_at(mode: Mode, cutoff: datetime) -> tuple[Road, str]:
    """The road open at the cutoff, or the first one and its denial when none was."""
    denials = []
    for road in ROADS[mode]:
        kind = (
            WeatherIncident.objects.filter(
                Q(resolved_at__isnull=True) | Q(resolved_at__gt=cutoff),
                service__mode=road,
                kind__in=ACCESS_CODES,
                opened_at__lte=cutoff,
            )
            .order_by("generation")
            .values_list("kind", flat=True)
            .first()
        )
        if not kind:
            return road, ""
        denials.append(ACCESS_CODES[IncidentKind(kind)])
    return ROADS[mode][0], denials[0]


def _feedback_at(row: MorningOpportunity, point: Point, cutoff: datetime, *, clamped: bool) -> None:
    mode = Mode(row.mode)
    slot = row.reference_at
    if clamped:
        # Current feedback may already include a refusal from the next check.
        road, denial = _road_at(mode, cutoff)
        row.key_refused = bool(denial)
        replies = WeatherPurchaseAttempt.objects.filter(
            item__mode=mode,
            weatherreceipt__service__mode=road,
            slot_at=slot,
            settled_at__lte=cutoff,
            status=AttemptStatus.SETTLED,
        )
        row.blocked_until = replies.filter(outcome=AttemptOutcome.RATE_LIMITED).aggregate(
            until=Max("retry_after_until")
        )["until"]
    else:
        road, denial = open_road(mode, Endpoint.SINGLE_RUNS), denied_everywhere(mode)
        row.key_refused = bool(denial)
        service = WeatherService.objects.get(mode=road)
        row.blocked_until = (
            service.rate_limited_until
            if service.rate_limited_until and service.rate_limited_until > cutoff
            else None
        )
    until = (
        morning_attempts(point, mode, slot)
        .filter(
            settled_at__lte=cutoff,
            retry_after_until__gt=cutoff,
            weatherreceipt__service__mode=road,
        )
        .aggregate(until=Max("retry_after_until"))["until"]
    )
    if until:
        row.blocked_until = max(row.blocked_until or until, until)
    if denial:
        row.outcomes = {**(row.outcomes or {}), "access": denial}


def _snapshot(row: MorningOpportunity, point: Point, checks: tuple[RunCheck, ...]) -> None:
    if row.started_at is None:
        raise ValueError("The opportunity has not started.")
    mode = Mode(row.mode)
    slot = row.reference_at
    now = max(timezone.now(), row.started_at)
    cutoff = now
    after = following(row)
    if after:
        cutoff = min(cutoff, after - timedelta(microseconds=1))
    row.snapshot_at = cutoff
    with read_snapshot():
        archive = at_point(admissible_runs(mode, cutoff), point).filter(
            kind__in=("single_run", "fixed_24h"), first_hour__lte=slot
        )
        snapshot = tuple(map(summary, summaries(archive.order_by("pk"))))
        row.weather_ids = [item.id for item in snapshot]
        earlier = (
            same_morning(row)
            .filter(status=Status.SEALED, check_at__lt=row.check_at)
            .order_by("check_at")
        )
        previous = [
            RunCheck.from_record(record)
            for runs in earlier.values_list("runs", flat=True)
            for record in runs or ()
        ]
        if cutoff < now and checks:
            late = {
                (model, run)
                for model, run in morning_attempts(point, mode, slot)
                .filter(opportunity_at=row.check_at, settled_at__gt=cutoff)
                .values_list("item__model", "item__first_hour")
            }
            for model, run in late:
                if row.outcomes:
                    row.outcomes.pop(f"{model}/{run.isoformat()}", None)
            if row.outcomes:
                row.outcomes.pop("access", None)
            checks = tuple(
                replace(check, outcome=RunOutcome.PARTIAL)
                if (check.member, check.run) in late
                or check.outcome in (RunOutcome.KEY_REFUSED, RunOutcome.BLOCKED)
                else check
                for check in checks
            )
        if not checks or cutoff < now:
            _feedback_at(row, point, cutoff, clamped=cutoff < now)
            checks = _restore_misses(row, point, cutoff, checks or _requirements(row), previous)
        aligned = aligned_checks(point, mode, row.timezone, checks, snapshot, cutoff)
    gaps = {
        (check.member, check.run, check.day)
        for check in previous
        if check.outcome == RunOutcome.PERMANENT_GAP
    }
    records = tuple(
        replace(check, outcome=RunOutcome.TRANSIENT)
        if check.outcome == RunOutcome.PARTIAL and check.version is None
        else check
        for check in aligned
    )
    row.runs = [check.record() for check in records]
    row.all_gates_settled = all(
        check.outcome in SETTLED or (check.member, check.run, check.day) in gaps
        for check in records
        if check.run == gate_run(check.member, slot)
    )


@transaction.atomic(durable=True)
def _seal(lease: OpportunityLease) -> None:
    row = lease.row
    current = MorningOpportunity.objects.select_for_update().get(pk=row.pk)
    now = timezone.now()
    if lease.token:
        if not owns(current, lease.token, Status.RUNNING, now):
            return
    elif current.status != Status.PENDING:
        return
    if row.snapshot_at is None:
        raise ValueError("The opportunity has no snapshot.")
    row.sealed_at = max(now, row.snapshot_at)
    row.status = Status.SEALED
    release(row)
    row.save()
    after = following(row)
    if (
        after
        and not row.all_gates_settled
        and "access" not in (row.outcomes or {})
        and not morning_day_over(row.reference_at, row.timezone, row.sealed_at)
        and admitted(row)
        and not refused(row)
        and not settled(row)
    ):
        open_check(row, after)


def _execute(
    pk: int,
    access: Access | None,
    elapsed: Callable[[], float],
    wait: Callable[[float], None],
    *,
    authorized: Callable[[], bool] | None = None,
) -> MorningOpportunity | None:
    lease = claim_unless_contended("collect_morning_weather", pk, partial(_claim, pk))
    if not lease:
        return None
    row = lease.row
    point = Point(float(row.latitude), float(row.longitude))
    row.outcomes = {}
    checks: tuple[RunCheck, ...] = ()
    if lease.paid:
        try:
            access = access or configured_access()
            if access.mode != row.mode:
                raise OpenMeteoError("paid_mode_required", retryable=False)
        except OpenMeteoError as error:
            row.outcomes = {"access": error.code}
        else:
            fetches = Fetches(
                access,
                point,
                row.timezone,
                row.reference_at,
                row.check_at,
                following(row),
                elapsed,
                lease.deadline,
                timezone.now,
                wait,
                authorized=authorized,
            )
            try:
                checks = fetches.run()
            except LeaseLostError:
                return None
            row.outcomes = fetches.outcomes
            row.key_refused = fetches.key_refused
            row.blocked_until = fetches.blocked_until
    _snapshot(row, point, checks)
    _seal(lease)
    return row if lease.paid else None


def deliver_morning_opportunity(
    opportunity_id: int,
    *,
    monotonic: Callable[[], float] = time.monotonic,
    wait: Callable[[float], None] = time.sleep,
    started: float | None = None,
) -> bool:
    """Whether this call collected the weather of the check."""
    began = monotonic() if started is None else started

    def elapsed() -> float:
        return monotonic() - began

    row = _execute(opportunity_id, None, elapsed, wait)
    if row is None or row.status != Status.SEALED:
        return row is not None
    # A reply can cross a check while the worker still has time for the next gates.
    after = following(row)
    if after and after <= timezone.now() and elapsed() < LAST_REQUEST_START:
        due = same_morning(row).filter(check_at=after, status=Status.PENDING).first()
        if due:
            _execute(due.pk, None, elapsed, wait)
    return True


def ensure_sealed_opportunity(
    key: MorningOpportunity,
    access: Access,
    elapsed: Callable[[], float],
    *,
    wait_budget: timedelta = timedelta(),
    wait: Callable[[float], None] = time.sleep,
    may_collect: bool = True,
    authorized: Callable[[], bool] | None = None,
) -> MorningOpportunity | OpportunityBusy | None:
    rows = same_morning(key).filter(check_at=key.check_at)
    row = rows.first()
    if row is None:
        if missed(key, timezone.now()):
            return None
        if not may_collect or not admitted(key):
            key.started_at = timezone.now()
            key.outcomes = {}
            _snapshot(key, Point(float(key.latitude), float(key.longitude)), ())
            return key
        open_check(key, key.check_at)
        row = rows.get()
    if may_collect and (
        row.status == Status.PENDING
        or (row.status == Status.RUNNING and not held(row, Status.RUNNING, timezone.now()))
    ):
        _execute(row.pk, access, elapsed, wait, authorized=authorized)
        row.refresh_from_db()
    remaining = wait_budget.total_seconds()
    while row.status == Status.RUNNING and remaining > 0:
        delay = min(remaining, 0.25)
        wait(delay)
        remaining -= delay
        row.refresh_from_db()
    if row.status == Status.SEALED:
        return row
    if row.status == Status.SUPERSEDED:
        return None
    retry = timezone.now() + BUSY_YIELD_DELAY
    return OpportunityBusy(min(retry, row.lease_expires_at or retry))
