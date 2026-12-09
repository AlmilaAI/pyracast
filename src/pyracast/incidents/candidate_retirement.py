from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime

from django.db.models import OuterRef, Subquery

from pyracast.incidents.candidates import with_evidence_meter
from pyracast.incidents.models import (
    OutageCandidate,
    OutageCandidateEvidence,
    OutageCandidateStatus,
    OutageReviewStatus,
)


def _evidence_names(evidence: Mapping[str, object], expected: Mapping[str, object]) -> bool:
    # A missing key never matches, as the JSON key lookup does not.
    return all(key in evidence and evidence[key] == value for key, value in expected.items())


@dataclass(frozen=True, slots=True)
class ReferenceSeries:
    configuration_id: int
    reference_source: str
    reference_model: str

    def named_by(self, evidence: Mapping[str, object]) -> bool:
        return _evidence_names(
            evidence,
            {
                "configuration_id": self.configuration_id,
                "reference_source": self.reference_source,
                "reference_model": self.reference_model,
            },
        )


@dataclass(frozen=True, slots=True)
class CandidateScope:
    configuration_id: int
    meter_identity_id: int | None
    reference_source: str
    reference_model: str

    def _evidence(self) -> dict[str, object]:
        return {
            "configuration_id": self.configuration_id,
            "meter_identity_revision_id": self.meter_identity_id,
            "reference_source": self.reference_source,
            "reference_model": self.reference_model,
        }

    def lookups(self) -> dict[str, object]:
        return {f"evidence__{key}": value for key, value in self._evidence().items()}

    def holds(self, evidence: Mapping[str, object]) -> bool:
        # Exact meter, None included; a meterless scan also continues unpinned provider rows.
        return _evidence_names(evidence, self._evidence())


def withdraw_unbacked_candidates(
    plant_id: int,
    *,
    built: frozenset[ReferenceSeries],
    evaluated: CandidateScope | None,
    now: datetime,
) -> None:
    # The caller holds the plant lock, which a review takes before the candidate.
    retired: list[OutageCandidate] = []
    out_of_date: list[OutageCandidate] = []
    for row in (
        OutageCandidate.objects.select_for_update()
        .filter(
            plant_id=plant_id, review_status=OutageReviewStatus.PENDING, retired_at__isnull=True
        )
        .only("status", "revision", "evidence")
        .order_by("pk")
    ):
        if not any(series.named_by(row.evidence) for series in built):
            row.retired_at = now
            retired.append(row)
        elif row.status == OutageCandidateStatus.ONGOING and not (
            evaluated is not None and evaluated.holds(row.evidence)
        ):
            row.status = OutageCandidateStatus.STALE
            row.revision += 1
            out_of_date.append(row)
    OutageCandidate.objects.bulk_update(retired, ("retired_at",))
    OutageCandidate.objects.bulk_update(out_of_date, ("status", "revision"))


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
