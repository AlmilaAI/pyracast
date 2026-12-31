import logging
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import cast
from uuid import UUID
from zoneinfo import ZoneInfo

import numpy as np
from django.db import OperationalError, connection, transaction
from django.db.models import Q
from django.utils import timezone

from pyracast.accounts.fairness import advance_turn, band
from pyracast.background.admission import (
    FORWARD_UPDATE_LOCK,
    lock_admission,
    try_forward_update_lock,
)
from pyracast.background.claims import claim_unless_contended
from pyracast.background.deadlines import DISPATCH_POLL_SECONDS, LEASE
from pyracast.background.failures import log_failure
from pyracast.background.lease import holding, owns, release, take
from pyracast.forecast_method.contract import DayForecast
from pyracast.hosted_weather.models import HostedRun, HostedRunWithdrawal
from pyracast.incidents.evidence import pinned_incidents
from pyracast.local_time import local_day_bounds
from pyracast.plants.capacity import Row, begun_by, capacity_rows, covering, history_start
from pyracast.plants.forecast_update_wakes import wake_next_forward_forecast_update
from pyracast.plants.layout import layout_refusal, method_cap_mw
from pyracast.plants.models import (
    ForecastUpdateLane,
    ForecastUpdateRefusalReason,
    ForecastUpdateState,
    ForecastUpdateStatus,
    MethodIssue,
    MethodIssueRefusal,
    MethodIssueVersion,
    Plant,
    PlantCapacity,
    PlantConfiguration,
    eligible_update_plant,
    plant_is_update_eligible,
)
from pyracast.regions.customer_order import plant_rank
from pyracast.shared_correction import centre_version
from pyracast.shared_correction.centre_version import (
    CENTRE_VERSIONS,
    OPEN_BLEND_V7,
    WithheldError,
)
from pyracast.shared_correction.correction_file import DamagedCorrectionFileError
from pyracast.stored_data import DamagedStoredDataError

from . import issue, kept_past
from .background_admission import BackgroundKind, mark_background_served, may_claim_background
from .calculation import DUAL_AXIS, Calculation, shared_fit_applies
from .computed_day import ComputedDay
from .forecast_update_observation import observe
from .forecast_update_scope import (
    FORECAST_UPDATE_MAX_ATTEMPTS,
    CallKey,
    DueCall,
    UnassessableCallError,
    assess_single_call,
    eligible_call_issues,
    power_in_service,
    target_due_since,
)
from .inputs import (
    PreparedCall,
    SharedWork,
    load_weather_history,
    pinned_ids,
    prepare_counterfactual_evidence,
    prepared_together,
    recorded_centre_runs_match,
    recorded_weather_inputs_match,
)
from .payloads import day_diagnostics
from .refresh import DCAC_WITHHELD, dcac_withheld
from .retrospective_throttle import customer_work_held
from .runtime import lock_plant_for_forecast

logger = logging.getLogger(__name__)
_OBSOLETE_DEFER = timedelta(seconds=DISPATCH_POLL_SECONDS)

MAX_ATTEMPTS = FORECAST_UPDATE_MAX_ATTEMPTS
# Any other fault may pass, so the update is tried again.
_CANNOT_ANSWER = (
    WithheldError,
    issue.UnknownVersionError,
    DamagedStoredDataError,
    DamagedCorrectionFileError,
)


class _PermanentRefusalError(Exception):
    def __init__(self, reason: ForecastUpdateRefusalReason, detail: str = "") -> None:
        super().__init__(detail or reason.value)
        self.reason = reason
        self.detail = detail[:200]


def exhaust(row: ForecastUpdateState, cause: str, now: datetime) -> None:
    release(row)
    row.dispatched_at = None
    row.status = ForecastUpdateStatus.FAILED
    row.last_error = cause
    row.settled_at = now


def _wait_for_dispatch_lock[T](
    state_id: int, deadline: float, acquire: Callable[[], T]
) -> T | None:
    remaining = int((deadline - time.monotonic()) * 1000)
    if remaining < 1:
        return None

    def wait() -> T:
        # Roll back only the wait on timeout so the worker can release its reservation.
        with transaction.atomic(), connection.cursor() as cursor:
            cursor.execute("SHOW lock_timeout")
            previous = cursor.fetchone()
            cursor.execute("SELECT set_config('lock_timeout', %s, true)", [str(remaining)])
            result = acquire()
            cursor.execute("SELECT set_config('lock_timeout', %s, true)", previous)
            return result

    return claim_unless_contended("forecast_update", state_id, wait)


def _lock_forward_lane() -> bool:
    # Publishers holding this lock always skip locked rows. Only workers wait, row first.
    with connection.cursor() as cursor:
        cursor.execute("SELECT pg_advisory_xact_lock(%s)", [FORWARD_UPDATE_LOCK])
    return True


