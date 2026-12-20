import logging
from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from django.db import OperationalError, transaction
from django.db.models import CharField, Exists, Max, OuterRef, Q, Value

from pyracast.background.failures import isolate
from pyracast.background.lease import claimable
from pyracast.incidents.models import IncidentRevision
from pyracast.plants.models import (
    ForecastUpdateLane,
    ForecastUpdateState,
    ForecastUpdateStatus,
    MethodIssue,
    MethodIssueOrigin,
    MethodIssueRefusal,
    MethodIssueStatus,
    Plant,
    PlantCapacity,
    active_plant,
)

from .background_admission import CycleAdmission
from .forecast_update_runtime import ready_forward_forecast_updates
from .forecast_update_scope import (
    FORECAST_UPDATE_MAX_ATTEMPTS,
    CallKey,
    assess_plant_calls,
)
from .runtime import lock_plant_for_forecast

logger = logging.getLogger(__name__)

FORWARD_OVERDUE_AFTER = timedelta(minutes=30)
BACKGROUND_OVERDUE_AFTER = timedelta(hours=24)
DIRTY_OVERDUE_AFTER = timedelta(minutes=30)

_OPEN_STATUSES = (
    ForecastUpdateStatus.PENDING,
    ForecastUpdateStatus.RUNNING,
    ForecastUpdateStatus.RETRY,
)
_SETTLED_STATUSES = (
    ForecastUpdateStatus.REFUSED,
    ForecastUpdateStatus.FAILED,
)


@dataclass(frozen=True, slots=True)
class _PlantObservation:
    cap_rev: int | None
    cap_at: datetime | None
    inc_rev: int | None
    inc_at: datetime | None
    issue_id: int | None
    issue_at: datetime | None


def _observe_plant(plant_id: int) -> _PlantObservation:
    cap = PlantCapacity.objects.filter(plant_id=plant_id).aggregate(
        last=Max("revision"), max_at=Max("recorded_at")
    )
    inc = IncidentRevision.objects.filter(incident__plant_id=plant_id).aggregate(
        last=Max("pk"), max_at=Max("created_at")
    )
    issue = MethodIssue.objects.filter(
        plant_id=plant_id,
        origin=MethodIssueOrigin.LIVE,
        status=MethodIssueStatus.ISSUED,
        mode="paid",
    ).aggregate(last=Max("pk"), max_at=Max("issued_at"))
    return _PlantObservation(
        cap_rev=cap["last"],
        cap_at=cap["max_at"],
        inc_rev=inc["last"],
        inc_at=inc["max_at"],
        issue_id=issue["last"],
        issue_at=issue["max_at"],
    )


