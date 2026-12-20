import logging
import time
from datetime import datetime, timedelta
from typing import cast
from uuid import UUID
from zoneinfo import ZoneInfo

from django.db import transaction
from django.db.models import Q, QuerySet
from django.utils import timezone

from pyracast.background.admission import try_forward_update_lock
from pyracast.background.deadlines import DISPATCH_RESERVATION, LEASE
from pyracast.background.failures import log_failure
from pyracast.background.lease import claimable, holding, owns, release, take
from pyracast.forecasts.faults import DamagedStoredDataError
from pyracast.hosted_weather.models import HostedRun, HostedRunWithdrawal
from pyracast.incidents.evidence import IncidentEvidence, pinned_incidents
from pyracast.irradiance import local_day_bounds
from pyracast.plants.capacity import capacity_rows, history_start
from pyracast.plants.layout import layout_refusal
from pyracast.plants.models import (
    ForecastUpdateLane,
    ForecastUpdateRefusalReason,
    ForecastUpdateState,
    ForecastUpdateStatus,
    MethodIssue,
    MethodIssueRefusal,
    MethodIssueVersion,
    Plant,
    PlantConfiguration,
    active_plant,
)
from pyracast.regions.models import approved_at_current_revision
from pyracast.update_clock import in_pre_morning_quiet

from . import issue
from .background_admission import BackgroundKind, mark_background_served, may_claim_background
from .forecast_update_scope import (
    FORECAST_UPDATE_MAX_ATTEMPTS,
    CallKey,
    DueCall,
    assess_plant_due_calls,
    eligible_call_issues,
    plant_is_update_eligible,
)
from .inputs import (
    has_complete_pre_exclusion_meter_pin,
    outage_records_known_at,
    recorded_call,
    recorded_weather_inputs_match,
)
from .payloads import day_diagnostics
from .replay_reads import _covers, _stops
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
        active_plant("plant__"),
        approved_at_current_revision("plant__region__"),
        lane=ForecastUpdateLane.FORWARD,
    ).filter(
        (
            Q(status__in=(ForecastUpdateStatus.PENDING, ForecastUpdateStatus.RETRY))
            & Q(available_at__lte=now)
        )
        | (claimable(ForecastUpdateStatus.RUNNING, now) & Q(attempts__lt=MAX_ATTEMPTS)),
        Q(dispatched_at__isnull=True) | Q(dispatched_at__lte=now - DISPATCH_RESERVATION),
    )


def _claim_state(
    state_id: int, *, bypass_admission: bool = False
) -> tuple[ForecastUpdateState, UUID, Plant] | None:
    now = timezone.now()
    with transaction.atomic():
        row = (
            ForecastUpdateState.objects.select_for_update(of=("self",), skip_locked=True)
            .select_related("plant__region", "plant__current_configuration")
            .filter(
                active_plant("plant__"),
                approved_at_current_revision("plant__region__"),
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
            release(row)
            row.status = ForecastUpdateStatus.FAILED
            row.dispatched_at = None
            row.last_error = row.last_error or "lease_expired"
            row.settled_at = now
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
                    ForecastUpdateState.objects.filter(lane=ForecastUpdateLane.FORWARD)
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
        return row, token, row.plant


def _stops_at_slot(row: MethodIssue) -> tuple[IncidentEvidence, ...]:
    call = recorded_call(row)
    records = (
        outage_records_known_at(call.site, call.window.cutoff, meter_known_by=call.meter_known_by)
        if call.incident_revision_ids is None
        else pinned_incidents(row.plant_id, call.incident_revision_ids)
    )
    return _stops(records)


def _current_due_for_key(plant: Plant, key: CallKey, now: datetime) -> DueCall | None:
    for item in assess_plant_due_calls(plant, now):
        if item.call_key == key:
            return item
    return None


def _release_superseded(row: ForecastUpdateState, now: datetime) -> None:
    release(row)
    row.status = ForecastUpdateStatus.PENDING
    row.attempts = 0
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
    now: datetime,
) -> None:
    release(row)
    target_changed = live_due.target_call_fingerprint != claimed_fp
    row.status = ForecastUpdateStatus.PENDING
    row.attempts = 0 if target_changed else max(0, row.attempts - 1)
    row.target_call_fingerprint = live_due.target_call_fingerprint
    row.lane = live_due.lane
    row.priority_band = live_due.priority_band
    row.focus_date = live_due.focus_date
    row.automatic_candidate = live_due.automatic_candidate
    if target_changed and live_due.due_since is not None:
        row.due_since = live_due.due_since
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
            "lane",
            "priority_band",
            "focus_date",
            "automatic_candidate",
            "due_since",
            "available_at",
            "dispatched_at",
            "last_error",
            "settled_at",
        )
    )