def _forward_claim_allowed(row: ForecastUpdateState, rank: int, deadline: float) -> bool:
    if not try_forward_update_lock() and (
        row.dispatched_at is None
        or not _wait_for_dispatch_lock(row.pk, deadline, _lock_forward_lane)
    ):
        return False
    now = timezone.now()
    if customer_work_held(now, rank, is_internal=row.plant.region.tenant.is_internal):
        return False
    return not (
        ForecastUpdateState.objects.filter(
            eligible_update_plant("plant__"), lane=ForecastUpdateLane.FORWARD
        )
        .exclude(pk=row.pk)
        .filter(holding(ForecastUpdateStatus.RUNNING, now))
        .exists()
    )


def _claim_state(
    state_id: int, lane: ForecastUpdateLane | None = None, *, bypass_admission: bool = False
) -> tuple[ForecastUpdateState, UUID, Plant] | None:
    with transaction.atomic():
        if lane == ForecastUpdateLane.BACKGROUND and not bypass_admission:
            lock_admission()
        target = (
            ForecastUpdateState.objects.select_related(
                "plant__region__tenant", "plant__current_configuration"
            )
            .annotate(customer_rank=plant_rank("plant"))
            .filter(
                eligible_update_plant("plant__"),
                Q() if lane is None else Q(lane=lane),
                pk=state_id,
            )
        )
        deadline = time.monotonic() + 0.250
        row = target.select_for_update(of=("self",), skip_locked=True).first()
        if row is None and lane == ForecastUpdateLane.FORWARD:
            # Reconciliation keeps the reservation on an unchanged target.
            reserved = target.filter(dispatched_at__isnull=False).select_for_update(of=("self",))
            row = _wait_for_dispatch_lock(state_id, deadline, reserved.first)
        if row is None:
            return None
        now = timezone.now()
        if (
            row.status == ForecastUpdateStatus.RUNNING
            and row.lease_expires_at is not None
            and row.lease_expires_at <= now
            and row.attempts >= MAX_ATTEMPTS
        ):
            exhaust(row, "lease_expired", now)
            row.save(
                update_fields=(
                    "status",
                    "lease_token",
                    "lease_expires_at",
                    "dispatched_at",
                    "last_error",
                    "settled_at",
                )
            )
            return None
        is_claimable = (
            row.status in (ForecastUpdateStatus.PENDING, ForecastUpdateStatus.RETRY)
            and row.available_at <= now
        ) or (
            row.status == ForecastUpdateStatus.RUNNING
            and row.lease_expires_at is not None
            and row.lease_expires_at <= now
        )
        if not is_claimable:
            return None
        if not bypass_admission:
            if row.lane == ForecastUpdateLane.FORWARD:
                if not _forward_claim_allowed(row, row.customer_rank, deadline):
                    if row.dispatched_at is not None:
                        row.dispatched_at = None
                        row.save(update_fields=("dispatched_at",))
                    return None
                now = timezone.now()
            elif not may_claim_background(now, BackgroundKind.FORECAST_UPDATE, row.pk):
                row.dispatched_at = None
                row.save(update_fields=("dispatched_at",))
                return None
        token = take(row, ForecastUpdateStatus.RUNNING, now, LEASE)
        row.dispatched_at = None
        row.save(
            update_fields=(
                "status",
                "attempts",
                "lease_token",
                "lease_expires_at",
                "dispatched_at",
            )
        )
        tenant = row.plant.region.tenant
        scope = (
            band("forecast_update_forward", tenant.is_internal)
            if row.lane == ForecastUpdateLane.FORWARD
            else band(BackgroundKind.FORECAST_UPDATE, tenant.is_internal)
        )
        advance_turn(
            scope,
            workspace_id=tenant.pk,
            item_id=row.plant_id,
            is_internal=tenant.is_internal,
            now=now,
        )
        return row, token, row.plant


def _current_due_for_key(plant: Plant, key: CallKey, now: datetime) -> DueCall | None:
    return assess_single_call(plant, key, now)


def _release_superseded(
    row: ForecastUpdateState, now: datetime, *, available_at: datetime | None = None
) -> None:
    release(row)
    row.status = ForecastUpdateStatus.PENDING
    row.attempts = max(0, row.attempts - 1)
    row.available_at = now if available_at is None else available_at
    row.dispatched_at = None
    row.save(
        update_fields=(
            "status",
            "attempts",
            "lease_token",
            "lease_expires_at",
            "available_at",
            "dispatched_at",
            "last_error",
            "settled_at",
        )
    )


def _due_matches(expected: DueCall, actual: DueCall) -> bool:
    return (
        actual.target_call_fingerprint == expected.target_call_fingerprint
        and actual.issue_ids == expected.issue_ids
        and dict(actual.day_fingerprints) == dict(expected.day_fingerprints)
    )


