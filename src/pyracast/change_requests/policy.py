from collections.abc import Iterable, Sequence

from django.contrib.auth.models import User
from django.db.models import Count, Q, QuerySet

from pyracast.accounts.authorization import Authority
from pyracast.accounts.models import Membership, WorkspaceRole
from pyracast.change_requests.models import DECIDED, ChangeRequest, ChangeRequestStatus
from pyracast.errors import ErrorCode
from pyracast.plants.models import Plant, active_plant

PENDING = Q(status=ChangeRequestStatus.PENDING)
PENDING_LIMIT = 20


def authored_by(authority: Authority) -> Q:
    membership = authority.membership
    if membership is None:
        return Q(pk__in=())
    return Q(proposed_by_id=membership.user_id, proposer_membership_id=membership.pk)


def _unread(user: User, memberships: Iterable[Membership]) -> Q:
    return Q(
        proposed_by_id=user.pk,
        proposer_membership_id__in=[membership.pk for membership in memberships],
        status__in=DECIDED,
        outcome_seen_at__isnull=True,
    )


def unread_requests(authority: Authority) -> QuerySet[ChangeRequest]:
    return visible_requests(authority).filter(
        authored_by(authority), status__in=DECIDED, outcome_seen_at__isnull=True
    )


def visible_requests(authority: Authority) -> QuerySet[ChangeRequest]:
    rows = ChangeRequest.objects.filter(
        active_plant("plant__"), plant__region__tenant_id=authority.tenant_id
    )
    if authority.administrator:
        return rows
    return rows.filter(authored_by(authority))


def inbox_requests(authority: Authority, scope: str) -> QuerySet[ChangeRequest]:
    rows = visible_requests(authority)
    if scope == "mine":
        rows = rows.filter(authored_by(authority))
    if scope == "pending":
        return rows.filter(PENDING)
    if scope == "history":
        return rows.exclude(PENDING)
    return rows


def request_for(authority: Authority, request_id: int, *, lock: bool = False) -> ChangeRequest:
    rows = visible_requests(authority).select_related(
        "plant__region", "configuration", "proposed_by", "reviewed_by"
    )
    if lock:
        rows = rows.select_for_update(of=("self",))
    return rows.get(pk=request_id)


def is_author(request: ChangeRequest, authority: Authority) -> bool:
    membership = authority.membership
    return (
        membership is not None
        and request.proposed_by_id == membership.user_id
        and request.proposer_membership_id == membership.pk
    )


def is_unread(request: ChangeRequest, authority: Authority) -> bool:
    return (
        is_author(request, authority)
        and request.status in DECIDED
        and request.outcome_seen_at is None
    )


def can_review(request: ChangeRequest, authority: Authority) -> bool:
    return authority.administrator and request.status == ChangeRequestStatus.PENDING


def can_withdraw(request: ChangeRequest, authority: Authority) -> bool:
    return is_author(request, authority) and request.status == ChangeRequestStatus.PENDING


def pending_on(plant_id: int) -> QuerySet[ChangeRequest]:
    return ChangeRequest.objects.filter(PENDING, plant_id=plant_id)


def own_pending(authority: Authority, plant_id: int) -> QuerySet[ChangeRequest]:
    return pending_on(plant_id).filter(authored_by(authority))


def pending_limit_reached(authority: Authority, plant: Plant) -> bool:
    return own_pending(authority, plant.pk).count() >= PENDING_LIMIT


def outage_proposal_refusal(authority: Authority, plant: Plant) -> ErrorCode | None:
    """Why the membership cannot propose a new outage on the plant; submission refuses with
    this code and the outage list offers the proposal only when it is None."""
    if authority.administrator:
        return ErrorCode.ADMIN_EDITS_DIRECTLY
    if plant.current_configuration_id is None:
        return ErrorCode.CONFIGURATION_UNAVAILABLE
    if pending_limit_reached(authority, plant):
        return ErrorCode.PENDING_REQUEST_LIMIT
    return None


def former_proposers(tenant_id: int, requests: Iterable[ChangeRequest]) -> set[int]:
    """Request ids whose proposing membership is gone or belongs to a deactivated account."""
    rows = list(requests)
    active = set(
        Membership.objects.filter(
            pk__in=[row.proposer_membership_id for row in rows],
            user__is_active=True,
            tenant_id=tenant_id,
        ).values_list("pk", flat=True)
    )
    return {row.pk for row in rows if row.proposer_membership_id not in active}


def pending_reviews(tenant_id: int) -> int:
    return ChangeRequest.objects.filter(
        active_plant("plant__"), PENDING, plant__region__tenant_id=tenant_id
    ).count()


def workspace_counters(
    user: User, memberships: Sequence[Membership]
) -> dict[int, tuple[int | None, int]]:
    """Per workspace: requests awaiting review (administrators only) and unseen outcomes."""
    totals = {
        row["plant__region__tenant_id"]: row
        for row in ChangeRequest.objects.filter(
            active_plant("plant__"),
            plant__region__tenant_id__in=[membership.tenant_id for membership in memberships],
        )
        .values("plant__region__tenant_id")
        .annotate(
            pending=Count("pk", filter=PENDING),
            unread=Count("pk", filter=_unread(user, memberships)),
        )
    }
    counters: dict[int, tuple[int | None, int]] = {}
    for membership in memberships:
        row = totals.get(membership.tenant_id, {"pending": 0, "unread": 0})
        pending = row["pending"] if membership.role == WorkspaceRole.ADMIN else None
        counters[membership.tenant_id] = (pending, row["unread"])
    return counters
