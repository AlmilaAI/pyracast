import logging
import time
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from functools import partial
from typing import Any
from zoneinfo import ZoneInfo

from django.db import OperationalError, connection, transaction
from django.db.models import Case, Exists, F, Max, OuterRef, Q, QuerySet, Value, When, Window
from django.db.models.functions import RowNumber, TruncDate
from django.utils import timezone
from psycopg import sql

from pyracast.accounts.fairness import advance_turn, rotation
from pyracast.background.lease import claimable
from pyracast.plants.models import (
    ForecastUpdateLane,
    ForecastUpdateState,
    ForecastUpdateStatus,
    MethodIssue,
    MethodIssueOrigin,
    MethodIssueRefusal,
    MethodIssueStatus,
    Plant,
    eligible_update_plant,
    plant_is_update_eligible,
)

from .background_admission import CycleAdmission, ready_forecast_updates
from .forecast_update_observation import Observation, observe
from .forecast_update_runtime import exhaust
from .forecast_update_scope import (
    FORECAST_UPDATE_MAX_ATTEMPTS,
    CallKey,
    DueCall,
    PlantAssessment,
    RefusedCall,
    assess_plant_calls,
    eligible_live_issues,
    target_due_since,
)
from .runtime import lock_plant_for_forecast

logger = logging.getLogger(__name__)

FORWARD_OVERDUE_AFTER = timedelta(minutes=30)
BACKGROUND_OVERDUE_AFTER = timedelta(hours=24)
DIRTY_OVERDUE_AFTER = timedelta(minutes=30)
REOPEN_FAILED_AFTER = timedelta(hours=1)

_OPEN_STATUSES = (
    ForecastUpdateStatus.PENDING,
    ForecastUpdateStatus.RUNNING,
    ForecastUpdateStatus.RETRY,
)
_SETTLED_STATUSES = (
    ForecastUpdateStatus.REFUSED,
    ForecastUpdateStatus.FAILED,
)


# One plant's search takes about a second beside a forecast on the server's two processors, and a
# search that is cut off starts again: a tight limit keeps an outage out of the morning's email.
RECONCILE_SECONDS = 5.0
FAST_RECONCILE_SECONDS = 2.0
RECONCILE_LOCK_MILLISECONDS = 1
CALLS_PER_VISIT = 32
PLANTS_PER_CYCLE = 8
RECONCILE_SCOPE = "forecast_update_reconcile"


class _BudgetSpentError(Exception):
    pass


def _remaining(deadline: float) -> int:
    milliseconds = int((deadline - time.monotonic()) * 1000)
    if milliseconds < 1:
        raise _BudgetSpentError
    return milliseconds


@dataclass(slots=True)
class _ForwardLockBudget:
    # Both assessments share this allowance. A meter can hold the region while we hold the tenant.
    remaining_seconds: float = 0.250
    until: float | None = None

    def acquire(self, plant: Plant, deadline: float) -> Plant | None:
        self.until = min(deadline, time.monotonic() + self.remaining_seconds)
        try:
            locked = lock_plant_for_forecast(plant.region.tenant_id, plant.region_id, plant.pk)
            _remaining(self.until)
            return locked
        finally:
            self.remaining_seconds = self.until - time.monotonic()
            self.until = None


@contextmanager
def _bounded(deadline: float, locks: _ForwardLockBudget | None = None) -> Iterator[None]:
    def run(
        execute: Callable[..., Any], sql: str, params: object, many: bool, context: dict[str, Any]
    ) -> Any:
        if not sql.startswith(("ROLLBACK", "RELEASE")):
            until = locks.until if locks else None
            left = _remaining(deadline if until is None else until)
            lock_limit = RECONCILE_LOCK_MILLISECONDS if until is None else left
            execute(
                "SELECT set_config('statement_timeout', %s, true), "
                "set_config('lock_timeout', %s, true)",
                (str(left), str(lock_limit)),
                False,
                context,
            )
        return execute(sql, params, many, context)

    with transaction.atomic(), connection.execute_wrapper(run):
        yield
        _remaining(deadline)