def _reschedule_stale(
    row: ForecastUpdateState,
    live_due: DueCall,
    *,
    claimed_fp: str,
    dirty_since: datetime | None,
    now: datetime,
) -> None:
    release(row)
    target_changed = (
        live_due.target_call_fingerprint != claimed_fp
        or row.target_issues != live_due.target_issues
    )
    row.target_issues = live_due.target_issues
    row.status = ForecastUpdateStatus.PENDING
    row.attempts = 0 if target_changed else max(0, row.attempts - 1)
    row.target_call_fingerprint = live_due.target_call_fingerprint
    row.lane = live_due.lane
    row.priority_band = live_due.priority_band
    row.focus_date = live_due.focus_date
    row.directly_covered = live_due.directly_covered
    row.automatic_candidate = live_due.automatic_candidate
    if target_changed:
        row.due_since = target_due_since(
            live_due.due_since,
            activation_at=dirty_since,
            fallback=now,
        )
    row.available_at = now
    row.dispatched_at = None
    row.last_error = ""
    row.settled_at = None
    row.save(
        update_fields=(
            "status",
            "attempts",
            "lease_token",
            "lease_expires_at",
            "target_call_fingerprint",
            "target_issues",
            "lane",
            "priority_band",
            "focus_date",
            "directly_covered",
            "automatic_candidate",
            "due_since",
            "available_at",
            "dispatched_at",
            "last_error",
            "settled_at",
        )
    )


def _locked_claimed_state(
    plant: Plant,
    state_id: int,
    token: UUID,
    claimed_fp: str,
) -> tuple[Plant, ForecastUpdateState] | None:
    locked = lock_plant_for_forecast(plant.region.tenant_id, plant.region_id, plant.pk, nowait=True)
    if locked is None:
        return None
    row = (
        ForecastUpdateState.objects.select_for_update(nowait=True)
        .filter(pk=state_id, plant=plant)
        .first()
    )
    if row is None:
        return None
    now = timezone.now()
    if not owns(row, token, ForecastUpdateStatus.RUNNING, now):
        return None
    if row.target_call_fingerprint != claimed_fp:
        _release_superseded(row, now)
        return None
    return locked, row


def _lost_a_forecast(row: ForecastUpdateState) -> bool:
    """A past forecast can be deleted while its update runs; the round then plans what is left."""
    issues = [pk for pk, _fingerprint in row.target_issues]
    left = MethodIssue.objects.filter(
        pk__in=issues, plant=row.plant_id, reference_at=row.reference_at, slot_at=row.slot_at
    )
    return left.count() != len(issues)


def _write_refusal_locked(
    locked: Plant,
    row: ForecastUpdateState,
    call_issues: list[MethodIssue],
    due: DueCall,
    *,
    reason: ForecastUpdateRefusalReason,
    detail: str,
    now: datetime,
) -> None:
    for target_issue in call_issues:
        MethodIssueRefusal.objects.get_or_create(
            issue=target_issue,
            call_fingerprint=due.target_call_fingerprint,
            day_fingerprint=due.day_fingerprints[target_issue.target_date],
            defaults={
                "plant": locked,
                "reason": reason,
                "detail": detail,
                "recorded_at": now,
            },
        )
    release(row)
    row.status = ForecastUpdateStatus.REFUSED
    row.last_error = reason.value
    row.settled_at = now
    row.dispatched_at = None
    row.save(
        update_fields=(
            "status",
            "lease_token",
            "lease_expires_at",
            "last_error",
            "settled_at",
            "dispatched_at",
        )
    )


def _refund_owned(state_id: int, token: UUID) -> None:
    with transaction.atomic():
        row = (
            ForecastUpdateState.objects.select_for_update(skip_locked=True)
            .filter(pk=state_id)
            .first()
        )
        now = timezone.now()
        if row is not None and owns(row, token, ForecastUpdateStatus.RUNNING, now):
            _release_superseded(row, now)


