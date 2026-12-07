from datetime import datetime

from django.db.models import OuterRef, Subquery

from pyracast.incidents.candidates import with_evidence_meter
from pyracast.incidents.models import (
    OutageCandidate,
    OutageCandidateEvidence,
    OutageReviewStatus,
)


def retire_scan_results(
    plant_id: int, *, configuration_id: int, meter_identity_id: int | None, retired_at: datetime
) -> None:
    in_scope = with_evidence_meter(
        OutageCandidateEvidence.objects.filter(
            candidate__plant_id=plant_id,
            candidate__evidence__configuration_id=configuration_id,
        ),
        meter_identity_id,
    ).values("candidate_id")
    newest_support = (
        OutageCandidateEvidence.objects.filter(candidate_id=OuterRef("pk"))
        .order_by("-revision")
        .values("support")[:1]
    )
    rows = list(
        OutageCandidate.objects.select_for_update()
        .filter(pk__in=in_scope, retired_at__isnull=True)
        .annotate(reviewed_support=Subquery(newest_support))
        .order_by("pk")
    )
    pending = [row for row in rows if row.review_status == OutageReviewStatus.PENDING]
    reviewed = [row for row in rows if row.review_status != OutageReviewStatus.PENDING]
    for row in pending:
        row.retired_at = retired_at
    for row in reviewed:
        row.tracked_from = row.starts_at
        row.tracked_through = row.observed_through
        row.tracked_support = row.reviewed_support
    OutageCandidate.objects.bulk_update(pending, ("retired_at",))
    OutageCandidate.objects.bulk_update(
        reviewed, ("tracked_from", "tracked_through", "tracked_support")
    )