def _reopening(now: datetime) -> Q:
    return Q(
        status=ForecastUpdateStatus.FAILED,
        lane=ForecastUpdateLane.FORWARD,
        settled_at__lte=now - REOPEN_FAILED_AFTER,
    )


def _stalled(now: datetime) -> Q:
    return claimable(ForecastUpdateStatus.RUNNING, now) | _reopening(now)


def _scoped_eligible_issues(plant: Plant, observation: Observation) -> QuerySet[Any]:
    return eligible_live_issues(plant, today=observation.today).annotate(
        call_scope=Case(
            When(
                target_date=TruncDate("reference_at", tzinfo=ZoneInfo(observation.zone)),
                then=Value("today"),
            ),
            default=Value("ahead"),
        )
    )


def _forward_keys(plant: Plant, observation: Observation) -> list[CallKey]:
    tomorrow = observation.today + timedelta(days=1)
    rows = (
        _scoped_eligible_issues(plant, observation)
        .filter(is_newest_forward=True, target_date__in=(observation.today, tomorrow))
        .order_by()
        .values_list("reference_at", "slot_at", "call_scope")
        .distinct()
    )
    return [CallKey(*key) for key in rows]


def _page(
    plant: Plant, now: datetime, progress: dict[str, Any], observation: Observation
) -> tuple[list[CallKey], list[str] | None]:
    states = ForecastUpdateState.objects.filter(plant=plant)
    if observation.dirty is None or progress.get("blocked"):
        stalled_keys = (
            states.filter(_stalled(now))
            .order_by("lease_expires_at", "settled_at", "pk")
            .values_list("reference_at", "slot_at", "call_scope")
        )
        return [CallKey(*key) for key in stalled_keys[:CALLS_PER_VISIT]], None
    issues = _scoped_eligible_issues(plant, observation)
    fields = ("reference_at", "slot_at", "call_scope")
    # Keep a single position per recorded call even if its old state has a different focus.
    missing = states.exclude(Exists(issues.filter(**{field: OuterRef(field) for field in fields})))
    cleanup = missing.order_by().values(*fields).annotate(last_day=F("focus_date"))
    calls = issues.order_by().values(*fields).annotate(last_day=Max("target_date"))
    if cursor := progress.get("after"):
        day = date.fromisoformat(cursor[0])
        slot = datetime.fromisoformat(cursor[1])
        ref = datetime.fromisoformat(cursor[2])
        after = (
            Q(last_day__lt=day)
            | Q(last_day=day, slot_at__lt=slot)
            | Q(last_day=day, slot_at=slot, reference_at__lt=ref)
            | Q(last_day=day, slot_at=slot, reference_at=ref, call_scope__gt=cursor[3])
        )
        calls = calls.filter(after)
        cleanup = cleanup.filter(after)
    page = list(
        calls.union(cleanup, all=True).order_by(
            "-last_day", "-slot_at", "-reference_at", "call_scope"
        )[: CALLS_PER_VISIT + 1]
    )
    keys = [
        CallKey(row["reference_at"], row["slot_at"], row["call_scope"])
        for row in page[:CALLS_PER_VISIT]
    ]
    if len(page) <= CALLS_PER_VISIT:
        return keys, None
    last = keys[-1]
    return keys, [
        page[-2]["last_day"].isoformat(),
        last.slot_at.isoformat(),
        last.reference_at.isoformat(),
        last.call_scope,
    ]


_STATE_FIELDS = (
    "status",
    "attempts",
    "available_at",
    "dispatched_at",
    "lease_token",
    "lease_expires_at",
    "last_error",
    "settled_at",
    "target_call_fingerprint",
    "target_issues",
    "due_since",
    "lane",
    "priority_band",
    "focus_date",
    "directly_covered",
    "automatic_candidate",
)