@contextmanager
def _completion(
    plant: Plant,
    state_id: int,
    token: UUID,
    claimed_fp: str,
    *,
    expected: DueCall | None = None,
    weather_ids: frozenset[int] = frozenset(),
    clearing: bool = False,
) -> Iterator[tuple[Plant, ForecastUpdateState, datetime] | None]:
    claimed = ForecastUpdateState.objects.filter(
        pk=state_id, plant=plant, lease_token=token
    ).first()
    if claimed is None:
        yield None
        return
    key = CallKey(claimed.reference_at, claimed.slot_at, claimed.call_scope)
    fresh = Plant.objects.select_related("region", "current_configuration").get(pk=plant.pk)
    now = timezone.now()
    observation = observe(fresh, now)
    withdrawals = HostedRunWithdrawal.objects.filter(run_id__in=weather_ids)
    withdrawn = withdrawals.exists()
    unknown = False
    try:
        live_due = _current_due_for_key(fresh, key, observation.cutoff(now))
    except UnassessableCallError:
        unknown = True
        live_due = None
    if clearing and not eligible_call_issues(fresh, key, today=observation.today):
        live_due = None
    entered = False
    try:
        with transaction.atomic():
            acquired = _locked_claimed_state(plant, state_id, token, claimed_fp)
            if acquired is None:
                _refund_owned(state_id, token)
                entered = True
                yield None
                return
            locked, row = acquired
            checked = observe(locked, timezone.now())
            weather_moved = withdrawals.exists() != withdrawn
            now = timezone.now()
            ready = False
            if not owns(row, token, ForecastUpdateStatus.RUNNING, now):
                pass
            elif not plant_is_update_eligible(locked):
                _release_superseded(row, now)
            elif (
                unknown
                or weather_moved
                or checked != observation
                or row.target_issues != claimed.target_issues
                or _lost_a_forecast(row)
            ):
                _release_superseded(
                    row, now, available_at=now + _OBSOLETE_DEFER if unknown else now
                )
                if locked.forecast_updates_dirty_since is None:
                    Plant.objects.filter(pk=locked.pk).update(forecast_updates_dirty_since=now)
            elif live_due is None:
                if locked.forecast_updates_dirty_since is None:
                    row.delete()
                else:
                    _release_superseded(row, now, available_at=now + _OBSOLETE_DEFER)
            elif (
                clearing
                or live_due.target_call_fingerprint != claimed_fp
                or live_due.target_issues != row.target_issues
                or (expected is not None and not _due_matches(expected, live_due))
            ):
                _reschedule_stale(
                    row,
                    live_due,
                    claimed_fp=claimed_fp,
                    dirty_since=locked.forecast_updates_dirty_since,
                    now=now,
                )
            else:
                ready = True
            entered = True
            yield (locked, row, now) if ready else None
    except OperationalError:
        if entered:
            raise
        _refund_owned(state_id, token)
        yield None


def _clear_state(plant: Plant, state_id: int, token: UUID, claimed_fp: str) -> None:
    with _completion(plant, state_id, token, claimed_fp, clearing=True):
        return


def _weather_ids(issues: list[MethodIssue]) -> frozenset[int]:
    return frozenset(
        int(run_id)
        for issue_row in issues
        if isinstance(issue_row.inputs, dict)
        for run_id in issue_row.inputs.get("weather_ids", ())
    )


def _record_refusal(
    plant: Plant,
    state_id: int,
    token: UUID,
    claimed_fp: str,
    call_issues: list[MethodIssue],
    due: DueCall,
    refusal: _PermanentRefusalError,
) -> None:
    with _completion(
        plant, state_id, token, claimed_fp, expected=due, weather_ids=_weather_ids(call_issues)
    ) as acquired:
        if acquired is None:
            return
        locked, row, now = acquired
        _write_refusal_locked(
            locked,
            row,
            call_issues,
            due,
            reason=refusal.reason,
            detail=refusal.detail,
            now=now,
        )
    logger.warning(
        "forecast_update_refused plant_id=%s call_scope=%s slot_at=%s reason=%s detail=%s",
        plant.pk,
        due.call_key.call_scope,
        due.call_key.slot_at.isoformat(),
        refusal.reason.value,
        refusal.detail,
    )


def _record_transient_failure(
    plant: Plant,
    state_id: int,
    token: UUID,
    claimed_fp: str,
    error: Exception,
    *,
    expected: DueCall | None = None,
    weather_ids: frozenset[int] = frozenset(),
) -> None:
    with _completion(
        plant, state_id, token, claimed_fp, expected=expected, weather_ids=weather_ids
    ) as acquired:
        if acquired is None:
            return
        _locked, row, now = acquired
        release(row)
        row.last_error = type(error).__name__[:200]
        row.dispatched_at = None
        if row.attempts >= MAX_ATTEMPTS:
            exhaust(row, row.last_error, now)
            row.save(
                update_fields=(
                    "status",
                    "lease_token",
                    "lease_expires_at",
                    "last_error",
                    "settled_at",
                    "dispatched_at",
                )
            )
        else:
            delay = timedelta(minutes=2 ** max(0, row.attempts - 1))
            row.status = ForecastUpdateStatus.RETRY
            row.available_at = now + delay
            row.save(
                update_fields=(
                    "status",
                    "lease_token",
                    "lease_expires_at",
                    "last_error",
                    "available_at",
                    "dispatched_at",
                )
            )
    log_failure(logger, "forecast_update_failed", error, plant_id=plant.pk, state_id=state_id)


