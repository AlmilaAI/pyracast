from bisect import bisect_left
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Any

from django.contrib.auth.models import User
from django.core.exceptions import ObjectDoesNotExist, ValidationError
from django.db import transaction
from django.db.models import Count, Max, Min, OuterRef, Q, QuerySet, Subquery
from django.utils import timezone

from pyracast.accounts.attribution import shown_actor
from pyracast.accounts.authorization import Authority, WorkspaceAccess, authorize
from pyracast.change_requests.models import (
    INCIDENT_EDITS,
    ChangeRequest,
    ChangeRequestKind,
    ChangeRequestStatus,
    IncidentChange,
    IncidentChangeAction,
    ProductionChangeItem,
)
from pyracast.change_requests.operations import _validate
from pyracast.change_requests.policy import (
    can_review,
    can_withdraw,
    former_proposers,
    inbox_requests,
    is_unread,
    outage_proposal_refusal,
    own_pending,
    request_for,
    visible_requests,
)
from pyracast.change_requests.preparation import (
    digest,
    incident_values,
    prepare_incident_change,
    production_context,
    review_context,
)
from pyracast.errors import MESSAGES, DomainError, ErrorCode
from pyracast.incidents.models import IncidentKind, IncidentRevision, OpenLossAnswer, OutageEffect
from pyracast.incidents.operations import StaleIncidentError, lock_incident_plant
from pyracast.method_forecasts.forecast_update_impact import incident_impact_for_write
from pyracast.plants.display_units import plant_display_units
from pyracast.plants.models import Plant

# Submission accepts only 30 or 60 minute production intervals.
LONGEST_PRODUCTION_ITEM = timedelta(hours=1)


def inbox(
    authority: Authority, *, scope: str = "pending", plant_id: int | None = None
) -> QuerySet[ChangeRequest]:
    rows = inbox_requests(authority, scope)
    if plant_id is not None:
        rows = rows.filter(plant_id=plant_id)
    return _with_triage(rows).order_by("-created_at", "-pk")


def price_stop_proposed(plant_id: int, start: datetime, end: datetime) -> bool:
    return IncidentChange.objects.filter(
        request__plant_id=plant_id,
        request__status=ChangeRequestStatus.PENDING,
        action__in=INCIDENT_EDITS,
        kind=IncidentKind.PRICE,
        effect=OutageEffect.PLANT_STOPPED,
        starts_at__lt=end,
        ends_at__gt=start,
    ).exists()


def _with_triage(rows: QuerySet[ChangeRequest]) -> QuerySet[ChangeRequest]:
    baseline = IncidentRevision.objects.filter(
        incident_id=OuterRef("incident_change__incident_id"),
        revision=OuterRef("incident_change__expected_revision"),
    ).values("snapshot")
    return rows.select_related(
        "plant__region",
        "configuration",
        "proposed_by",
        "reviewed_by",
        "incident_change",
    ).annotate(
        item_count=Count("production_items"),
        period_start=Min("production_items__starts_at"),
        period_end=Max("production_items__ends_at"),
        baseline=Subquery(baseline),
    )


def _moment(value: str | None) -> datetime | None:
    return None if value is None else datetime.fromisoformat(value)


def _triage(row: Any) -> dict[str, Any]:
    triage = {"timezone": row.configuration.timezone}
    if row.kind == ChangeRequestKind.PRODUCTION:
        return {
            **triage,
            "item_count": row.item_count,
            "period_start": row.period_start,
            "period_end": row.period_end,
            "incident_action": None,
            "incident_title": None,
        }
    change = row.incident_change
    if change.action in INCIDENT_EDITS:
        title, starts_at, ends_at = change.title, change.starts_at, change.ends_at
    else:
        title, starts_at = row.baseline["title"], _moment(row.baseline["starts_at"])
        ends_at = (
            change.ends_at
            if change.action == IncidentChangeAction.RESOLVE
            else _moment(row.baseline["ends_at"])
        )
    return {
        **triage,
        "item_count": 1,
        "period_start": starts_at,
        "period_end": ends_at,
        "incident_action": change.action,
        "incident_title": title,
    }