def _apply_target(
    row: ForecastUpdateState,
    item: DueCall | RefusedCall,
    now: datetime,
    dirty: datetime | None,
) -> None:
    refused = isinstance(item, RefusedCall)
    pairs = (
        [[pk, item.day_fingerprints[day]] for pk, day in item.issue_dates]
        if isinstance(item, RefusedCall)
        else item.target_issues
    )
    same = (
        row.target_call_fingerprint == item.target_call_fingerprint and row.target_issues == pairs
    )
    if not same or refused:
        if not same:
            row.due_since = target_due_since(
                item.due_since,
                activation_at=dirty,
                fallback=now,
            )
        row.target_call_fingerprint = item.target_call_fingerprint
        row.target_issues = pairs
        row.attempts = 0
        row.last_error = ""
        row.settled_at = None
        if row.status != ForecastUpdateStatus.RUNNING:
            row.status = ForecastUpdateStatus.PENDING
            row.available_at = now
            row.dispatched_at = None
        if isinstance(item, RefusedCall):
            row.status = ForecastUpdateStatus.REFUSED
            row.lease_token = row.lease_expires_at = row.dispatched_at = None
            row.last_error = item.reason.value
            row.settled_at = now
    if row.lane != item.lane:
        row.lane = item.lane
        row.dispatched_at = None
    row.priority_band = item.priority_band
    row.focus_date = item.focus_date
    row.directly_covered = item.directly_covered
    row.automatic_candidate = item.automatic_candidate
    _reopen_failed(row, now)


def _reopen_failed(row: ForecastUpdateState, now: datetime) -> None:
    """Grant one more attempt an hour while the day is ahead. The spent attempts stay on the row:
    they keep the failure reported until the update succeeds or its target changes."""
    if (
        row.status == ForecastUpdateStatus.FAILED
        and row.lane == ForecastUpdateLane.FORWARD
        and row.settled_at is not None
        and row.settled_at <= now - REOPEN_FAILED_AFTER
    ):
        row.status = ForecastUpdateStatus.RETRY
        row.available_at = now
        row.dispatched_at = row.settled_at = None


def _apply_page(  # noqa: C901
    plant: Plant, now: datetime, keys: Sequence[CallKey], result: PlantAssessment
) -> None:
    by_key: dict[CallKey, DueCall | RefusedCall] = {item.call_key: item for item in result.due}
    by_key.update({item.call_key: item for item in result.refused})
    rows = (
        ForecastUpdateState.objects.select_for_update(nowait=True)
        .filter(plant=plant, slot_at__in={k.slot_at for k in keys})
        .order_by("pk")
    )
    existing = {CallKey(r.reference_at, r.slot_at, r.call_scope): r for r in rows}
    create: list[ForecastUpdateState] = []
    update: list[ForecastUpdateState] = []
    remove: list[int] = []
    refusals: list[MethodIssueRefusal] = []
    for key in keys:
        if key in result.unassessable:
            continue
        item = by_key.get(key)
        row = existing.get(key)
        if row is None:
            if item is None:
                continue
            row = ForecastUpdateState(
                plant=plant,
                reference_at=key.reference_at,
                slot_at=key.slot_at,
                call_scope=key.call_scope,
            )
            create.append(row)
        elif (
            row.status == ForecastUpdateStatus.RUNNING
            and row.lease_expires_at is not None
            and row.lease_expires_at <= now
        ):
            if row.attempts >= FORECAST_UPDATE_MAX_ATTEMPTS:
                exhaust(row, "lease_expired", now)
            else:
                row.status = ForecastUpdateStatus.PENDING
                row.available_at = now
                row.lease_token = row.lease_expires_at = row.dispatched_at = None
        if item is None:
            if (
                row.status == ForecastUpdateStatus.REFUSED
                and row.target_call_fingerprint == result.retained_refused.get(key)
            ):
                continue
            if row.status != ForecastUpdateStatus.RUNNING:
                remove.append(row.pk)
            continue
        if isinstance(item, RefusedCall):
            refusals.extend(
                MethodIssueRefusal(
                    plant=plant,
                    issue_id=pk,
                    call_fingerprint=item.target_call_fingerprint,
                    day_fingerprint=item.day_fingerprints[day],
                    reason=item.reason,
                    detail=item.detail,
                    recorded_at=now,
                )
                for pk, day in item.issue_dates
            )
        _apply_target(row, item, now, plant.forecast_updates_dirty_since)
        if row.pk:
            update.append(row)
    if remove:
        ForecastUpdateState.objects.filter(plant=plant, pk__in=remove).delete()
    if refusals:
        MethodIssueRefusal.objects.bulk_create(refusals, ignore_conflicts=True)
    if create:
        ForecastUpdateState.objects.bulk_create(create)
    if update:
        ForecastUpdateState.objects.bulk_update(update, _STATE_FIELDS)