def _days_by_version(call_issues: list[MethodIssue]) -> dict[str, tuple[date, ...]]:
    days: dict[str, set[date]] = {}
    for row in call_issues:
        days.setdefault(row.version, set()).add(row.target_date)
    return {version: tuple(sorted(days[version])) for version in sorted(days)}


@dataclass(frozen=True, slots=True)
class _Answer:
    calculation: Calculation
    day: ComputedDay
    withheld: str | None  # why the issue's own calculation did not answer


def _try_calculation(
    calculation: Calculation,
    prepared: PreparedCall,
    left: tuple[date, ...],
    withheld: Mapping[date, str],
) -> tuple[dict[date, _Answer], dict[date, str]]:
    try:
        computed = issue.compute(calculation, prepared, left)
    except _CANNOT_ANSWER as reason:
        return {}, dict.fromkeys(left, str(reason))
    answers: dict[date, _Answer] = {}
    refused: dict[date, str] = {}
    for day in computed:
        if day.status == "issued":
            answers[day.day] = _Answer(calculation, day, withheld.get(day.day))
        else:
            refused[day.day] = day.status
    return answers, refused


def _by_version(
    version: str, days: tuple[date, ...], prepared: PreparedCall
) -> dict[date, _Answer]:
    """Where the version gives a day no forecast on the changed record, its files or its runs of
    the weather centres can no longer be read, or only a later release knows it, those served after
    it answer: a stale day would hide the outage."""
    left = tuple(day for day in days if day in prepared.target_days)
    eligible = tuple(day for day in left if shared_fit_applies(prepared.plant.layouts_by_date, day))
    answers = _with_fits(version, eligible, prepared) if eligible else {}
    for target in left:
        if target not in eligible:
            base = issue.SERVED[-1]
            (computed,) = issue.compute(base, prepared, (target,))
            answers[target] = _Answer(base, computed, DUAL_AXIS)
    return answers


def _with_fits(version: str, left: tuple[date, ...], prepared: PreparedCall) -> dict[date, _Answer]:
    own = prepared.calculation(version)
    *corrections, last = (own, *issue.served_after(own))
    answers: dict[date, _Answer] = {}
    withheld: dict[date, str] = {}
    for calculation in corrections:
        if not left:
            break
        answered, refused = _try_calculation(calculation, prepared, left, withheld)
        answers |= answered
        for target, why in refused.items():
            logger.warning(
                "forecast_update_withheld version=%s reason=%s day=%s",
                calculation.version,
                why,
                target,
            )
        withheld = refused | withheld
        left = tuple(refused)
    if left:
        for day in issue.compute(last, prepared, left):
            answers[day.day] = _Answer(last, day, withheld.get(day.day))
    return answers


def _computed_days(
    call_issues: list[MethodIssue], prepared: PreparedCall
) -> dict[int, tuple[_Answer, DayForecast]]:
    """The day of each issue, as it was issued where that still answers."""
    by_version = {
        version: _by_version(version, days, prepared)
        for version, days in _days_by_version(call_issues).items()
    }
    computed = {}
    for row in call_issues:
        answer = by_version[row.version].get(row.target_date)
        if answer is None:
            raise _PermanentRefusalError(ForecastUpdateRefusalReason.METHOD_ERROR, "missing_day")
        day = answer.day
        if day.status != "issued":
            raise _PermanentRefusalError(
                ForecastUpdateRefusalReason.INSUFFICIENT_HISTORY
                if day.status in ("short_meter_history", "short_analog_history")
                else ForecastUpdateRefusalReason.METHOD_ERROR,
                day.status,
            )
        computed[row.pk] = answer, day
    return computed


def _require_same_history(rep: MethodIssue, capacity: PlantCapacity) -> None:
    known_from = rep.facts.history_from
    if history_start(known_from, capacity) != history_start(known_from, rep.capacity):
        raise _PermanentRefusalError(
            ForecastUpdateRefusalReason.HISTORY_START_CHANGED, "history_start_changed"
        )


def _require_computable(plant: Plant, due: DueCall) -> None:
    configuration = cast(PlantConfiguration, plant.current_configuration)
    rows = begun_by(capacity_rows(due.capacity), max(due.target_days))
    refused = layout_refusal(rows, configuration.measurement_basis)
    if refused is not None:
        raise _PermanentRefusalError(ForecastUpdateRefusalReason.LAYOUT_INCOMPATIBLE, refused.value)


@dataclass(frozen=True, slots=True)
class _Recalculated:
    inputs: dict[str, object]
    diagnostics: dict[str, object]
    values: dict[str, object]