def _clear_state(plant: Plant, state_id: int, token: UUID, claimed_fp: str) -> None:
    now = timezone.now()
    with transaction.atomic():
        locked = lock_plant_for_forecast(plant.region.tenant_id, plant.region_id, plant.pk)
        if locked is None:
            return
        row = ForecastUpdateState.objects.select_for_update().filter(pk=state_id).first()
        if row is None or row.lease_token != token or row.status != ForecastUpdateStatus.RUNNING:
            return
        if (
            row.target_call_fingerprint != claimed_fp
            or locked.forecast_updates_dirty_since is not None
        ):
            _release_superseded(row, now)
            return
        row.delete()


def _record_refusal(
    plant: Plant,
    state_id: int,
    token: UUID,
    claimed_fp: str,
    call_issues: list[MethodIssue],
    due: DueCall,
    refusal: _PermanentRefusalError,
) -> None:
    now = timezone.now()
    with transaction.atomic():
        locked = lock_plant_for_forecast(plant.region.tenant_id, plant.region_id, plant.pk)
        if locked is None:
            return
        row = ForecastUpdateState.objects.select_for_update().filter(pk=state_id).first()
        if row is None or not owns(row, token, ForecastUpdateStatus.RUNNING, now):
            return
        if row.target_call_fingerprint != claimed_fp:
            _release_superseded(row, now)
            return
        if not plant_is_update_eligible(locked):
            row.delete()
            return
        live_due = _current_due_for_key(locked, due.call_key, now)
        if live_due is None:
            row.delete()
            return
        if not _due_matches(due, live_due):
            _reschedule_stale(row, live_due, claimed_fp=claimed_fp, now=now)
            return

        for target_issue in call_issues:
            MethodIssueRefusal.objects.get_or_create(
                issue=target_issue,
                call_fingerprint=due.target_call_fingerprint,
                day_fingerprint=due.day_fingerprints[target_issue.target_date],
                defaults={
                    "plant": locked,
                    "reason": refusal.reason,
                    "detail": refusal.detail,
                    "recorded_at": now,
                },
            )
        release(row)
        row.status = ForecastUpdateStatus.REFUSED
        row.last_error = refusal.reason.value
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
    logger.warning(
        "forecast_update_refused plant_id=%s call_scope=%s slot_at=%s reason=%s detail=%s",
        plant.pk,
        due.call_key.call_scope,
        due.call_key.slot_at.isoformat(),
        refusal.reason.value,
        refusal.detail,
    )


def _record_transient_failure(
    plant: Plant, state_id: int, token: UUID, claimed_fp: str, error: Exception
) -> None:
    now = timezone.now()
    with transaction.atomic():
        locked = lock_plant_for_forecast(plant.region.tenant_id, plant.region_id, plant.pk)
        if locked is None:
            return
        row = ForecastUpdateState.objects.select_for_update().filter(pk=state_id).first()
        if row is None or row.lease_token != token or row.status != ForecastUpdateStatus.RUNNING:
            return
        if row.target_call_fingerprint != claimed_fp:
            _release_superseded(row, now)
            return
        release(row)
        row.last_error = type(error).__name__[:200]
        row.dispatched_at = None
        if row.attempts >= MAX_ATTEMPTS:
            row.status = ForecastUpdateStatus.FAILED
            row.settled_at = now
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