def _reconcile_one_plant(plant: Plant, now: datetime, *, deadline: float | None = None) -> bool:
    if deadline is None:
        deadline = time.monotonic() + RECONCILE_SECONDS
    try:
        with _bounded(deadline):
            seen = observe(plant, now)
            progress = plant.forecast_update_progress or {}
            if progress.get("observation") != seen.identity:
                progress = {}
            keys, after = _page(plant, now, progress, seen)
            if (not keys and not seen.dirty) or (not keys and progress.get("blocked")):
                return False
            result = assess_plant_calls(
                plant,
                seen.cutoff(now),
                today_date=seen.today,
                call_keys=keys,
                checkpoint=partial(_remaining, deadline),
            )
            _remaining(deadline)
            locked = lock_plant_for_forecast(
                plant.region.tenant_id, plant.region_id, plant.pk, nowait=True
            )
            if (
                locked is None
                or not plant_is_update_eligible(locked)
                or locked.forecast_update_progress != plant.forecast_update_progress
                or observe(locked, now) != seen
            ):
                return False
            _apply_page(locked, now, keys, result)
            fault = bool(result.unassessable or progress.get("fault"))
            if result.unassessable and not progress.get("fault"):
                transaction.on_commit(
                    partial(logger.warning, "forecast_update_unassessable plant_id=%s", plant.pk)
                )
            if after or fault:
                locked.forecast_updates_dirty_since = locked.forecast_updates_dirty_since or now
                state: dict[str, Any] = {
                    "observation": observe(locked, now).identity,
                    "fault": fault,
                    "blocked": not after,
                }
                if after:
                    state["after"] = after
                locked.forecast_update_progress = state
            else:
                locked.forecast_update_progress = None
                locked.forecast_updates_dirty_since = None
            locked.save(update_fields=("forecast_updates_dirty_since", "forecast_update_progress"))
            return True
    except OperationalError, _BudgetSpentError:
        return False


def _reconcile_forward_once(
    plant_id: int, moment: datetime, deadline: float, locks: _ForwardLockBudget
) -> bool | None:
    """Assess today and tomorrow once; return None when a concurrent edit changed the plant."""
    try:
        with _bounded(deadline, locks):
            plant = (
                Plant.objects.filter(eligible_update_plant(), pk=plant_id)
                .select_related("region__tenant", "current_configuration")
                .first()
            )
            if plant is None:
                return False
            seen = observe(plant, moment)
            if seen.dirty is None:
                return False
            keys = _forward_keys(plant, seen)
            if not keys:
                return False
            result = assess_plant_calls(
                plant,
                seen.cutoff(moment),
                today_date=seen.today,
                call_keys=keys,
                checkpoint=partial(_remaining, deadline),
            )
            locked = locks.acquire(plant, deadline)
            if locked is None or not plant_is_update_eligible(locked):
                return False
            if observe(locked, moment) != seen:
                return None
            _apply_page(locked, moment, keys, result)
            return bool(result.due)
    except OperationalError, _BudgetSpentError:
        return False


def reconcile_forward_plant(
    plant_id: int,
    now: datetime | None = None,
) -> bool:
    """Assess only today and tomorrow after a person's commit; older days wait for the round."""
    moment = timezone.now() if now is None else now
    deadline = time.monotonic() + FAST_RECONCILE_SECONDS
    locks = _ForwardLockBudget()
    for _ in range(2):
        outcome = _reconcile_forward_once(plant_id, moment, deadline, locks)
        if outcome is not None:
            return outcome
    return False