def _actor(user: User | None) -> dict[str, str] | None:
    return {"name": shown_actor(user)} if user else None


def _summary(row: Any, authority: Authority, *, former: bool) -> dict[str, Any]:
    return {
        "id": row.pk,
        "kind": row.kind,
        "status": row.status,
        "plant_id": row.plant_id,
        "region_id": row.plant.region_id,
        "plant_name": row.plant.name,
        "configuration_id": row.configuration_id,
        "proposed_by": _actor(row.proposed_by),
        "reason": row.reason,
        "created_at": row.created_at,
        "reviewed_by": _actor(row.reviewed_by),
        "closed_at": row.closed_at,
        "decision_reason": row.decision_reason,
        "former_member": former,
        "can_review": can_review(row, authority),
        "can_withdraw": can_withdraw(row, authority),
        "unread": is_unread(row, authority),
        **_triage(row),
    }


def _single_summary(row: Any, authority: Authority) -> dict[str, Any]:
    former = former_proposers(authority.tenant_id, [row])
    return _summary(row, authority, former=row.pk in former)


def _summary_of(authority: Authority, request_id: int) -> dict[str, Any]:
    return _single_summary(
        _with_triage(ChangeRequest.objects.filter(pk=request_id)).get(), authority
    )


@transaction.atomic
def request_detail(access: WorkspaceAccess, tenant_id: int, request_id: int) -> dict[str, Any]:
    authority = authorize(access, tenant_id)
    request = request_for(authority, request_id)
    plant = lock_incident_plant(tenant_id, request.plant.region_id, request.plant_id, lock=False)
    request = _with_triage(visible_requests(authority)).get(pk=request_id)
    items = production_context(request) if request.kind == ChangeRequestKind.PRODUCTION else []
    conflict = None
    if request.status == ChangeRequestStatus.PENDING:
        try:
            _validate(authority.user, request, plant, lock=False)
        except (ValidationError, ObjectDoesNotExist) as error:
            conflict = {
                "code": ErrorCode.REQUEST_CONFLICT.value,
                "message": " ".join(error.messages)
                if isinstance(error, ValidationError)
                else str(MESSAGES[ErrorCode.REQUEST_CONFLICT]),
            }
    fingerprint = (
        "v1:" + digest(review_context(request, plant, production_items=items))
        if can_review(request, authority)
        else None
    )
    incident = None
    forecast_update_impact: dict[str, object] | None = None
    if request.kind == ChangeRequestKind.INCIDENT:
        change = request.incident_change
        baseline = (
            IncidentRevision.objects.filter(
                incident_id=change.incident_id, revision=change.expected_revision
            ).first()
            if change.expected_revision is not None
            else None
        )
        incident = {
            "action": change.action,
            "incident_id": change.incident_id,
            "expected_revision": change.expected_revision,
            "values": incident_values(change) if change.action in INCIDENT_EDITS else None,
            "ends_at": change.ends_at if change.action == IncidentChangeAction.RESOLVE else None,
            "before": _before(baseline, as_of=request.created_at) if baseline else None,
            "applied_revision_id": change.applied_revision_id,
        }
        if request.status == ChangeRequestStatus.PENDING and conflict is None:
            try:
                prepared = prepare_incident_change(
                    authority.user,
                    plant,
                    action=change.action,
                    incident_id=change.incident_id,
                    expected_revision=change.expected_revision,
                    values=incident_values(change) if change.action in INCIDENT_EDITS else None,
                    ends_at=(
                        change.ends_at if change.action == IncidentChangeAction.RESOLVE else None
                    ),
                    lock=False,
                    stated_at=request.created_at,
                )
            except ValidationError, ObjectDoesNotExist, DomainError, StaleIncidentError:
                forecast_update_impact = None
            else:
                forecast_update_impact = incident_impact_for_write(
                    plant, prepared, timezone.now()
                ).impact_payload()
    return {
        **_single_summary(request, authority),
        "display_units": plant_display_units(plant).as_dict(),
        "conflict": conflict,
        "review_fingerprint": fingerprint,
        "production_items": items,
        "incident": incident,
        "forecast_update_impact": forecast_update_impact,
    }


