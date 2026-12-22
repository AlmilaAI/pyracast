from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime

from django.db.models import OuterRef, Subquery

from pyracast.incidents.candidates import owed_restart_candidates, scan_scope_candidates
from pyracast.incidents.detection_state import OutageDetectionScan
from pyracast.incidents.models import (
    OutageCandidate,
    OutageCandidateEvidence,
    OutageCandidateKind,
    OutageCandidateStatus,
    OutageReviewStatus,
)


@dataclass(frozen=True, slots=True)
class ReferenceSeries:
    configuration_id: int
    reference_source: str
    reference_model: str

    @classmethod
    def from_evidence(cls, evidence: Mapping[str, object]) -> ReferenceSeries | None:
        configuration_id = evidence.get("configuration_id")
        source = evidence.get("reference_source")
        model = evidence.get("reference_model")
        if isinstance(configuration_id, int) and isinstance(source, str) and isinstance(model, str):
            return cls(configuration_id, source, model)
        return None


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
        # Missing keys never match (as in SQL); a meterless scan holds unpinned provider rows.
        return all(
            key in evidence and evidence[key] == value for key, value in self._evidence().items()
        )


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
        .exclude(kind=OutageCandidateKind.FULL_STOP)
        .only("status", "revision", "evidence")
        .order_by("pk")
    ):
        if ReferenceSeries.from_evidence(row.evidence) not in built:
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
    newest_support = (
        OutageCandidateEvidence.objects.filter(candidate_id=OuterRef("pk"))
        .order_by("-revision")
        .values("support")[:1]
    )
    rows = list(
        scan_scope_candidates(
            plant_id, configuration_id=configuration_id, meter_identity_id=meter_identity_id
        )
        .select_for_update()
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


def pay_owed_restart(scan: OutageDetectionScan, retired_at: datetime) -> None:
    """Retire exactly the cards the debt hid and clear it; the caller resets the checkpoint
    and saves the scan, whose stored row still holds the debt here."""
    rows = list(owed_restart_candidates(scan.plant_id).select_for_update().order_by("pk"))
    for row in rows:
        row.retired_at = retired_at
    OutageCandidate.objects.bulk_update(rows, ("retired_at",))
    scan.restart_owed_from = None
    scan.restart_owed_configuration = None
    scan.restart_owed_meter = None