def _reconcile_one_plant(plant: Plant, now: datetime) -> bool:
    seen_dirty = plant.forecast_updates_dirty_since
    seen_obs = _observe_plant(plant.pk)
    assessment_cutoff = max(
        moment
        for moment in (
            now,
            seen_dirty,
            seen_obs.cap_at,
            seen_obs.inc_at,
            seen_obs.issue_at,
        )
        if moment is not None
    )
    assessment = assess_plant_calls(plant, assessment_cutoff)
    due_by_key = {item.call_key: item for item in assessment.due}
    refused_by_key = {item.call_key: item for item in assessment.refused}

    try:
        with transaction.atomic():
            locked = lock_plant_for_forecast(
                plant.region.tenant_id, plant.region_id, plant.pk, nowait=True
            )
            if locked is None:
                return False
            if (
                locked.forecast_updates_dirty_since != seen_dirty
                or _observe_plant(locked.pk) != seen_obs
            ):
                return False

            existing_rows = list(
                ForecastUpdateState.objects.select_for_update().filter(plant=locked).order_by("pk")
            )
            existing_by_key = {
                CallKey(row.reference_at, row.slot_at, row.call_scope): row for row in existing_rows
            }
            wrote = False
            base_due_since = seen_dirty or now

            # Reclaim expired leases first, applying the attempt limit on crash recovery.
            for row in existing_rows:
                if (
                    row.status == ForecastUpdateStatus.RUNNING
                    and row.lease_expires_at is not None
                    and row.lease_expires_at <= now
                ):
                    row.lease_token = None
                    row.lease_expires_at = None
                    row.dispatched_at = None
                    if row.attempts >= FORECAST_UPDATE_MAX_ATTEMPTS:
                        row.status = ForecastUpdateStatus.FAILED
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
                    else:
                        row.status = ForecastUpdateStatus.PENDING
                        row.available_at = now
                        row.save(
                            update_fields=(
                                "status",
                                "lease_token",
                                "lease_expires_at",
                                "dispatched_at",
                                "available_at",
                            )
                        )
                    wrote = True

            for key, due in due_by_key.items():
                target_due_since = due.due_since or base_due_since
                existing = existing_by_key.get(key)
                if existing is None:
                    ForecastUpdateState.objects.create(
                        plant=locked,
                        reference_at=key.reference_at,
                        slot_at=key.slot_at,
                        call_scope=key.call_scope,
                        lane=due.lane,
                        priority_band=due.priority_band,
                        focus_date=due.focus_date,
                        directly_covered=due.directly_covered,
                        automatic_candidate=due.automatic_candidate,
                        target_call_fingerprint=due.target_call_fingerprint,
                        due_since=target_due_since,
                        status=ForecastUpdateStatus.PENDING,
                        available_at=now,
                    )
                    wrote = True
                elif existing.target_call_fingerprint == due.target_call_fingerprint:
                    if existing.status in _SETTLED_STATUSES:
                        continue
                    updates: list[str] = []
                    for field_name, value in (
                        ("lane", due.lane),
                        ("priority_band", due.priority_band),
                        ("focus_date", due.focus_date),
                        ("directly_covered", due.directly_covered),
                        ("automatic_candidate", due.automatic_candidate),
                    ):
                        if getattr(existing, field_name) != value:
                            setattr(existing, field_name, value)
                            updates.append(field_name)
                    if updates:
                        existing.save(update_fields=updates)
                        wrote = True
                else:
                    # Target fingerprint changed (new edit or capacity change).
                    if (
                        existing.status == ForecastUpdateStatus.RUNNING
                        and existing.lease_expires_at is not None
                        and existing.lease_expires_at > now
                    ):
                        existing.lane = due.lane
                        existing.priority_band = due.priority_band
                        existing.focus_date = due.focus_date
                        existing.directly_covered = due.directly_covered
                        existing.automatic_candidate = due.automatic_candidate
                        existing.target_call_fingerprint = due.target_call_fingerprint
                        existing.due_since = target_due_since
                        existing.attempts = 0
                        existing.save(
                            update_fields=(
                                "lane",
                                "priority_band",
                                "focus_date",
                                "directly_covered",
                                "automatic_candidate",
                                "target_call_fingerprint",
                                "due_since",
                                "attempts",
                            )
                        )
                    else:
                        existing.lane = due.lane
                        existing.priority_band = due.priority_band
                        existing.focus_date = due.focus_date
                        existing.directly_covered = due.directly_covered
                        existing.automatic_candidate = due.automatic_candidate
                        existing.target_call_fingerprint = due.target_call_fingerprint
                        existing.due_since = target_due_since
                        existing.status = ForecastUpdateStatus.PENDING
                        existing.available_at = now
                        existing.dispatched_at = None
                        existing.lease_token = None
                        existing.lease_expires_at = None
                        existing.attempts = 0
                        existing.last_error = ""
                        existing.settled_at = None
                        existing.save(
                            update_fields=(
                                "lane",
                                "priority_band",
                                "focus_date",
                                "directly_covered",
                                "automatic_candidate",
                                "target_call_fingerprint",
                                "due_since",
                                "status",
                                "available_at",
                                "dispatched_at",
                                "lease_token",
                                "lease_expires_at",
                                "attempts",
                                "last_error",
                                "settled_at",
                            )
                        )
                    wrote = True

            for key, refusal in refused_by_key.items():
                for issue_id, target_day in refusal.issue_dates:
                    _, created_refusal = MethodIssueRefusal.objects.get_or_create(
                        issue_id=issue_id,
                        call_fingerprint=refusal.target_call_fingerprint,
                        day_fingerprint=refusal.day_fingerprints[target_day],
                        defaults={
                            "plant": locked,
                            "reason": refusal.reason,
                            "detail": refusal.detail,
                            "recorded_at": now,
                        },
                    )
                    if created_refusal:
                        wrote = True
                existing = existing_by_key.get(key)
                if existing is None:
                    ForecastUpdateState.objects.create(
                        plant=locked,
                        reference_at=key.reference_at,
                        slot_at=key.slot_at,
                        call_scope=key.call_scope,
                        lane=refusal.lane,
                        priority_band=refusal.priority_band,
                        focus_date=refusal.focus_date,
                        directly_covered=refusal.directly_covered,
                        automatic_candidate=refusal.automatic_candidate,
                        target_call_fingerprint=refusal.target_call_fingerprint,
                        due_since=base_due_since,
                        status=ForecastUpdateStatus.REFUSED,
                        available_at=now,
                        last_error=refusal.reason.value,
                        settled_at=now,
                    )
                    wrote = True
                elif (
                    existing.status == ForecastUpdateStatus.REFUSED
                    and existing.target_call_fingerprint == refusal.target_call_fingerprint
                    and existing.last_error == refusal.reason.value
                ) or (
                    existing.status == ForecastUpdateStatus.RUNNING
                    and existing.lease_expires_at is not None
                    and existing.lease_expires_at > now
                ):
                    continue
                else:
                    existing.lane = refusal.lane
                    existing.priority_band = refusal.priority_band
                    existing.focus_date = refusal.focus_date
                    existing.directly_covered = refusal.directly_covered
                    existing.automatic_candidate = refusal.automatic_candidate
                    existing.target_call_fingerprint = refusal.target_call_fingerprint
                    existing.status = ForecastUpdateStatus.REFUSED
                    existing.available_at = now
                    existing.dispatched_at = None
                    existing.lease_token = None
                    existing.lease_expires_at = None
                    existing.last_error = refusal.reason.value
                    existing.settled_at = now
                    existing.save(
                        update_fields=(
                            "lane",
                            "priority_band",
                            "focus_date",
                            "directly_covered",
                            "automatic_candidate",
                            "target_call_fingerprint",
                            "status",
                            "available_at",
                            "dispatched_at",
                            "lease_token",
                            "lease_expires_at",
                            "last_error",
                            "settled_at",
                        )
                    )
                    wrote = True

            for key, existing in existing_by_key.items():
                if key in due_by_key or key in refused_by_key:
                    continue
                if (
                    existing.status == ForecastUpdateStatus.REFUSED
                    and assessment.retained_refused.get(key) == existing.target_call_fingerprint
                ):
                    continue
                if existing.status == ForecastUpdateStatus.RUNNING and (
                    existing.lease_expires_at is not None and existing.lease_expires_at > now
                ):
                    continue
                if existing.status in _OPEN_STATUSES or seen_dirty is not None:
                    existing.delete()
                    wrote = True

            if locked.forecast_updates_dirty_since is not None:
                locked.forecast_updates_dirty_since = None
                locked.save(update_fields=("forecast_updates_dirty_since",))
                wrote = True
            return wrote
    except OperationalError:
        return False


