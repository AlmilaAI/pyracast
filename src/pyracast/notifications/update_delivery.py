from datetime import date, datetime, timedelta
from typing import cast
from zoneinfo import ZoneInfo

from django.db.models import F, Q, Subquery

from pyracast.background.lease import release
from pyracast.background.retry_policy import MAIL
from pyracast.json_transforms import KT
from pyracast.local_time import local_slot
from pyracast.plants.plan_source import GateWindow, MarketGate, gate_window

from . import update_assessment
from .eligibility import region_can_notify
from .models import (
    ForecastUpdateMailReason as Reason,
)
from .models import (
    NotificationDelivery,
    PreparedMessageFormat,
    ReminderSchedule,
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
    Reason.AMBIGUOUS_PREDECESSOR,
    Reason.UNCOMPARABLE_PREDECESSOR,
    Reason.NO_LONGER_MATERIAL,
    Reason.COVERED_BY_REGULAR_SLOT,
)


def locked_deliveries(condition: Q) -> list[NotificationDelivery]:
    return list(
        NotificationDelivery.objects.select_for_update(of=("self",))
        .select_related("schedule__region__tenant")
        .defer("prepared_message")
        .filter(condition)
        .annotate(message_format=KT("prepared_message__format"))
        .order_by("pk")
    )


def window_for(delivery: NotificationDelivery) -> GateWindow:
    if delivery.target_date is None:
        raise ValueError("A market gate requires a target date.")
    return gate_window(MarketGate(delivery.gate), delivery.target_date)


def assess_delivery(delivery: NotificationDelivery, now: datetime) -> Assessment | None:
    evidence = current_assessment_key(delivery.schedule, window_for(delivery), now)
    return update_assessment.compare_tomorrow_figure(evidence) if evidence else None


def regular_slot_coverage(
    schedule: ReminderSchedule, rows: list[NotificationDelivery], window: GateWindow, now: datetime
) -> tuple[str, datetime] | None:
    region = schedule.region
    safe = last_safe_dispatch_at(window)
    day = window.target_date - timedelta(days=1)
    zone = ZoneInfo(region.timezone)
    created = set()
    wake: list[datetime] = []
    for row in rows:
        if not row.is_update:
            if row.scheduled_for.astimezone(zone).date() != day:
                continue
            created.add(row.scheduled_for)
        if row.region_revision != region.approved_revision or row.scheduled_for > window.cutoff_at:
            continue
        if row.status == Status.SENDING and row.transmit_started_at is not None:
            return Reason.DEFERRED_FOR_REGULAR_HANDOFF, min(now + RECHECK, window.cutoff_at)
        if row.is_update or getattr(row, "message_format", None) == PreparedMessageFormat.PLAIN:
            continue
        if row.status in (Status.PENDING, Status.SENDING) or (
            row.status == Status.RETRY
            and row.available_at <= window.cutoff_at
            and not MAIL.exhausted(row.attempts)
        ):
            wake.append(row.available_at)
    if now >= safe:
        return None
    opens = max(schedule.effective_from, region.approved_at or schedule.effective_from)
    wake.extend(
        s
        for clock in schedule.times
        if (s := local_slot(day, clock, zone)) is not None
        and opens <= s <= safe
        and s not in created
    )
    if not wake:
        return None
    return Reason.DEFERRED_FOR_REGULAR_SLOT, min(safe, max(min(wake), now + RECHECK))


def skip_update(row: NotificationDelivery, reason: str, error: str = "") -> None:
    row.update_decision_reason = reason
    row.last_error = error
    row.status = Status.SKIPPED
    release(row)
    row.save()


def _regular_coverage_outcome(row: NotificationDelivery, cutoff: datetime, now: datetime) -> str:
    predecessor_id = cast(int, row.predecessor_id)
    target_date = cast(date, row.target_date)
    predecessor_marker = Subquery(
        NotificationDelivery.objects.filter(pk=predecessor_id).values("transmit_started_at")[:1]
    )
    statuses = set(
        NotificationDelivery.objects.filter(
            schedule_id=row.schedule_id,
            region_revision=row.region_revision,
            gate="",
            snapshot_id__isnull=True,
            method_issue__target_date=target_date,
            forecast_complete=True,
            prepared_at__gt=row.source_changed_at,
            transmit_started_at__lte=cutoff,
        )
        .filter(Q(status=Status.SENT) | Q(status=Status.SENDING, lease_expires_at__gt=now))
        .exclude(pk=predecessor_id)
        .annotate(predecessor_marker=predecessor_marker)
        .filter(
            Q(predecessor_marker__isnull=True)
            | Q(transmit_started_at__gt=F("predecessor_marker"))
            | Q(transmit_started_at=F("predecessor_marker"), pk__gt=predecessor_id)
        )
        .values_list("status", flat=True)
    )
    if Status.SENT in statuses:
        return "sent"
    if Status.SENDING in statuses:
        return "sending"
    return ""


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
        or not region_can_notify(region, row.region_revision)
    ):
        skip_update(row, "", Error.SCHEDULE_OR_AUTHORITY_CHANGED)
        return
    if not row.schedule.enabled:
        skip_update(row, "", Error.CANCELLED_BY_SETTINGS_CHANGE)
        return
    outcome = _regular_coverage_outcome(row, cutoff, now)
    if outcome == "sent":
        skip_update(row, Reason.COVERED_BY_REGULAR_SLOT)
        return
    if outcome == "sending":
        return
    skip_update(row, Reason.CUTOFF_PASSED, Error.MISSED_SCHEDULE)


def defer_before_marker(row: NotificationDelivery, available_at: datetime) -> None:
    release(row)
    row.available_at = available_at
    row.status = (
        Status.FAILED
        if MAIL.exhausted(row.attempts) or delivery_closed(row, available_at)
        else Status.RETRY
    )
    row.save()


def _intersect(row: NotificationDelivery, anchor: NotificationDelivery, limit: int) -> None:
    current = resolve(row.schedule)
    keys = recipient_keys(current.addresses)
    revoked = set(row.recipient_rows.filter(revoked=True).values_list("key", flat=True))
    addresses = [
        a
        for a in delivery_addresses(anchor)
        if recipient_key(a) in keys and recipient_key(a) not in revoked
    ]
    row.recipient_rows.filter(revoked=False).delete()
    if refusal := list_refusal(current, limit) or ("" if addresses else Error.NO_RECIPIENTS):
        skip_update(row, "", refusal)
    else:
        freeze_recipients(row, addresses)


def _narrow(row: NotificationDelivery, limit: int) -> None:
    current = resolve(row.schedule)
    addresses = narrow_recipients(row, current.addresses)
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
    if not reason:
        reason = (
            Reason.COVERED_BY_REGULAR_SLOT
            if (advanced and not anchor.is_update)
            or row.update_decision_reason == Reason.COVERED_BY_REGULAR_SLOT
            else Reason.NO_LONGER_MATERIAL
        )
    if MAIL.exhausted(row.attempts):
        skip_update(row, reason)
        return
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
    due = update_due_at(window, source)
    safe = last_safe_dispatch_at(window)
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
    coverage = regular_slot_coverage(row.schedule, rows, window, now)
    row.update_decision_reason, available = coverage or ("", due)
    ready = not coverage and now >= due and not backoff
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
