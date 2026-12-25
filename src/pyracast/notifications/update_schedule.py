import logging
from collections import defaultdict
from collections.abc import Callable
from datetime import date, datetime, timedelta

from django.db import DatabaseError, transaction
from django.db.models import BooleanField, ExpressionWrapper, F, Q
from psycopg.errors import DeadlockDetected, LockNotAvailable

from pyracast.accounts.models import Tenant
from pyracast.background.failures import Deferrals, isolate
from pyracast.background.retry_policy import FORECAST_MAIL
from pyracast.plants.models import Plant
from pyracast.plants.plan_source import MARKET_ZONE, GateWindow
from pyracast.regions.delivery import delivery_on_at
from pyracast.regions.models import Region, active_region, approved_at_current_revision

from . import update_assessment
from .delivery_ends import MAY_HAVE_ARRIVED, holds_gate, latest_update, outages_unchecked
from .models import (
    NotificationDelivery as Delivery,
)
from .models import (
    NotificationDeliveryError as Error,
)
from .models import (
    ReminderSchedule,
)
from .operations import recipient_limit
from .preparation import settle_unchecked_outages
from .send_window import RECHECK, delivery_closed, last_safe_dispatch_at, update_windows
from .update_assessment import (
    Assessment,
    UpdateAssessmentKey,
    current_assessment_key,
    day_deliveries,
)
from .update_delivery import (
    WAITING,
    close_update,
    locked_deliveries,
    may_follow,
    reconcile_delivery,
    skip_update,
)

logger = logging.getLogger(__name__)
_update_deferrals = Deferrals(FORECAST_MAIL.longest_delay)
_not_material_memo: dict[tuple[int, date, str], UpdateAssessmentKey] = {}


def _run_unless_contended[T](
    action: Callable[[], T],
    *,
    event: str,
    **fields: object,
) -> T | None:
    try:
        return action()
    except DatabaseError as error:
        if not isinstance(error.__cause__, LockNotAvailable | DeadlockDetected):
            raise
        names = "".join(f" {name}=%s" for name in fields)
        logger.warning(
            f"{event}{names} error_type=%s",
            *fields.values(),
            type(error.__cause__).__name__,
        )
        return None


def _back_off_until(windows: list[GateWindow], now: datetime) -> datetime:
    targets = [
        target for window in windows if (target := last_safe_dispatch_at(window) - RECHECK) > now
    ]
    return min([now + FORECAST_MAIL.longest_delay, *targets])


def _plan_assessment(
    schedule: ReminderSchedule,
    window: GateWindow,
    latest: Delivery | None,
    now: datetime,
) -> Assessment | None:
    held = latest if latest is not None and holds_gate(latest) else None
    if held is not None and held.status not in WAITING:
        return None
    evidence = current_assessment_key(schedule, window, now)
    if evidence is None:
        return None
    key = (schedule.pk, window.target_date, window.gate)
    if held is None and (evidence.unchanged() or _not_material_memo.get(key) == evidence.key):
        return None
    assessment = update_assessment.compare_mailed_days(evidence)
    if held is None and not _opens(latest, assessment):
        _not_material_memo[key] = assessment.key
        return None
    return assessment


def _opens(ended: Delivery | None, assessment: Assessment) -> bool:
    if ended is not None:
        return may_follow(ended, assessment)
    return assessment.changed_at is not None or bool(assessment.reason)


def _reconcile_gate(
    schedule: ReminderSchedule,
    window: GateWindow,
    latest: Delivery | None,
    now: datetime,
    cutoff: datetime | None,
    *,
    stale_open: bool = False,
) -> int | None:
    assessment = _plan_assessment(schedule, window, latest, now)
    if assessment is None and not stale_open:
        return None

    def apply() -> int | None:
        with transaction.atomic():
            Tenant.objects.select_for_update().get(pk=schedule.region.tenant_id)
            limit = recipient_limit(lock=True)
            region = (
                Region.objects.active()
                .filter(approved_at_current_revision(), delivery_on_at(now), pk=schedule.region_id)
                .select_for_update()
                .first()
            )
            current = ReminderSchedule.objects.filter(pk=schedule.pk, enabled=True).first()
            if not current or not region:
                return None
            current.region = region
            rows = locked_deliveries(day_deliveries(current, window.target_date))
            for stale in rows:
                if (
                    stale.gate == window.gate
                    and stale.status in WAITING
                    and stale.region_revision != region.approved_revision
                ):
                    skip_update(stale, "", Error.SCHEDULE_OR_AUTHORITY_CHANGED)
            if assessment is None:
                return None
            row = latest_update(
                r
                for r in rows
                if r.gate == window.gate and r.region_revision == region.approved_revision
            )
            if row and not holds_gate(row):
                if not may_follow(row, assessment):
                    return None
                row = None
            if row and (
                row.status not in WAITING or (row.source_changed_at and row.source_changed_at > now)
            ):
                return None
            live = current_assessment_key(current, window, now)
            if live is None or live.key != assessment.key:
                return None
            if row is None:
                row = Delivery(
                    schedule=current,
                    region_revision=assessment.key.region_revision,
                    language=current.language,
                    gate=window.gate,
                    target_date=window.target_date,
                    cutoff_at=window.cutoff_at,
                    available_at=now,
                )
            restored = cutoff is not None and window.window_start <= cutoff
            ready = reconcile_delivery(row, rows, assessment, now, limit, restored=restored)
            return row.pk if ready else None

    return _run_unless_contended(
        apply,
        event="notification_update_schedule_contended",
        schedule_id=schedule.pk,
        gate=window.gate,
    )