def reconcile_forecast_updates(now: datetime, *, admission: CycleAdmission | None = None) -> bool:
    """Level-triggered sweep waking only dirty plants or plants with expired running leases."""
    expired_running = ForecastUpdateState.objects.filter(plant_id=OuterRef("pk")).filter(
        claimable(ForecastUpdateStatus.RUNNING, now)
    )
    dirty_or_expired = Plant.objects.active().filter(
        Q(forecast_updates_dirty_since__isnull=False) | Exists(expired_running)
    )
    if admission is None:
        plants = list(
            dirty_or_expired.select_related("region", "current_configuration").order_by("pk")
        )
    else:
        plant_rows = (
            dirty_or_expired.order_by()
            .annotate(kind=Value("plant", output_field=CharField()))
            .values("kind", "pk")
        )
        forward_rows = (
            ready_forward_forecast_updates(now)
            .order_by()
            .annotate(kind=Value("forward", output_field=CharField()))
            .values("kind", "pk")[:1]
        )
        rows = list(plant_rows.union(forward_rows, all=True))
        plant_ids = sorted(row["pk"] for row in rows if row["kind"] == "plant")
        if not plant_ids:
            admission.note_ready_forward_updates(any(row["kind"] == "forward" for row in rows))
            return False
        admission.note_ready_forward_updates(None)
        plants = list(
            Plant.objects.active()
            .filter(pk__in=plant_ids)
            .select_related("region", "current_configuration")
            .order_by("pk")
        )
    results = isolate(
        plants,
        lambda plant: _reconcile_one_plant(plant, now),
        logger=logger,
        event="forecast_update_reconcile_failed",
        name=lambda plant: str(plant.pk),
        back_off=lambda _plant: None,
    )
    return any(results)