def _outside_all_dcac_limits(day: date, rows: Sequence[Row], basis: str) -> bool:
    # A refusal can cover a group. Check the whole plant on this day, before outage losses.
    target = covering(rows, day)
    ratio = np.float32(target.dc_capacity_mw / method_cap_mw(target, basis))
    corrections = [calc for calc in issue.SERVED if calc.corrected]
    for calculation in corrections:
        try:
            inputs = centre_version.centre_net(calculation.fit_on(day)).inputs
        except DamagedCorrectionFileError, WithheldError:
            return False
        rule = next((item for item in inputs if item.name == "dcac"), None)
        if rule is None or np.float32(rule.low) <= ratio <= np.float32(rule.high):
            return False
    return bool(corrections)


def _uncorrected(
    row: MethodIssue, answer: _Answer, rows: Sequence[Row], basis: str
) -> dict[str, object]:
    if answer.calculation.corrected:
        return {}
    reason = answer.withheld or getattr(row, "correction_withheld", None)
    if reason is None:
        if "diagnostics" in row.get_deferred_fields():
            raise KeyError("correction_withheld")
        reason = row.diagnostics["correction_withheld"]
    if reason == DUAL_AXIS and answer.withheld is None:
        # The new layout allows corrections, but this issue pinned only the base.
        reason = "no_correction_served"
    elif dcac_withheld(reason):
        if not _outside_all_dcac_limits(row.target_date, rows, basis):
            reason = "no_correction_served"
        elif answer.withheld is None:
            reason = DCAC_WITHHELD
    return issue.uncorrected(reason)


def _centre_runs_match(row: MethodIssue, prepared: PreparedCall) -> bool:
    """How a version unknown here records the runs is unknown too: the one that answers for it
    reads those that had come by then. Where they cannot be read the base answers without."""
    if row.version not in CENTRE_VERSIONS or not shared_fit_applies(
        prepared.plant.layouts_by_date, row.target_date
    ):
        return True
    try:
        return recorded_centre_runs_match(row, prepared)
    except DamagedStoredDataError:
        return True


def _still_valid(
    row: MethodIssue, due: DueCall, zone: str
) -> MethodIssue | MethodIssueVersion | None:
    """The stored figures that only a later release can compute, while the plant has the power they
    were made for: another version's figures would differ without any cause."""
    if issue.can_compute(row.version, row.inputs):
        return None
    basis = cast(PlantConfiguration, row.configuration).measurement_basis

    def power(capacity: PlantCapacity, incident_revision_ids: object) -> tuple[object, ...]:
        incidents = pinned_incidents(row.plant_id, pinned_ids(incident_revision_ids))
        return power_in_service(capacity, incidents, row.target_date, zone, basis)

    now = power(due.capacity, list(due.incident_revision_ids))
    updated = row.versions.order_by("-version_number").first()
    if (
        updated is not None
        and not issue.can_compute(updated.payloads["60"]["model_version"], updated.inputs)
        and power(updated.capacity, updated.incident_revision_ids) == now
    ):
        return updated
    if power(row.capacity, row.inputs["incident_revision_ids"]) == now:
        return row
    return None


def _kept(
    stored: MethodIssue | MethodIssueVersion, row: MethodIssue, prepared: PreparedCall
) -> _Recalculated:
    return _Recalculated(
        {**stored.inputs, **issue.recorded_inputs(prepared, row.target_date)},
        stored.diagnostics,
        {"payloads": stored.payloads, "steps": stored.steps, "stages": stored.stages},
    )


def _can_use_kept_past(
    changed: Sequence[MethodIssue], prepared: PreparedCall, known_at: datetime
) -> bool:
    recorded = prepared.recorded
    return (
        bool(changed)
        and max(row.target_date for row in changed) >= known_at.astimezone(kept_past.ZONE).date()
        and all(row.version == OPEN_BLEND_V7 for row in changed)
        and recorded is not None
        and recorded.version == OPEN_BLEND_V7
        and recorded.corrected
        and recorded.is_known
    )


def _check_group_inputs(group: Sequence[MethodIssue], prepared: PreparedCall) -> None:
    for row in group:
        if not (recorded_weather_inputs_match(row, prepared) and _centre_runs_match(row, prepared)):
            raise _PermanentRefusalError(
                ForecastUpdateRefusalReason.INPUTS_MISMATCHED, "weather_inputs_changed"
            )
        if prepared.manifest.get("meter_withdrawal_ids") != row.inputs.get("meter_withdrawal_ids"):
            raise _PermanentRefusalError(
                ForecastUpdateRefusalReason.INPUTS_MISMATCHED, "meter_withdrawals_changed"
            )


