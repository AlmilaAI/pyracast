from datetime import datetime, timedelta

from django.db.models import Q

from pyracast.background.lease import release
from pyracast.plants.plan_source import GateWindow, MarketGate, gate_window

from . import update_assessment
from .eligibility import region_can_notify
from .models import (
    ForecastUpdateMailReason as Reason,
)
from .models import (
    NotificationDelivery,
)
from .models import (
    NotificationDeliveryError as Error,
)
from .models import (
    NotificationDeliveryStatus as Status,
)
from .operations import list_refusal
from .preparation import discard_freeze
from .recipients import (
    delivery_addresses,
    freeze_recipients,
    narrow_recipients,
    recipient_key,
    recipient_keys,
    resolve,
    without_paused,
)
from .send_window import (
    PREPARATION_GRACE,
    RECHECK,
    can_open_gate_send,
    delivery_closed,
    last_safe_dispatch_at,
    update_due_at,
)
from .update_assessment import Assessment, current_assessment_key

WAITING = (Status.PENDING, Status.RETRY)
PARKED = (
    Reason.UNCOMPARABLE_PREDECESSOR,
    Reason.NO_LONGER_MATERIAL,
)


def locked_deliveries(condition: Q) -> list[NotificationDelivery]:
    return list(
        NotificationDelivery.objects.select_for_update(of=("self",))
        .select_related("schedule__region__tenant")
        .defer("prepared_message")
        .filter(condition)
        .order_by("pk")
    )


def window_for(delivery: NotificationDelivery) -> GateWindow:
    if delivery.target_date is None:
        raise ValueError("A market gate requires a target date.")
    return gate_window(MarketGate(delivery.gate), delivery.target_date)


def assess_delivery(delivery: NotificationDelivery, now: datetime) -> Assessment | None:
    evidence = current_assessment_key(delivery.schedule, window_for(delivery), now)
    return update_assessment.compare_mailed_days(evidence) if evidence else None


def may_follow(ended: NotificationDelivery, assessment: Assessment) -> bool:
    """Whether the gate of an ended update takes this change: one it did not carry itself."""
    changed = assessment.changed_at
    if changed is None or ended.source_changed_at is None:
        return False
    return ended.pk == assessment.key.anchor_id or changed > ended.source_changed_at


def _in_flight(rows: list[NotificationDelivery], revision: int) -> bool:
    return any(
        row.region_revision == revision
        and row.status == Status.SENDING
        and row.transmit_started_at is not None
        for row in rows
    )


def skip_update(row: NotificationDelivery, reason: str, error: str = "") -> None:
    row.update_decision_reason = reason
    row.last_error = error
    row.status = Status.SKIPPED
    release(row)
    row.save()


def close_update(row: NotificationDelivery, now: datetime) -> None:
    if row.update_decision_reason in PARKED:
        skip_update(row, row.update_decision_reason)
        return
    region = row.schedule.region
    approved_at = region.approved_at
    cutoff = row.cutoff_at or row.scheduled_for
    if (
        approved_at is None
        or cutoff < approved_at
        or not region_can_notify(region, row.region_revision, now)
    ):
        skip_update(row, "", Error.SCHEDULE_OR_AUTHORITY_CHANGED)
        return
    if not row.schedule.enabled:
        skip_update(row, "", Error.CANCELLED_BY_SETTINGS_CHANGE)
        return
    skip_update(row, Reason.CUTOFF_PASSED, Error.MISSED_SCHEDULE)


def defer_before_marker(row: NotificationDelivery, available_at: datetime) -> None:
    release(row)
    row.interrupted_attempts = 0
    row.available_at = available_at
    row.status = Status.FAILED if delivery_closed(row, available_at) else Status.RETRY
    row.save()