def _before(baseline: IncidentRevision, *, as_of: datetime) -> dict[str, Any]:
    snapshot = baseline.snapshot
    # Revisions recorded before effects keep old figures that no effect reads.
    panels = (
        snapshot["available_dc_mw"] if snapshot["effect"] == OutageEffect.REDUCED_CAPACITY else None
    )
    raw_expected = snapshot.get("expected_return_on")
    expected_return_on: str | None = None
    if isinstance(raw_expected, str):
        consumed = OpenLossAnswer.objects.filter(
            revision=baseline,
            answered_at__lte=as_of,
            answered_on__gte=date.fromisoformat(raw_expected),
        ).exists()
        if not consumed:
            expected_return_on = raw_expected
    return {
        "id": baseline.incident_id,
        "revision": baseline.revision,
        **snapshot,
        "available_dc_mw": panels,
        "expected_return_on": expected_return_on,
    }


def with_own_pending_requests(
    authority: Authority, plant_id: int, history: dict[str, Any]
) -> dict[str, Any]:
    """Each interval names the actor's latest pending production request with an item
    overlapping it. The pending quota bounds the items read to 20 requests of 100 items."""
    items = sorted(
        ProductionChangeItem.objects.filter(
            request__in=own_pending(authority, plant_id)
        ).values_list("starts_at", "ends_at", "request_id")
    )
    starts = [start for start, _, _ in items]

    def latest(start: datetime, end: datetime) -> int | None:
        nearby = items[
            bisect_left(starts, start - LONGEST_PRODUCTION_ITEM) : bisect_left(starts, end)
        ]
        return max((request for _, finish, request in nearby if finish > start), default=None)

    return {
        **history,
        "intervals": [
            {**row, "pending_request_id": latest(row["starts_at"], row["ends_at"])}
            for row in history["intervals"]
        ],
    }


@dataclass(frozen=True, slots=True)
class OwnPendingOutage:
    latest: int | None = None
    latest_return: int | None = None


RETURN_PROPOSAL = Q(action=IncidentChangeAction.RESOLVE) | Q(
    action=IncidentChangeAction.UPDATE, ends_at__isnull=False
)


def own_pending_outages(
    authority: Authority, plant_id: int, incident_ids: list[int]
) -> dict[int, OwnPendingOutage]:
    if not incident_ids:
        return {}
    rows = (
        IncidentChange.objects.filter(
            request__in=own_pending(authority, plant_id),
            incident_id__in=incident_ids,
        )
        .values("incident_id")
        .order_by()
        .annotate(
            latest=Max("request_id"),
            latest_return=Max("request_id", filter=RETURN_PROPOSAL),
        )
    )
    return {
        row["incident_id"]: OwnPendingOutage(row["latest"], row["latest_return"]) for row in rows
    }


def outage_proposal(authority: Authority, plant: Plant) -> dict[str, Any]:
    refusal = outage_proposal_refusal(authority, plant)
    return {"can_propose": refusal is None, "proposal_unavailable_reason": refusal}


def request_summary(
    access: WorkspaceAccess, tenant_id: int, request: ChangeRequest
) -> dict[str, Any]:
    return _summary_of(authorize(access, tenant_id), request.pk)


def request_summaries(authority: Authority, rows: list[ChangeRequest]) -> list[dict[str, Any]]:
    former = former_proposers(authority.tenant_id, rows)
    return [_summary(row, authority, former=row.pk in former) for row in rows]