def _recalculate(
    group: list[MethodIssue],
    due: DueCall,
    zone: str,
    *,
    known_at: datetime,
    started: float,
    trial: kept_past.Trial | None = None,
    shared: SharedWork | None = None,
) -> dict[int, _Recalculated]:
    max_meter_end, _ = local_day_bounds(min(due.target_days), zone)
    try:
        call, evidence = prepare_counterfactual_evidence(
            group[0],
            capacity=due.capacity,
            incident_revision_ids=list(due.incident_revision_ids),
            max_meter_end=max_meter_end,
            stops_known_at=known_at,
            shared=shared,
        )
    except (KeyError, TypeError, ValueError, LookupError, DamagedStoredDataError) as exc:
        raise _PermanentRefusalError(
            ForecastUpdateRefusalReason.INPUTS_MISMATCHED, type(exc).__name__
        ) from exc

    valid = {row.pk: _still_valid(row, due, zone) for row in group}
    changed = [row for row in group if valid[row.pk] is None]
    active_trial = kept_past.Trial() if trial is None else trial
    prepared: PreparedCall
    if _can_use_kept_past(changed, evidence, known_at):
        cutoff = (
            max(call.window.cutoff, evidence.stops_known_at)
            if evidence.stops_known_at is not None
            else call.window.cutoff
        )
        changed_days = tuple(sorted({row.target_date for row in changed}))
        prepared = active_trial.begin(call.site, evidence, cutoff, days=changed_days)
    else:
        prepared = load_weather_history(evidence)

    _check_group_inputs(group, prepared)

    recalculated = {
        row.pk: _kept(stored, row, prepared)
        for row in group
        if (stored := valid[row.pk]) is not None
    }
    computed = _computed_days(changed, prepared)
    active_trial.finish(prepared)
    rows = capacity_rows(due.capacity)
    for row in changed:
        answer, day = computed[row.pk]
        configuration = cast(PlantConfiguration, row.configuration)
        values = issue.recorded_day_payloads(
            call.site,
            configuration,
            prepared,
            rows,
            day,
            answer.calculation.version,
            row.issued_at,
            row.slot_at,
        )
        past = prepared.days.source.get(row.target_date) if prepared.days else None
        recalculated[row.pk] = _Recalculated(
            issue.recorded_inputs(prepared, row.target_date, answer.calculation),
            {
                **issue.recorded_diagnostics(call.site, prepared, row.target_date),
                **day_diagnostics(day),
                **_uncorrected(row, answer, rows, configuration.measurement_basis),
                "compute_seconds": time.monotonic() - started,
                **({"past": past} if past else {}),
            },
            values,
        )
    return recalculated


@dataclass(frozen=True)
class _DeliveryContext:
    plant: Plant
    state_id: int
    token: UUID
    claimed_fp: str
    due: DueCall
    call_issues: list[MethodIssue]
    weather_ids: frozenset[int]
    known_at: datetime
    started: float


def _validate_delivery_inputs(
    plant: Plant, due: DueCall, call_issues: list[MethodIssue], weather_ids: frozenset[int]
) -> list[list[MethodIssue]]:
    groups = prepared_together(call_issues)
    for group in groups:
        _require_same_history(group[0], due.capacity)
    _require_computable(plant, due)
    if weather_ids:
        if HostedRunWithdrawal.objects.filter(run_id__in=weather_ids).exists():
            raise _PermanentRefusalError(
                ForecastUpdateRefusalReason.WEATHER_WITHDRAWN,
                "weather_withdrawn",
            )
        if HostedRun.objects.filter(pk__in=weather_ids).count() != len(weather_ids):
            raise _PermanentRefusalError(
                ForecastUpdateRefusalReason.WEATHER_MISSING,
                "weather_missing",
            )
    return groups


def _calculate_groups(
    context: _DeliveryContext,
    groups: list[list[MethodIssue]],
    *,
    past_changed: bool,
) -> tuple[dict[int, _Recalculated], list[kept_past.Trial], datetime]:
    shared = SharedWork()
    assembled: dict[int, _Recalculated] = {}
    trials: list[kept_past.Trial] = []
    zone = context.plant.region.timezone
    for group in groups:
        trial = kept_past.Trial(changed=past_changed)
        assembled |= _recalculate(
            group,
            context.due,
            zone,
            known_at=context.known_at,
            started=context.started,
            trial=trial,
            shared=shared,
        )
        trials.append(trial)
    return assembled, trials, timezone.now()


