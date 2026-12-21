import logging
from datetime import date, datetime, timedelta

from django.db import transaction
from django.db.models import F, Q

from pyracast.accounts.models import Tenant
from pyracast.background.failures import BACK_OFF, Deferrals, isolate
from pyracast.plants.models import Plant
from pyracast.plants.plan_source import MARKET_ZONE, GateWindow, MarketGate, gate_window
from pyracast.regions.models import Region, approved_at_current_revision

from . import update_assessment
from .models import (
    NotificationDelivery as Delivery,
)
from .models import (
    NotificationDeliveryError as Error,
)
from .models import (
    NotificationDeliveryStatus as Status,
)
from .models import (
    ReminderSchedule,
)
from .operations import recipient_limit
from .send_window import delivery_closed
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
    reconcile_delivery,
    skip_update,
)

logger = logging.getLogger(__name__)
_update_deferrals = Deferrals(BACK_OFF)
_not_material_memo: dict[tuple[int, date, str], UpdateAssessmentKey] = {}


def _plan_assessment(
    schedule: ReminderSchedule,
    window: GateWindow,
    existing: Delivery | None,
    now: datetime,
) -> Assessment | None:
    if existing and existing.status not in WAITING:
        return None
    evidence = current_assessment_key(schedule, window, now)
    if evidence is None:
        return None
    key = (schedule.pk, window.target_date, window.gate)
    if existing is None and (evidence.unchanged() or _not_material_memo.get(key) == evidence.key):
        return None
    assessment = update_assessment.compare_tomorrow_figure(evidence)
    if existing is None and assessment.changed_at is None:
        if not assessment.reason:
            _not_material_memo[key] = assessment.key
            return None
        if now <= window.cutoff_at:
            return None
    return assessment


def _reconcile_gate(
    schedule: ReminderSchedule,
    window: GateWindow,
    existing: Delivery | None,
    now: datetime,
    cutoff: datetime | None,
    *,
    stale_open: bool = False,
) -> int | None:
    assessment = _plan_assessment(schedule, window, existing, now)
    if assessment is None and not stale_open:
        return None
    with transaction.atomic():
        Tenant.objects.select_for_update().get(pk=schedule.region.tenant_id)
        limit = recipient_limit(lock=True)
        region = (
            Region.objects.active()
            .filter(approved_at_current_revision(), pk=schedule.region_id)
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
        row = next(
            (
                r
                for r in rows
                if r.gate == window.gate and r.region_revision == region.approved_revision
            ),
            None,
        )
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


def _close_expired_rows(candidates: list[Delivery], now: datetime) -> None:
    for candidate in candidates:
        if not delivery_closed(candidate, now):
            continue
        with transaction.atomic():
            region = candidate.schedule.region
            Tenant.objects.select_for_update().filter(pk=region.tenant_id).first()
            recipient_limit(lock=True)
            Region.objects.select_for_update().filter(pk=region.pk).first()
            row = (
                Delivery.objects.filter(pk=candidate.pk, status__in=WAITING)
                .select_related("schedule__region")
                .defer("prepared_message")
                .select_for_update(of=("self",))
                .first()
            )
            if row and delivery_closed(row, now):
                close_update(row)


def enqueue_updates(
    schedules: list[ReminderSchedule], now: datetime, cutoff: datetime | None
) -> list[int]:
    day = now.astimezone(MARKET_ZONE).date() + timedelta(days=1)
    for key in list(_not_material_memo):
        if key[1] < day:
            del _not_material_memo[key]
    excluded = set(_update_deferrals.active(now))
    candidates = {
        s.pk: s
        for s in schedules
        if s.pk not in excluded and s.region.approved_revision is not None
    }
    expired = Q(status__in=WAITING, cutoff_at__isnull=False) & (
        Q(cutoff_at__lt=now)
        | (~Q(schedule__region__timezone=MARKET_ZONE.key) & Q(target_date__lte=day))
    )
    query = expired
    if candidates:
        query |= (
            approved_at_current_revision("schedule__region__")
            & (
                Q(method_issue__target_date=day)
                | Q(method_issue__isnull=True, scheduled_for__gte=now - timedelta(days=2))
            )
            & Q(
                schedule_id__in=candidates,
                gate="",
                snapshot_id__isnull=True,
                status=Status.SENT,
                region_revision=F("schedule__region__approved_revision"),
                schedule__region_id__in=Plant.objects.active().values("region_id"),
            )
        )
    rows = list(
        Delivery.objects.filter(query)
        .select_related("schedule__region")
        .only(
            "pk",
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
    _close_expired_rows([row for row in rows if row.gate], now)
    eligible_ids = {row.schedule_id for row in rows if not row.gate}
    if not eligible_ids:
        return []
    eligible = [candidates[pk] for pk in sorted(eligible_ids)]
    existing: dict[tuple[int, str], Delivery] = {}
    stale_open: set[tuple[int, str]] = set()
    for r in Delivery.objects.filter(schedule__in=eligible, target_date=day).only(
        "schedule_id", "region_revision", "status", "gate"
    ):
        if r.region_revision == candidates[r.schedule_id].region.approved_revision:
            existing[(r.schedule_id, r.gate)] = r
        elif r.status in WAITING:
            stale_open.add((r.schedule_id, r.gate))
    windows = [gate_window(gate, day) for gate in MarketGate]

    def reconcile(schedule: ReminderSchedule) -> list[int]:
        due = []
        for window in windows:
            if now >= window.window_start:
                gate_key = (schedule.pk, window.gate)
                pk = _reconcile_gate(
                    schedule,
                    window,
                    existing.get(gate_key),
                    now,
                    cutoff,
                    stale_open=gate_key in stale_open,
                )
                if pk is not None:
                    due.append(pk)
        return due

    groups = isolate(
        eligible,
        reconcile,
        logger=logger,
        event="notification_update_schedule_failed",
        name=lambda s: f"schedule:{s.pk}",
        back_off=lambda s: _update_deferrals.defer(s.pk, now),
    )
    return [pk for group in groups for pk in group]