def deliver_forecast_update(state_id: int, *, bypass_admission: bool = False) -> None:
    started = time.monotonic()
    claimed = _claim_state(state_id, bypass_admission=bypass_admission)
    if claimed is None:
        return
    state, token, plant = claimed
    claimed_fp = state.target_call_fingerprint
    key = CallKey(state.reference_at, state.slot_at, state.call_scope)
    now = timezone.now()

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

            weather_ids = {
                int(run_id)
                for target_issue in call_issues
                if isinstance(target_issue.inputs, dict)
                for run_id in target_issue.inputs.get("weather_ids", ())
            }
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
                call = recorded_call(rep, capacity=current_cap)
                call_records = pinned_incidents(plant.pk, list(due.incident_revision_ids))
                if not has_complete_pre_exclusion_meter_pin(rep) and not _covers(
                    _stops(call_records), _stops_at_slot(rep), call.window
                ):
                    raise _PermanentRefusalError(
                        ForecastUpdateRefusalReason.INPUTS_MISMATCHED, "incomplete_meter_pin"
                    )
                prepared = call.prepare(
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
                if "meter_withdrawal_ids" in target_issue.inputs and (
                    prepared.manifest.get("meter_withdrawal_ids")
                    != target_issue.inputs.get("meter_withdrawal_ids")
                ):
                    raise _PermanentRefusalError(
                        ForecastUpdateRefusalReason.INPUTS_MISMATCHED,
                        "meter_withdrawals_changed",
                    )

            output = issue.checked_output(
                issue.forecast(rep.version, prepared.inputs),
                rep.version,
                prepared.inputs.target_days,
            )
            by_day = {day.day: day for day in output.days}
            for target_issue in call_issues:
                day_result = by_day.get(target_issue.target_date)
                if day_result is None or day_result.status != "issued":
                    detail = "missing_day" if day_result is None else day_result.status
                    reason = (
                        ForecastUpdateRefusalReason.INSUFFICIENT_HISTORY
                        if day_result is not None
                        and day_result.status in ("short_meter_history", "short_analog_history")
                        else ForecastUpdateRefusalReason.METHOD_ERROR
                    )
                    raise _PermanentRefusalError(reason, detail)

            calculated_at = timezone.now()
            assembled: dict[
                int, tuple[dict[str, object], dict[str, object], dict[str, object]]
            ] = {}
            for target_issue in call_issues:
                day_result = by_day[target_issue.target_date]
                configuration = cast(PlantConfiguration, target_issue.configuration)
                values = issue.recorded_day_payloads(
                    call.site,
                    configuration,
                    prepared,
                    cap_rows,
                    day_result,
                    rep.version,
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

        # Conditional publish under lock_plant_for_forecast.
        with transaction.atomic():
            locked = lock_plant_for_forecast(plant.region.tenant_id, plant.region_id, plant.pk)
            if locked is None:
                return
            state_row = ForecastUpdateState.objects.select_for_update().filter(pk=state_id).first()
            now_commit = timezone.now()
            if state_row is None or not owns(
                state_row, token, ForecastUpdateStatus.RUNNING, now_commit
            ):
                return
            if state_row.target_call_fingerprint != claimed_fp:
                _release_superseded(state_row, now_commit)
                return
            if not plant_is_update_eligible(locked):
                state_row.delete()
                return
            live_due = _current_due_for_key(locked, key, now_commit)
            if live_due is None:
                state_row.delete()
                return
            if not _due_matches(due, live_due):
                _reschedule_stale(state_row, live_due, claimed_fp=claimed_fp, now=now_commit)
                logger.info(
                    "forecast_update_stale_discarded plant_id=%s call_scope=%s slot_at=%s",
                    locked.pk,
                    key.call_scope,
                    key.slot_at.isoformat(),
                )
                return

            if weather_ids and HostedRunWithdrawal.objects.filter(run_id__in=weather_ids).exists():
                for target_issue in call_issues:
                    MethodIssueRefusal.objects.get_or_create(
                        issue=target_issue,
                        call_fingerprint=due.target_call_fingerprint,
                        day_fingerprint=due.day_fingerprints[target_issue.target_date],
                        defaults={
                            "plant": locked,
                            "reason": ForecastUpdateRefusalReason.WEATHER_WITHDRAWN,
                            "detail": "weather_withdrawn",
                            "recorded_at": now_commit,
                        },
                    )
                release(state_row)
                state_row.status = ForecastUpdateStatus.REFUSED
                state_row.last_error = ForecastUpdateRefusalReason.WEATHER_WITHDRAWN.value
                state_row.settled_at = now_commit
                state_row.dispatched_at = None
                state_row.save(
                    update_fields=(
                        "status",
                        "lease_token",
                        "lease_expires_at",
                        "last_error",
                        "settled_at",
                        "dispatched_at",
                    )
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
        _record_transient_failure(plant, state_id, token, claimed_fp, error)
