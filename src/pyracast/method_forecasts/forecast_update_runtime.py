import logging
import time
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import date, datetime, timedelta
from typing import cast
from uuid import UUID
from zoneinfo import ZoneInfo

from django.db import OperationalError, transaction
from django.db.models import Q, QuerySet
from django.utils import timezone

from pyracast.accounts.fairness import advance_turn, band
from pyracast.background.admission import try_forward_update_lock
from pyracast.background.deadlines import DISPATCH_RESERVATION, LEASE
from pyracast.background.failures import log_failure
from pyracast.background.lease import claimable, holding, owns, release, take
from pyracast.forecast_method.contract import DayForecast, MethodInput
from pyracast.forecasts.faults import DamagedStoredDataError
from pyracast.hosted_weather.models import HostedRun, HostedRunWithdrawal
from pyracast.irradiance import local_day_bounds
from pyracast.plants.capacity import capacity_rows, history_start
from pyracast.plants.layout import layout_refusal
from pyracast.plants.models import (
    ForecastSeries,
    ForecastUpdateLane,
    ForecastUpdateRefusalReason,
    ForecastUpdateState,
    ForecastUpdateStatus,
    MethodIssue,
    MethodIssueRefusal,
    MethodIssueVersion,
    Plant,
    PlantConfiguration,
    eligible_update_plant,
    plant_is_update_eligible,
)
from pyracast.shared_correction.correction_file import (
    DamagedCorrectionFileError,
    shared_correction,
)
from pyracast.update_clock import in_pre_morning_quiet

from . import issue
from .background_admission import BackgroundKind, mark_background_served, may_claim_background
from .forecast_update_observation import observe
from .forecast_update_scope import (
    FORECAST_UPDATE_MAX_ATTEMPTS,
    CallKey,
    DueCall,
    UnassessableCallError,
    assess_single_call,
    eligible_call_issues,
    target_due_since,
)
from .inputs import (
    prepare_counterfactual_call,
    recorded_weather_inputs_match,
)
from .payloads import day_diagnostics
from .retrospective_throttle import live_work_open
from .runtime import lock_plant_for_forecast

logger = logging.getLogger(__name__)

MAX_ATTEMPTS = FORECAST_UPDATE_MAX_ATTEMPTS


class _PermanentRefusalError(Exception):
    def __init__(self, reason: ForecastUpdateRefusalReason, detail: str = "") -> None:
        super().__init__(detail or reason.value)
        self.reason = reason
        self.detail = detail[:200]


def ready_forward_forecast_updates(now: datetime) -> QuerySet[ForecastUpdateState]:
    return ForecastUpdateState.objects.filter(
        eligible_update_plant("plant__"),
        lane=ForecastUpdateLane.FORWARD,
    ).filter(
        (
            Q(status__in=(ForecastUpdateStatus.PENDING, ForecastUpdateStatus.RETRY))
            & Q(available_at__lte=now)
        )
        | (claimable(ForecastUpdateStatus.RUNNING, now) & Q(attempts__lt=MAX_ATTEMPTS)),
        Q(dispatched_at__isnull=True) | Q(dispatched_at__lte=now - DISPATCH_RESERVATION),
    )


def exhaust(row: ForecastUpdateState, cause: str, now: datetime) -> None:
    release(row)
    row.dispatched_at = None
    row.status = ForecastUpdateStatus.FAILED
    row.last_error = cause
    row.settled_at = now


def _claim_state(
    state_id: int, *, bypass_admission: bool = False
) -> tuple[ForecastUpdateState, UUID, Plant] | None:
    now = timezone.now()
    with transaction.atomic():
        row = (
            ForecastUpdateState.objects.select_for_update(of=("self",), skip_locked=True)
            .select_related("plant__region__tenant", "plant__current_configuration")
            .filter(
                eligible_update_plant("plant__"),
                pk=state_id,
            )
            .first()
        )
        if row is None:
            return None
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
                if (
                    in_pre_morning_quiet(now)
                    or live_work_open(now)
                    or not try_forward_update_lock()
                ):
                    return None
                if (
                    ForecastUpdateState.objects.filter(
                        eligible_update_plant("plant__"), lane=ForecastUpdateLane.FORWARD
                    )
                    .exclude(pk=row.pk)
                    .filter(holding(ForecastUpdateStatus.RUNNING, now))
                    .exists()
                ):
                    return None
            elif not may_claim_background(now, BackgroundKind.FORECAST_UPDATE, row.pk):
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


