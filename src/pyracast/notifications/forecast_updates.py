import logging
from collections.abc import Callable, Collection, Mapping
from dataclasses import dataclass
from datetime import date, datetime
from typing import cast

from django.db import DatabaseError, InterfaceError, connection, transaction
from django.db.models import Q

from pyracast.background.failures import log_failure
from pyracast.background.lease import held
from pyracast.method_forecasts import forecast_update_scope
from pyracast.method_forecasts.forecast_update_scope import (
    FORECAST_UPDATE_MAX_ATTEMPTS,
    CallKey,
    call_key_for_issue,
)
from pyracast.notifications.models import ForecastMailUpdateStatus, NotificationDelivery
from pyracast.notifications.reminder_slot import days_to_carry
from pyracast.notifications.send_window import may_wait, wait_cutoff
from pyracast.plants.issue_choice import Chosen
from pyracast.plants.issued_forecasts import Issued
from pyracast.plants.models import (
    ForecastUpdateState,
    ForecastUpdateStatus,
    Plant,
    PlantConfiguration,
    plant_is_update_eligible,
)

logger = logging.getLogger(__name__)
FORECAST_UPDATE_CHECK_FAILED = "notification_forecast_update_check_failed"
FORECAST_UPDATE_STATUS_FAILED = "notification_forecast_update_status_failed"
_OPEN_WAIT_STATUSES = (
    ForecastUpdateStatus.PENDING,
    ForecastUpdateStatus.RUNNING,
    ForecastUpdateStatus.RETRY,
)


def _transaction_unusable() -> bool:
    return (
        connection.closed_in_transaction
        or connection.needs_rollback
        or connection.connection is None
        or not connection.is_usable()
    )


@dataclass(frozen=True, slots=True)
class _CallState:
    status: str
    waits: bool


def _state_rows_by_key(
    plant_id: int, keys: Collection[CallKey]
) -> dict[CallKey, ForecastUpdateState]:
    key_filter = Q()
    for key in keys:
        key_filter |= Q(
            reference_at=key.reference_at,
            slot_at=key.slot_at,
            call_scope=key.call_scope,
        )
    return {
        CallKey(row.reference_at, row.slot_at, row.call_scope): row
        for row in ForecastUpdateState.objects.filter(plant_id=plant_id).filter(key_filter)
    }


def _row_covers_issue(row: ForecastUpdateState, issue_id: int) -> bool:
    return any(
        isinstance(item, list) and item and item[0] == issue_id for item in row.target_issues
    )


def _classify_state_row(
    row: ForecastUpdateState,
    now: datetime,
    effective_deadline: datetime | None,
) -> _CallState:
    # The hourly attempts after the limit never hold a mail back until one is under way.
    if row.attempts >= FORECAST_UPDATE_MAX_ATTEMPTS and not held(
        row, ForecastUpdateStatus.RUNNING, now
    ):
        return _CallState(ForecastMailUpdateStatus.FAILED, waits=False)
    if row.status == ForecastUpdateStatus.PENDING:
        pending_waits = (
            effective_deadline is not None
            and now < effective_deadline
            and row.available_at < effective_deadline
        )
        return _CallState(ForecastMailUpdateStatus.UPDATING, waits=pending_waits)
    if row.status == ForecastUpdateStatus.RUNNING:
        return _CallState(
            ForecastMailUpdateStatus.UPDATING,
            waits=effective_deadline is not None and now < effective_deadline,
        )
    if row.status == ForecastUpdateStatus.RETRY:
        retry_waits = (
            effective_deadline is not None
            and now < effective_deadline
            and row.available_at < effective_deadline
        )
        return _CallState(ForecastMailUpdateStatus.FAILED, waits=retry_waits)
    return _CallState(ForecastMailUpdateStatus.FAILED, waits=False)


