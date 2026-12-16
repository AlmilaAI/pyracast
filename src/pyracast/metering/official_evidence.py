from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any

from pyracast.epias import (
    EpiasCall,
    EpiasError,
    OfficialKgupDay,
    OfficialKgupHour,
    kgup_day_bounds,
    publication_digest,
)
from pyracast.metering.official_publication_models import EditionProof, OfficialEdition


@dataclass(frozen=True, slots=True)
class UnitIdentity:
    organization_id: int
    uevcb_id: int
    uevcb_eic: str


@dataclass(frozen=True, slots=True)
class Evidence:
    payload: list[Any]
    retrieved_at: datetime
    digests: tuple[str, ...]
    revision: str = ""
    unit: UnitIdentity | None = None

    @property
    def content_hash(self) -> str:
        if self.unit is None:
            return publication_digest(self.payload)
        return publication_digest(
            [
                self.unit.organization_id,
                self.unit.uevcb_id,
                self.unit.uevcb_eic,
                "MWh",
                self.payload,
            ]
        )

    @property
    def proof(self) -> EditionProof:
        if len(self.digests) == 1:
            return EditionProof.SINGLE_PAGE
        return EditionProof.PROVIDER_REVISION if self.revision else EditionProof.UNPROVEN_MULTIPAGE


def unit_evidence(day: OfficialKgupDay, unit: UnitIdentity, target: date) -> Evidence | None:
    if (day.organization_id, day.uevcb_id, day.target_date) != (
        unit.organization_id,
        unit.uevcb_id,
        target,
    ):
        raise EpiasError("epias_schedule_identity_mismatch", call=EpiasCall.PLAN, received=True)
    if not day.hours:
        return None
    start, end = (t.astimezone(UTC) for t in kgup_day_bounds(target))
    hour = timedelta(hours=1)
    if tuple(h.interval_start for h in day.hours) != tuple(
        start + i * hour for i in range((end - start) // hour)
    ):
        raise EpiasError("epias_official_schedule_partial", call=EpiasCall.PLAN, received=True)
    if (
        day.page_count != len(day.page_digests)
        or day.page_count < 1
        or any(len(d) != 64 for d in day.page_digests)
    ):
        raise EpiasError("invalid_epias_pagination", call=EpiasCall.PLAN, received=True)
    if any(
        not h.planned_mwh.is_finite()
        or not 0 <= h.planned_mwh < Decimal("1e9")
        or h.planned_mwh != h.planned_mwh.quantize(Decimal(".000001"))
        for h in day.hours
    ):
        raise EpiasError("invalid_epias_energy", call=EpiasCall.PLAN, received=True)
    payload = [
        [h.interval_start.astimezone(UTC).isoformat(), format(h.planned_mwh, ".6f")]
        for h in day.hours
    ]
    return Evidence(
        payload, day.retrieved_at, day.page_digests, day.provider_revision_token or "", unit
    )


def as_day(edition: OfficialEdition) -> OfficialKgupDay:
    if edition.organization_id is None or edition.uevcb_id is None:
        raise ValueError("Expected a unit edition")
    return OfficialKgupDay(
        edition.organization_id,
        edition.uevcb_id,
        edition.target_date,
        edition.retrieved_at,
        tuple(
            OfficialKgupHour(datetime.fromisoformat(stamp), Decimal(value))
            for stamp, value in edition.payload
        ),
        edition.page_count,
        tuple(edition.page_digests),
        edition.provider_revision_token or None,
    )


@dataclass(frozen=True, slots=True)
class CoherenceProof:
    proven: bool
    reason: str
    revision_token: str | None


def coherence(days: tuple[OfficialKgupDay, ...]) -> CoherenceProof:
    if len(days) == 1 and days[0].page_count == 1:
        return CoherenceProof(True, "single_page", days[0].provider_revision_token)
    tokens = {day.provider_revision_token for day in days}
    if len(tokens) == 1 and (token := tokens.pop()):
        return CoherenceProof(True, "provider_revision", token)
    return CoherenceProof(False, "coherence_unproven", None)