def overdue_forecast_update_region_ids(now: datetime) -> list[int]:
    forward_cutoff = now - FORWARD_OVERDUE_AFTER
    background_cutoff = now - BACKGROUND_OVERDUE_AFTER
    dirty_cutoff = now - DIRTY_OVERDUE_AFTER

    overdue_states = ForecastUpdateState.objects.filter(
        active_plant("plant__"),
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
        Plant.objects.active()
        .filter(forecast_updates_dirty_since__lt=dirty_cutoff)
        .filter(Exists(has_live))
    )

    region_ids = set(overdue_states.values_list("plant__region_id", flat=True))
    region_ids.update(overdue_dirty.values_list("region_id", flat=True))
    return sorted(region_ids)


def forecast_update_summary(now: datetime) -> dict[str, Any]:
    states = ForecastUpdateState.objects.filter(
        active_plant("plant__"),
        plant__region__tenant__is_internal=False,
    )
    open_states = states.filter(status__in=_OPEN_STATUSES)
    failed_states = states.filter(status=ForecastUpdateStatus.FAILED)
    refused_states = states.filter(status=ForecastUpdateStatus.REFUSED)

    has_live = MethodIssue.objects.filter(
        plant_id=OuterRef("pk"),
        origin=MethodIssueOrigin.LIVE,
        status=MethodIssueStatus.ISSUED,
        mode="paid",
    )
    dirty_plants = (
        Plant.objects.active()
        .filter(
            region__tenant__is_internal=False,
            forecast_updates_dirty_since__isnull=False,
        )
        .filter(Exists(has_live))
    )

    due_count = open_states.count()
    forward_due_count = open_states.filter(lane=ForecastUpdateLane.FORWARD).count()
    background_due_count = open_states.filter(lane=ForecastUpdateLane.BACKGROUND).count()
    dirty_plants_count = dirty_plants.count()
    failed_count = failed_states.count()
    refused_count = refused_states.count()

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

    failed_counter = Counter(
        reason or "unknown" for reason in failed_states.values_list("last_error", flat=True)
    )
    refused_counter: Counter[str] = Counter()
    for state in refused_states.only("plant_id", "target_call_fingerprint", "last_error"):
        reason = (
            MethodIssueRefusal.objects.filter(
                plant_id=state.plant_id,
                call_fingerprint=state.target_call_fingerprint,
            )
            .order_by("-recorded_at", "-pk")
            .values_list("reason", flat=True)
            .first()
        )
        refused_counter[reason or state.last_error or "unknown"] += 1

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
        "forward_due_count": forward_due_count,
        "background_due_count": background_due_count,
        "dirty_plants_count": dirty_plants_count,
        "failed_count": failed_count,
        "refused_count": refused_count,
        "oldest_due_at": oldest_due["at"] if oldest_due is not None else None,
        "oldest_due": oldest_due,
        "failed_reasons": [
            {"reason": reason, "count": count} for reason, count in failed_counter.most_common()
        ],
        "refused_reasons": [
            {"reason": reason, "count": count} for reason, count in refused_counter.most_common()
        ],
        "recent_issues": recent_issues,
        "overdue_regions": len(overdue_forecast_update_region_ids(now)),
    }