def _close_expired_rows(candidates: list[Delivery], now: datetime) -> None:
    for candidate in candidates:
        if not delivery_closed(candidate, now):
            continue

        def close(target: Delivery = candidate) -> None:
            with transaction.atomic():
                region = target.schedule.region
                Tenant.objects.select_for_update().filter(pk=region.tenant_id).first()
                recipient_limit(lock=True)
                Region.objects.select_for_update().filter(pk=region.pk).first()
                row = (
                    Delivery.objects.filter(pk=target.pk, status__in=WAITING)
                    .select_related("schedule__region")
                    .defer("prepared_message")
                    .select_for_update(of=("self",))
                    .first()
                )
                if row and delivery_closed(row, now):
                    close_update(row, now)

        _run_unless_contended(
            close, event="notification_update_close_contended", delivery_id=candidate.pk
        )


def enqueue_updates(
    schedules: list[ReminderSchedule], now: datetime, cutoff: datetime | None
) -> list[int]:
    day = now.astimezone(MARKET_ZONE).date() + timedelta(days=1)
    for key in list(_not_material_memo):
        if key[1] < day:
            del _not_material_memo[key]
    excluded = set(_update_deferrals.active(now))
    open_windows = {
        s.pk: [w for w in update_windows(s, day) if w.window_start <= now <= w.cutoff_at]
        for s in schedules
    }
    candidates = {
        s.pk: s
        for s in schedules
        if open_windows[s.pk] and s.pk not in excluded and s.region.approved_revision is not None
    }
    expired = Q(status__in=WAITING, cutoff_at__isnull=False) & (
        Q(cutoff_at__lt=now)
        | (~Q(schedule__region__timezone=MARKET_ZONE.key) & Q(target_date__lte=day))
    )
    unchecked = active_region("schedule__region__") & outages_unchecked(now)
    query = expired | unchecked
    if candidates:
        query |= (
            approved_at_current_revision("schedule__region__")
            & (
                Q(target_date=day)
                | Q(gate="", scheduled_for__gte=now - timedelta(days=2))
                & (Q(method_issue__target_date=day) | Q(method_issue__isnull=True))
            )
            & Q(
                MAY_HAVE_ARRIVED,
                schedule_id__in=candidates,
                region_revision=F("schedule__region__approved_revision"),
                schedule__region_id__in=Plant.objects.active().values("region_id"),
            )
        )
    rows = list(
        Delivery.objects.filter(query)
        .annotate(unchecked=ExpressionWrapper(unchecked, output_field=BooleanField()))
        .select_related("schedule__region")
        .only(
            "pk",
            "method_issue_id",
            "gate",
            "status",
            "cutoff_at",
            "target_date",
            "scheduled_for",
            "schedule_id",
            "schedule__region_id",
            "schedule__region__tenant_id",
            "schedule__region__timezone",
        )
        .order_by("pk")
    )
    _close_expired_rows([row for row in rows if row.status in WAITING], now)
    eligible = {
        row.schedule_id: candidates[row.schedule_id]
        for row in rows
        if row.status not in WAITING and row.schedule_id in candidates
    }
    unsettled: dict[int, list[Delivery]] = defaultdict(list)
    for row in rows:
        if row.unchecked and row.schedule_id not in excluded:
            unsettled[row.schedule_id].append(row)
    if not (eligible or unsettled):
        return []
    updates: dict[tuple[int, str], list[Delivery]] = defaultdict(list)
    stale_open: set[tuple[int, str]] = set()
    for r in Delivery.objects.filter(schedule__in=eligible.values(), target_date=day).only(
        "schedule_id", "region_revision", "status", "gate", "source_changed_at"
    ):
        if r.region_revision == candidates[r.schedule_id].region.approved_revision:
            updates[(r.schedule_id, r.gate)].append(r)
        elif r.status in WAITING:
            stale_open.add((r.schedule_id, r.gate))

    def reconcile(schedule: ReminderSchedule) -> list[int]:
        for row in unsettled.get(schedule.pk, ()):
            settle_unchecked_outages(row, now)
        due: list[int] = []
        for window in open_windows[schedule.pk] if schedule.pk in eligible else ():
            gate_key = (schedule.pk, window.gate)
            pk = _reconcile_gate(
                schedule,
                window,
                latest_update(updates.get(gate_key, ())),
                now,
                cutoff,
                stale_open=gate_key in stale_open,
            )
            if pk is not None:
                due.append(pk)
        return due

    schedules_by_id = {pk: found[0].schedule for pk, found in unsettled.items()} | eligible
    groups = isolate(
        [schedules_by_id[pk] for pk in sorted(schedules_by_id)],
        reconcile,
        logger=logger,
        event="notification_update_schedule_failed",
        name=lambda s: f"schedule:{s.pk}",
        back_off=lambda s: _update_deferrals.defer(
            s.pk, now, until=_back_off_until(open_windows.get(s.pk, []), now)
        ),
    )
    return [pk for group in groups for pk in group]