def _visits(now: datetime, admission: CycleAdmission | None, deadline: float) -> list[int]:
    stalled = ForecastUpdateState.objects.filter(_stalled(now), plant_id=OuterRef("pk"))
    dirty = Plant.objects.filter(eligible_update_plant()).filter(
        Q(forecast_updates_dirty_since__isnull=False) | Exists(stalled)
    )
    ordered = (
        dirty.alias(**rotation(RECONCILE_SCOPE, "region__tenant_id", "pk"))
        .alias(
            workspace_turn=Window(
                RowNumber(), partition_by="region__tenant_id", order_by=[F("plant_wrap"), "pk"]
            )
        )
        .order_by(
            "region__tenant__is_internal",
            F("workspace_turn"),
            F("workspace_wrap"),
            "region__tenant_id",
            F("plant_wrap"),
            "pk",
        )
        .values_list("pk", flat=True)[:PLANTS_PER_CYCLE]
    )
    probe = (
        ready_forecast_updates(now, ForecastUpdateLane.FORWARD)
        .order_by()
        .annotate(visit=Value(0))
        .values_list("visit", flat=True)[:1]
    )
    selection = ordered if admission is None else ordered.union(probe, all=True)
    # PostgreSQL runs both statements in one implicit transaction, keeping the idle probe
    # to one round trip and the timeout local to the selection.
    statement, params = selection.query.sql_with_params()
    query = sql.SQL("SET LOCAL statement_timeout = %s; {}").format(sql.SQL(statement)).as_string()
    with connection.cursor() as cursor:
        cursor.execute(query, (_remaining(deadline), *params))
        cursor.nextset()
        rows = [pk for (pk,) in cursor.fetchall()]
    ids = [pk for pk in rows if pk]
    if not ids and admission is not None:
        admission.note_ready_forward_updates(bool(rows))
    return ids


def reconcile_forecast_updates(now: datetime, *, admission: CycleAdmission | None = None) -> bool:
    deadline = time.monotonic() + RECONCILE_SECONDS
    if admission is not None:
        admission.note_ready_forward_updates(None)
    wrote = False
    try:
        ids = _visits(now, admission, deadline)
        if not ids:
            return False
        with _bounded(deadline):
            plants = (
                Plant.objects.filter(eligible_update_plant())
                .select_related("region__tenant", "current_configuration")
                .in_bulk(ids)
            )
        for pk in ids:
            if (plant := plants.get(pk)) is None:
                continue
            tenant = plant.region.tenant
            with _bounded(deadline):
                advance_turn(
                    RECONCILE_SCOPE,
                    workspace_id=tenant.pk,
                    item_id=pk,
                    is_internal=tenant.is_internal,
                    now=now,
                )
            wrote |= _reconcile_one_plant(plant, now, deadline=deadline)
    except _BudgetSpentError, OperationalError:
        return wrote
    return wrote


def _spent_attempts() -> Q:
    # The last ordinary attempt still runs with the limit reached; a reopened one runs beyond it.
    return (
        Q(status=ForecastUpdateStatus.FAILED)
        | Q(
            status__in=(ForecastUpdateStatus.PENDING, ForecastUpdateStatus.RETRY),
            attempts__gte=FORECAST_UPDATE_MAX_ATTEMPTS,
        )
        | Q(status=ForecastUpdateStatus.RUNNING, attempts__gt=FORECAST_UPDATE_MAX_ATTEMPTS)
    )


def failed_forecast_update_regions() -> QuerySet[ForecastUpdateState, int]:
    return ForecastUpdateState.objects.filter(
        _spent_attempts(),
        eligible_update_plant("plant__"),
        plant__region__tenant__is_internal=False,
        lane=ForecastUpdateLane.FORWARD,
    ).values_list("plant__region_id", flat=True)