def _intersect(row: NotificationDelivery, anchor: NotificationDelivery, limit: int) -> None:
    current = resolve(row.schedule)
    keys = recipient_keys(current.addresses)
    revoked = set(row.recipient_rows.filter(revoked=True).values_list("key", flat=True))
    permitted = [
        a
        for a in delivery_addresses(anchor)
        if recipient_key(a) in keys and recipient_key(a) not in revoked
    ]
    addresses = without_paused(permitted, current.paused)
    row.recipient_rows.filter(revoked=False).delete()
    if refusal := list_refusal(current, limit) or ("" if addresses else Error.NO_RECIPIENTS):
        skip_update(row, "", refusal)
    else:
        freeze_recipients(row, addresses)


def _narrow(row: NotificationDelivery, limit: int) -> None:
    current = resolve(row.schedule)
    addresses = narrow_recipients(row, current.addresses, paused=current.paused)
    if refusal := list_refusal(current, limit) or ("" if addresses else Error.NO_RECIPIENTS):
        skip_update(row, "", refusal)


def _park(
    row: NotificationDelivery,
    anchor: NotificationDelivery,
    reason: str,
    window: GateWindow,
    limit: int,
) -> None:
    discard_freeze(row)
    advanced = row.predecessor_id != anchor.pk
    reason = reason or Reason.NO_LONGER_MATERIAL
    row.update_decision_reason = reason
    if advanced:
        row.predecessor = anchor
    row.available_at = window.cutoff_at + timedelta(seconds=1)
    if row.status == Status.SENDING:
        release(row)
        row.status = Status.RETRY
    row.save()
    if advanced:
        _intersect(row, anchor, limit)


def reconcile_delivery(
    row: NotificationDelivery,
    rows: list[NotificationDelivery],
    assessment: Assessment,
    now: datetime,
    limit: int,
    *,
    restored: bool = False,
) -> bool:
    """Apply one verified decision. Only a due, uncovered row may continue to handoff."""
    window = window_for(row)
    anchor = next(item for item in rows if item.pk == assessment.key.anchor_id)
    new = row.pk is None
    advanced = row.predecessor_id != anchor.pk
    parked = row.update_decision_reason in PARKED
    backoff = (
        row.status == Status.RETRY
        and bool(row.last_error)
        and now < row.available_at <= window.cutoff_at
    )
    changed = assessment.changed_at
    if changed is None and not new:
        if not backoff:
            _park(row, anchor, assessment.reason, window, limit)
        return False

    source = changed or now
    safe = last_safe_dispatch_at(window)
    due = update_due_at(window, source)
    if advanced or row.scheduled_for != due:
        discard_freeze(row)
    row.scheduled_for = due
    row.preparation_deadline = min(due + PREPARATION_GRACE, safe)
    row.source_changed_at = source
    if restored:
        row.predecessor = anchor
        skip_update(row, Reason.RESTORED)
        return False
    if assessment.reason:
        _park(row, anchor, assessment.reason, window, limit)
        return False
    row.predecessor = anchor
    if (new or advanced or parked) and not can_open_gate_send(window, source, now):
        row.available_at = now
        skip_update(row, Reason.AFTER_LAST_SAFE_DISPATCH)
        return False
    # Reopening a zero-attempt parked row for a new change clears any stale pre-claim deferral.
    if parked and row.attempts == 0 and row.status == Status.RETRY:
        row.status = Status.PENDING
        row.last_error = ""
    in_flight = _in_flight(rows, row.region_revision)
    row.update_decision_reason = Reason.DEFERRED_FOR_HANDOFF if in_flight else ""
    available = min(now + RECHECK, window.cutoff_at) if in_flight else due
    ready = not in_flight and now >= due and not backoff
    sending = row.status == Status.SENDING
    if not sending:
        row.available_at = max(row.available_at, available) if backoff else available
    row.save()
    if advanced:
        _intersect(row, anchor, limit)
    elif parked:
        _narrow(row, limit)
    if row.status == Status.SKIPPED:
        return False
    if sending and not ready:
        defer_before_marker(row, available)
    return ready