def _assess_days(
    plant: Plant,
    days: Mapping[date, Chosen | Issued],
    now: datetime,
    effective_deadline: datetime | None,
    *,
    preloaded_states: Mapping[CallKey, ForecastUpdateState] | None = None,
) -> dict[date, _CallState]:
    day_entries: dict[date, tuple[int, CallKey]] = {}
    for target_date, selected in days.items():
        issue = selected.issue
        if issue is None or issue.pk is None:
            continue
        zone = cast(PlantConfiguration, issue.configuration).timezone
        day_entries[target_date] = (issue.pk, call_key_for_issue(issue, zone))
    if not day_entries:
        return {}

    selected_keys = tuple(dict.fromkeys(key for _, key in day_entries.values()))
    states = (
        preloaded_states
        if preloaded_states is not None
        else _state_rows_by_key(plant.pk, selected_keys)
    )
    by_key: dict[CallKey, _CallState] = {}

    if not plant_is_update_eligible(plant):
        dirty = plant.forecast_updates_dirty_since is not None
        return {
            target_date: _CallState(
                ForecastMailUpdateStatus.FAILED
                if (
                    dirty
                    or ((row := states.get(key)) is not None and _row_covers_issue(row, issue_id))
                )
                else "",
                waits=False,
            )
            for target_date, (issue_id, key) in day_entries.items()
        }

    if plant.forecast_updates_dirty_since is not None:
        assessment = forecast_update_scope.assess_plant_calls(plant, now, call_keys=selected_keys)
        due_by_key = {item.call_key: item for item in assessment.due}
        refused_keys = {
            *assessment.retained_refused,
            *(item.call_key for item in assessment.refused),
        }
        can_wait = effective_deadline is not None and now < effective_deadline
        for key in selected_keys:
            if key in assessment.unassessable or key in refused_keys:
                by_key[key] = _CallState(ForecastMailUpdateStatus.FAILED, waits=False)
            elif (due := due_by_key.get(key)) is not None:
                row = states.get(key)
                if (
                    row is not None
                    and row.target_call_fingerprint == due.target_call_fingerprint
                    and row.target_issues == due.target_issues
                ):
                    by_key[key] = _classify_state_row(row, now, effective_deadline)
                else:
                    by_key[key] = _CallState(ForecastMailUpdateStatus.UPDATING, waits=can_wait)
            else:
                by_key[key] = _CallState("", waits=False)
        return {target_date: by_key[key] for target_date, (_, key) in day_entries.items()}

    return {
        target_date: (
            _classify_state_row(row, now, effective_deadline)
            if (row := states.get(key)) is not None and _row_covers_issue(row, issue_id)
            else _CallState("", waits=False)
        )
        for target_date, (issue_id, key) in day_entries.items()
    }


def forecast_update_statuses(
    plant: Plant,
    days: Mapping[date, Chosen | Issued],
    now: datetime,
) -> dict[date, str]:
    return {
        target_date: state.status
        for target_date, state in _assess_days(plant, days, now, None).items()
    }


def safe_forecast_update_waiting(
    delivery: NotificationDelivery,
    plant: Plant,
    days: Mapping[date, Chosen | Issued] | None,
    now: datetime,
    *,
    outages_read: bool = True,
    on_unread: Callable[[], None] = lambda: None,
) -> bool:
    """A check that fails holds nothing back; `on_unread` learns that the database refused it."""
    if not may_wait(delivery, now) or not plant_is_update_eligible(plant):
        return False
    if not outages_read and plant.forecast_updates_dirty_since is not None:
        return False
    try:
        with transaction.atomic():
            preloaded: dict[CallKey, ForecastUpdateState] | None = None
            if days is None:
                if plant.forecast_updates_dirty_since is None:
                    preloaded = {
                        CallKey(row.reference_at, row.slot_at, row.call_scope): row
                        for row in ForecastUpdateState.objects.filter(
                            plant_id=plant.pk, status__in=_OPEN_WAIT_STATUSES
                        )
                    }
                    if not preloaded:
                        return False
                # A correction under way can end a day's provisional state.
                resolved_days: Mapping[date, Chosen | Issued] = days_to_carry(
                    delivery, plant.pk, now
                )
            else:
                resolved_days = days
            effective_deadline = min(delivery.preparation_deadline, wait_cutoff(delivery))
            return any(
                state.waits
                for state in _assess_days(
                    plant,
                    resolved_days,
                    now,
                    effective_deadline,
                    preloaded_states=preloaded,
                ).values()
            )
    except Exception as error:
        if isinstance(error, InterfaceError) or _transaction_unusable():
            raise
        log_failure(
            logger,
            FORECAST_UPDATE_CHECK_FAILED,
            error,
            delivery_id=delivery.pk,
            plant_id=plant.pk,
        )
        if isinstance(error, DatabaseError):
            on_unread()
        return False


def safe_forecast_update_statuses(
    delivery: NotificationDelivery,
    plant: Plant | None,
    days: Mapping[date, Chosen | Issued],
    now: datetime,
    *,
    outages_read: bool = True,
) -> dict[date, str]:
    """Without `outages_read` nobody can tell what a changed record asks for: not updated."""
    failed: dict[date, str] = {
        target_date: ForecastMailUpdateStatus.FAILED
        for target_date, selected in days.items()
        if selected.issue is not None and selected.issue.pk is not None
    }
    if plant is None or not failed:
        return {}
    if not outages_read and plant.forecast_updates_dirty_since is not None:
        return failed
    try:
        with transaction.atomic():
            return forecast_update_statuses(plant, days, now)
    except Exception as error:
        if isinstance(error, InterfaceError) or _transaction_unusable():
            raise
        log_failure(
            logger,
            FORECAST_UPDATE_STATUS_FAILED,
            error,
            delivery_id=delivery.pk,
            plant_id=plant.pk,
        )
        return failed