def overdue_forecast_update_region_ids(now: datetime) -> list[int]:
    forward_cutoff = now - FORWARD_OVERDUE_AFTER
    background_cutoff = now - BACKGROUND_OVERDUE_AFTER
    dirty_cutoff = now - DIRTY_OVERDUE_AFTER

    overdue_states = ForecastUpdateState.objects.filter(
        ~_spent_attempts(),
        eligible_update_plant("plant__"),
        plant__region__tenant__is_internal=False,
        status__in=_OPEN_STATUSES,
    ).filter(
        Q(lane=ForecastUpdateLane.FORWARD, due_since__lt=forward_cutoff)
        | Q(lane=ForecastUpdateLane.BACKGROUND, due_since__lt=background_cutoff)
    )
    has_live = MethodIssue.objects.filter(
        plant_id=OuterRef("pk"),
        origin=MethodIssueOrigin.LIVE,
        status=MethodIssueStatus.ISSUED,
        mode="paid",
    )
    overdue_dirty = (
        Plant.objects.filter(eligible_update_plant())
        .filter(region__tenant__is_internal=False, forecast_updates_dirty_since__lt=dirty_cutoff)
        .filter(Exists(has_live))
    )

    return sorted(
        overdue_states.values_list("plant__region_id", flat=True).union(
            overdue_dirty.values_list("region_id", flat=True)
        )
    )


def forecast_update_summary(now: datetime) -> dict[str, Any]:
    states = ForecastUpdateState.objects.filter(
        eligible_update_plant("plant__"),
        plant__region__tenant__is_internal=False,
    )
    open_states = states.filter(status__in=_OPEN_STATUSES)

    has_live = MethodIssue.objects.filter(
        plant_id=OuterRef("pk"),
        origin=MethodIssueOrigin.LIVE,
        status=MethodIssueStatus.ISSUED,
        mode="paid",
    )
    dirty_plants = (
        Plant.objects.filter(eligible_update_plant())
        .filter(
            region__tenant__is_internal=False,
            forecast_updates_dirty_since__isnull=False,
        )
        .filter(Exists(has_live))
    )

    due_count = open_states.count()
    dirty_plants_count = dirty_plants.count()
    failed_count = states.filter(status=ForecastUpdateStatus.FAILED).count()
    refused_count = states.filter(status=ForecastUpdateStatus.REFUSED).count()

    oldest_state = open_states.select_related("plant__region__tenant").order_by("due_since").first()
    oldest_dirty_plant = (
        dirty_plants.select_related("region__tenant")
        .order_by("forecast_updates_dirty_since")
        .first()
    )
    oldest_due: dict[str, Any] | None = None
    if oldest_state is not None and (
        oldest_dirty_plant is None
        or oldest_dirty_plant.forecast_updates_dirty_since is None
        or oldest_state.due_since <= oldest_dirty_plant.forecast_updates_dirty_since
    ):
        oldest_due = {
            "at": oldest_state.due_since,
            "plant_id": oldest_state.plant_id,
            "plant_name": oldest_state.plant.name,
            "region_id": oldest_state.plant.region_id,
            "company": oldest_state.plant.region.tenant.name,
            "lane": oldest_state.lane,
        }
    elif (
        oldest_dirty_plant is not None
        and oldest_dirty_plant.forecast_updates_dirty_since is not None
    ):
        oldest_due = {
            "at": oldest_dirty_plant.forecast_updates_dirty_since,
            "plant_id": oldest_dirty_plant.pk,
            "plant_name": oldest_dirty_plant.name,
            "region_id": oldest_dirty_plant.region_id,
            "company": oldest_dirty_plant.region.tenant.name,
            "lane": "sweep",
        }

    recent_issues = [
        {
            "plant_id": row.plant_id,
            "plant_name": row.plant.name,
            "region_id": row.plant.region_id,
            "company": row.plant.region.tenant.name,
            "focus_date": row.focus_date,
            "lane": row.lane,
            "status": row.status,
            "reason": row.last_error,
            "settled_at": row.settled_at,
        }
        for row in states.filter(status__in=_SETTLED_STATUSES)
        .select_related("plant__region__tenant")
        .order_by("-settled_at", "-pk")[:10]
    ]

    return {
        "due_count": due_count,
        "dirty_plants_count": dirty_plants_count,
        "failed_count": failed_count,
        "refused_count": refused_count,
        "oldest_due": oldest_due,
        "recent_issues": recent_issues,
    }