def _commit_versions(
    context: _DeliveryContext,
    assembled: Mapping[int, _Recalculated],
    trials: Sequence[kept_past.Trial],
    calculated_at: datetime,
) -> tuple[ForecastUpdateLane, int] | None:
    due = context.due
    with _completion(
        context.plant,
        context.state_id,
        context.token,
        context.claimed_fp,
        expected=due,
        weather_ids=context.weather_ids,
    ) as acquired:
        if acquired is None:
            return None
        locked, state_row, now_commit = acquired
        if (
            context.weather_ids
            and HostedRunWithdrawal.objects.filter(run_id__in=context.weather_ids).exists()
        ):
            _write_refusal_locked(
                locked,
                state_row,
                context.call_issues,
                due,
                reason=ForecastUpdateRefusalReason.WEATHER_WITHDRAWN,
                detail="weather_withdrawn",
                now=now_commit,
            )
            return None

        for trial in trials:
            trial.verify()

        committed_at = max(now_commit, calculated_at)
        written = 0
        for target_issue in context.call_issues:
            latest_ver = (
                MethodIssueVersion.objects.filter(issue=target_issue)
                .only("version_number", "call_fingerprint", "day_fingerprint")
                .order_by("-version_number")
                .first()
            )
            if (
                latest_ver is not None
                and latest_ver.call_fingerprint == due.target_call_fingerprint
                and latest_ver.day_fingerprint == due.day_fingerprints[target_issue.target_date]
            ):
                continue
            next_version = (latest_ver.version_number if latest_ver is not None else 0) + 1
            recalculated = assembled[target_issue.pk]
            MethodIssueVersion.objects.create(
                issue=target_issue,
                plant=locked,
                capacity=due.capacity,
                version_number=next_version,
                call_fingerprint=due.target_call_fingerprint,
                day_fingerprint=due.day_fingerprints[target_issue.target_date],
                incident_revision_ids=list(due.incident_revision_ids),
                reason=due.reason,
                calculated_at=calculated_at,
                committed_at=committed_at,
                inputs=recalculated.inputs,
                diagnostics=recalculated.diagnostics,
                payloads=recalculated.values["payloads"],
                steps=recalculated.values["steps"],
                stages=recalculated.values.get("stages"),
            )
            written += 1

        lane_used = state_row.lane
        state_row.delete()
        if lane_used == ForecastUpdateLane.BACKGROUND:
            mark_background_served(locked.pk, committed_at)
        return ForecastUpdateLane(lane_used), written


def _run_delivery(
    context: _DeliveryContext, groups: list[list[MethodIssue]], *, past_changed: bool
) -> tuple[ForecastUpdateLane, int] | None:
    assembled, trials, calculated_at = _calculate_groups(context, groups, past_changed=past_changed)
    return _commit_versions(context, assembled, trials, calculated_at)


def deliver_forecast_update(
    state_id: int, lane: ForecastUpdateLane | None = None, *, bypass_admission: bool = False
) -> None:
    """`lane` is the one the actor serves; a state that moved to the other is left to that actor."""
    started = time.monotonic()
    claimed = claim_unless_contended(
        "forecast_update",
        state_id,
        lambda: _claim_state(state_id, lane, bypass_admission=bypass_admission),
    )
    if claimed is None:
        return
    state, token, plant = claimed
    claimed_fp = state.target_call_fingerprint
    key = CallKey(state.reference_at, state.slot_at, state.call_scope)
    now = timezone.now()
    due = None
    weather_ids: frozenset[int] = frozenset()

    try:
        today = now.astimezone(ZoneInfo(plant.region.timezone)).date()
        call_issues = eligible_call_issues(plant, key, today=today)
        if not call_issues:
            _clear_state(plant, state_id, token, claimed_fp)
            return

        due = _current_due_for_key(plant, key, now)
        if due is None or (
            state.target_call_fingerprint != due.target_call_fingerprint
            or state.target_issues != due.target_issues
        ):
            _clear_state(plant, state_id, token, claimed_fp)
            return
        weather_ids = _weather_ids(call_issues)
        context = _DeliveryContext(
            plant, state_id, token, claimed_fp, due, call_issues, weather_ids, now, started
        )

        try:
            groups = _validate_delivery_inputs(plant, due, call_issues, weather_ids)
            try:
                committed = _run_delivery(context, groups, past_changed=False)
            except kept_past.PastChangedError:
                committed = _run_delivery(context, groups, past_changed=True)
            if committed is None:
                return
            lane_used, written = committed
        except _PermanentRefusalError as refusal:
            _record_refusal(plant, state_id, token, claimed_fp, call_issues, due, refusal)
            return

        logger.info(
            "forecast_update_committed plant_id=%s call_scope=%s slot_at=%s lane=%s "
            "versions=%s duration_ms=%s",
            plant.pk,
            key.call_scope,
            key.slot_at.isoformat(),
            lane_used,
            written,
            int((time.monotonic() - started) * 1000),
        )
    except Exception as error:
        _record_transient_failure(
            plant, state_id, token, claimed_fp, error, expected=due, weather_ids=weather_ids
        )
    finally:
        if state.lane == ForecastUpdateLane.FORWARD and not bypass_admission:
            wake_next_forward_forecast_update()