def _release_superseded(row: ForecastUpdateState, now: datetime) -> None:
    release(row)
    row.status = ForecastUpdateStatus.PENDING
    row.attempts = max(0, row.attempts - 1)
    row.available_at = now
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
            ):
                _release_superseded(row, now)
                if locked.forecast_updates_dirty_since is None:
                    Plant.objects.filter(pk=locked.pk).update(forecast_updates_dirty_since=now)
            elif live_due is None:
                if locked.forecast_updates_dirty_since is None:
                    row.delete()
                else:
                    _release_superseded(row, now)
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


def _require_correction_file() -> None:
    try:
        shared_correction()
    except (DamagedCorrectionFileError, OSError) as error:
        raise _PermanentRefusalError(
            ForecastUpdateRefusalReason.METHOD_ERROR, "correction_file"
        ) from error


def _days_of_version(version: str, inputs: MethodInput) -> dict[date, DayForecast]:
    if version == ForecastSeries.OPEN_BLEND_V5:
        _require_correction_file()
    output = issue.forecast(version, inputs)
    return {day.day: day for day in issue.checked_output(output, version, inputs.target_days).days}


def _computed_days(call_issues: list[MethodIssue], inputs: MethodInput) -> dict[int, DayForecast]:
    """The day of each issue by the version it was issued with."""
    by_version = {
        version: _days_of_version(version, inputs)
        for version in sorted({row.version for row in call_issues})
    }
    computed = {}
    for row in call_issues:
        day = by_version[row.version].get(row.target_date)
        if day is None:
            raise _PermanentRefusalError(ForecastUpdateRefusalReason.METHOD_ERROR, "missing_day")
        if day.status != "issued":
            raise _PermanentRefusalError(
                ForecastUpdateRefusalReason.INSUFFICIENT_HISTORY
                if day.status in ("short_meter_history", "short_analog_history")
                else ForecastUpdateRefusalReason.METHOD_ERROR,
                day.status,
            )
        computed[row.pk] = day
    return computed


