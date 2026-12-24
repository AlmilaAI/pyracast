from datetime import datetime
from typing import TYPE_CHECKING, TypedDict

from django.db.models import OuterRef, QuerySet, Subquery
from django.db.models.functions import Coalesce
from django.utils import timezone
from django.utils.translation import gettext_lazy

from pyracast.errors import ConflictError, ErrorCode
from pyracast.json_transforms import KT
from pyracast.regions.models import AuditAction, AuditEvent, Region, RegionStatus
from pyracast.update_clock import qualified_zone

if TYPE_CHECKING:
    from django_stubs_ext import WithAnnotations

    from pyracast.connections.models import SiteBinding

S = RegionStatus
TRANSITIONS: frozenset[tuple[RegionStatus, RegionStatus]] = frozenset(
    {
        (S.PENDING, S.APPROVED),
        (S.PENDING, S.REJECTED),
        (S.APPROVED, S.SUSPENDED),
        (S.SUSPENDED, S.APPROVED),
        (S.APPROVED, S.PENDING),
        (S.SUSPENDED, S.PENDING),
        (S.REJECTED, S.PENDING),
    }
)
DECISION_UNAVAILABLE = gettext_lazy(
    "This review decision is unavailable for the current review status."
)
STATUS_CHANGED = gettext_lazy(
    "The review status changed after this page opened. Reload the plant and review it again."
)
SETUP_CHANGED = gettext_lazy(
    "The plant changed after this page opened. Reload the plant and review it again."
)
REVIEW_DECISIONS = (
    AuditAction.REGION_APPROVED,
    AuditAction.REGION_REJECTED,
    AuditAction.REGION_SUSPENDED,
)


# Every action that returns a decided plant to review.
RETURNS_TO_REVIEW = (
    AuditAction.REGION_RESUBMITTED,
    AuditAction.LOCATION_CHANGE_APPROVED,
    AuditAction.BINDING_CONFIGURED,
)


def with_review_outcome(regions: QuerySet[Region]) -> QuerySet[Region]:
    """Annotates `reviewed_at` and `review_reason` from the region's latest review decision;
    an approval and a decision recorded before reasons were stored carry no reason."""
    latest = AuditEvent.objects.filter(region=OuterRef("pk"), action__in=REVIEW_DECISIONS).order_by(
        "-created_at", "-pk"
    )
    return regions.annotate(
        reviewed_at=Subquery(latest.values("created_at")[:1]),
        review_reason=Subquery(latest.annotate(reason=KT("details__reason")).values("reason")[:1]),
    )


class ReviewStart(TypedDict):
    review_started_at: datetime


def with_review_started_at(
    regions: QuerySet[Region],
) -> QuerySet[WithAnnotations[Region, ReviewStart]]:
    """Annotates `review_started_at` on regions in review: their return to it after the latest
    decision, or their creation."""
    returned = AuditEvent.objects.filter(
        region=OuterRef("pk"),
        action__in=RETURNS_TO_REVIEW,
        created_at__gt=OuterRef("reviewed_at"),
    ).order_by("created_at")
    return with_review_outcome(regions).annotate(
        review_started_at=Coalesce(Subquery(returned.values("created_at")[:1]), "created_at")
    )


def require_seen_status(region: Region, status: str | None) -> None:
    if status is not None and region.status != status:
        raise ConflictError(ErrorCode.CONFLICT, STATUS_CHANGED)


def update_start(region: Region) -> datetime | None:
    if (
        region.deleted_at is not None
        or region.status != RegionStatus.APPROVED
        or region.approved_revision != region.revision
        or not qualified_zone(region.timezone)
    ):
        return None
    return region.approved_at


def set_review_status(
    region: Region,
    target: RegionStatus,
    *,
    binding: SiteBinding | None = None,
    fields: tuple[str, ...] = (),
    now: datetime | None = None,
) -> None:
    # The caller holds the region lock. Suspension preserves the first approval at this location.
    if (region.status, target) not in TRANSITIONS:
        raise ConflictError(ErrorCode.CONFLICT, DECISION_UNAVAILABLE)
    region.status = target
    if target == RegionStatus.APPROVED:
        region.approved_binding = binding
        if region.approved_revision != region.revision:
            region.approved_revision = region.revision
            region.approved_at = now if now is not None else timezone.now()
    elif target == RegionStatus.PENDING:
        region.approved_binding = None
        region.approved_revision = None
        region.approved_at = None
    region.save(
        update_fields=("status", "approved_binding", "approved_revision", "approved_at", *fields)
    )
