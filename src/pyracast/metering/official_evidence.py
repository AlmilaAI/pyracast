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
class FinalUnit:
    unit: UnitIdentity
    dated_organization: bool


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


def _revision_token(token: str | None) -> str:
    if token is None or not token.strip() or len(token) > 128:
        return ""
    return token


def check_unit_day(day: OfficialKgupDay, organization_id: int, uevcb_id: int, target: date) -> None:
    if (day.organization_id, day.uevcb_id, day.target_date) != (
        organization_id,
        uevcb_id,
        target,
    ):
        raise EpiasError("epias_schedule_identity_mismatch", call=EpiasCall.PLAN, received=True)
    if (
        day.retrieved_at.utcoffset() is None
        or day.page_count != len(day.page_digests)
        or any(len(d) != 64 for d in day.page_digests)
    ):
        raise EpiasError("invalid_epias_pagination", call=EpiasCall.PLAN, received=True)
    if not day.hours:
        if day.page_count > 1:
            raise EpiasError("epias_official_schedule_partial", call=EpiasCall.PLAN, received=True)
        return
    if day.page_count < 1:
        raise EpiasError("invalid_epias_pagination", call=EpiasCall.PLAN, received=True)
    start, end = (t.astimezone(UTC) for t in kgup_day_bounds(target))
    hour = timedelta(hours=1)
    if tuple(h.interval_start for h in day.hours) != tuple(
        start + i * hour for i in range((end - start) // hour)
    ):
        raise EpiasError("epias_official_schedule_partial", call=EpiasCall.PLAN, received=True)
    if any(
        not h.planned_mwh.is_finite()
        or not 0 <= h.planned_mwh < Decimal("1e9")
        or h.planned_mwh != h.planned_mwh.quantize(Decimal(".000001"))
        for h in day.hours
    ):
        raise EpiasError("invalid_epias_energy", call=EpiasCall.PLAN, received=True)


def unit_evidence(day: OfficialKgupDay, unit: UnitIdentity, target: date) -> Evidence | None:
    check_unit_day(day, unit.organization_id, unit.uevcb_id, target)
    if not day.hours:
        return None
    payload = [
        [h.interval_start.astimezone(UTC).isoformat(), format(h.planned_mwh, ".6f")]
        for h in day.hours
    ]
    return Evidence(
        payload,
        day.retrieved_at,
        day.page_digests,
        _revision_token(day.provider_revision_token),
        unit,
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