def deliver_forecast_update(state_id: int, *, bypass_admission: bool = False) -> None:
    started = time.monotonic()
    claimed = _claim_state(state_id, bypass_admission=bypass_admission)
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
        if due is None:
            _clear_state(plant, state_id, token, claimed_fp)
            return

        if (
            state.target_call_fingerprint != due.target_call_fingerprint
            or state.target_issues != due.target_issues
        ):
            _clear_state(plant, state_id, token, claimed_fp)
            return
        weather_ids = _weather_ids(call_issues)
        rep = call_issues[0]
        zone = plant.region.timezone
        current_cap = due.capacity

        try:
            if history_start(rep.facts.history_from, current_cap) != history_start(
                rep.facts.history_from, rep.capacity
            ):
                raise _PermanentRefusalError(
                    ForecastUpdateRefusalReason.HISTORY_START_CHANGED, "history_start_changed"
                )

            cap_rows = capacity_rows(current_cap)
            if (
                plant.current_configuration is not None
                and (
                    refused_layout := layout_refusal(
                        cap_rows, plant.current_configuration.measurement_basis
                    )
                )
                is not None
            ):
                raise _PermanentRefusalError(
                    ForecastUpdateRefusalReason.LAYOUT_INCOMPATIBLE, refused_layout.value
                )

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

            max_meter_end, _ = local_day_bounds(min(due.target_days), zone)
            try:
                call, prepared = prepare_counterfactual_call(
                    rep,
                    capacity=current_cap,
                    incident_revision_ids=list(due.incident_revision_ids),
                    max_meter_end=max_meter_end,
                )
            except (KeyError, TypeError, ValueError, LookupError, DamagedStoredDataError) as exc:
                raise _PermanentRefusalError(
                    ForecastUpdateRefusalReason.INPUTS_MISMATCHED, type(exc).__name__
                ) from exc

            for target_issue in call_issues:
                if not recorded_weather_inputs_match(target_issue, prepared):
                    raise _PermanentRefusalError(
                        ForecastUpdateRefusalReason.INPUTS_MISMATCHED,
                        "weather_inputs_changed",
                    )
                if prepared.manifest.get("meter_withdrawal_ids") != target_issue.inputs.get(
                    "meter_withdrawal_ids"
                ):
                    raise _PermanentRefusalError(
                        ForecastUpdateRefusalReason.INPUTS_MISMATCHED,
                        "meter_withdrawals_changed",
                    )

            computed = _computed_days(call_issues, prepared.inputs)

            calculated_at = timezone.now()
            assembled: dict[
                int, tuple[dict[str, object], dict[str, object], dict[str, object]]
            ] = {}
            for target_issue in call_issues:
                day_result = computed[target_issue.pk]
                configuration = cast(PlantConfiguration, target_issue.configuration)
                values = issue.recorded_day_payloads(
                    call.site,
                    configuration,
                    prepared,
                    cap_rows,
                    day_result,
                    target_issue.version,
                    target_issue.issued_at,
                    target_issue.slot_at,
                )
                day_inputs = {
                    **prepared.manifest,
                    "target_runs": prepared.target_runs[target_issue.target_date.isoformat()],
                }
                elevations = prepared.elevations[target_issue.target_date.isoformat()]
                day_diag: dict[str, object] = {
                    "dropped_meter_intervals": prepared.dropped_meter,
                    "elevations_m": elevations,
                    "elevation_mismatch": any(
                        abs(val - call.site.plant.site.altitude_m) > 100
                        for val in elevations.values()
                    ),
                    **day_diagnostics(day_result),
                    "compute_seconds": time.monotonic() - started,
                }
                assembled[target_issue.pk] = (day_inputs, day_diag, values)
        except _PermanentRefusalError as refusal:
            _record_refusal(plant, state_id, token, claimed_fp, call_issues, due, refusal)
            return

        with _completion(
            plant, state_id, token, claimed_fp, expected=due, weather_ids=weather_ids
        ) as acquired:
            if acquired is None:
                return
            locked, state_row, now_commit = acquired
            if weather_ids and HostedRunWithdrawal.objects.filter(run_id__in=weather_ids).exists():
                _write_refusal_locked(
                    locked,
                    state_row,
                    call_issues,
                    due,
                    reason=ForecastUpdateRefusalReason.WEATHER_WITHDRAWN,
                    detail="weather_withdrawn",
                    now=now_commit,
                )
                return

            committed_at = max(now_commit, calculated_at)
            written = 0
            for target_issue in call_issues:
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
                day_inputs, day_diag, values = assembled[target_issue.pk]
                MethodIssueVersion.objects.create(
                    issue=target_issue,
                    plant=locked,
                    capacity=current_cap,
                    version_number=next_version,
                    call_fingerprint=due.target_call_fingerprint,
                    day_fingerprint=due.day_fingerprints[target_issue.target_date],
                    incident_revision_ids=list(due.incident_revision_ids),
                    reason=due.reason,
                    calculated_at=calculated_at,
                    committed_at=committed_at,
                    inputs=day_inputs,
                    diagnostics=day_diag,
                    payloads=values["payloads"],
                    steps=values["steps"],
                    stages=values.get("stages"),
                )
                written += 1

            lane_used = state_row.lane
            state_row.delete()
            if lane_used == ForecastUpdateLane.BACKGROUND:
                mark_background_served(locked.pk, committed_at)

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
