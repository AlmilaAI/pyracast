import logging
from dataclasses import dataclass, field
from datetime import date, timedelta
from decimal import Decimal
from http import HTTPStatus
from typing import Any

from pyracast.epias import EpiasClient, EpiasError, OfficialKgupDay
from pyracast.metering.official_evidence import UnitIdentity, unit_evidence
from pyracast.metering.official_publication_models import OfficialEdition, OfficialResource

logger = logging.getLogger(__name__)
type PlanDays = dict[date, OfficialKgupDay]


# A 500 also rests the whole account, so it stays a failure of the day.
RANGE_REFUSALS = (
    HTTPStatus.BAD_REQUEST,
    HTTPStatus.CONTENT_TOO_LARGE,
    HTTPStatus.UNPROCESSABLE_CONTENT,
)


def _month_unusable(error: EpiasError) -> bool:
    """The month's answer is of no use, but the source still answers: its days are asked alone."""
    return error.received or error.http_status in RANGE_REFUSALS or error.transport == "too_large"


@dataclass(slots=True)
class PlanMonths:
    """The months of past plans that one piece of work has read; nothing outlives the piece.

    An answer's rows name no unit. So a month is asked only once a day of it with production is
    held for the same unit, and serves its other days only while it repeats every held day hour by
    hour. Until then, and after any difference, each day is asked alone.
    """

    _read: dict[tuple[UnitIdentity, date], PlanDays] = field(default_factory=dict)

    def day(
        self,
        provider: EpiasClient,
        resource: OfficialResource,
        identity: UnitIdentity,
        day: date,
        today: date,
        deadline: float | None,
    ) -> OfficialKgupDay | None:
        first = day.replace(day=1)
        last = min((first + timedelta(days=31)).replace(day=1), today) - timedelta(days=1)
        held = _held_plans(resource, identity, first, last)
        if day > last or not any(
            Decimal(energy) for payload in held.values() for _, energy in payload
        ):
            return None
        key = identity, first
        if key not in self._read:
            self._read[key] = _month(provider, identity, first, last, deadline)
        days = self._read[key]
        # Asked of every day: one collected alone meanwhile can contradict the month.
        different = [
            held_day
            for held_day, payload in held.items()
            if days and _payload(days.get(held_day), identity) != payload
        ]
        if different:
            logger.warning(
                "official_schedule_month_differs resource=%s month=%s days=%s",
                resource.pk,
                first,
                ",".join(map(str, different)),
            )
            days = self._read[key] = {}
        return days.get(day)


def _held_plans(
    resource: OfficialResource, identity: UnitIdentity, first: date, last: date
) -> dict[date, list[Any]]:
    newest = (
        OfficialEdition.objects.filter(
            resource=resource, product="plan", target_date__range=(first, last)
        )
        .order_by("target_date", "-edition_number")
        .distinct("target_date")
    )
    return {
        edition.target_date: edition.payload
        for edition in newest
        if (edition.organization_id, edition.uevcb_id)
        == (identity.organization_id, identity.uevcb_id)
    }


def _month(
    provider: EpiasClient,
    identity: UnitIdentity,
    first: date,
    last: date,
    deadline: float | None,
) -> PlanDays:
    try:
        return provider.first_kgup_days(
            identity.organization_id, identity.uevcb_id, first, last, deadline=deadline
        )
    except EpiasError as error:
        if not _month_unusable(error):
            raise
        logger.warning(
            "official_schedule_month_unusable unit=%s month=%s error=%s",
            identity.uevcb_id,
            first,
            error,
        )
        return {}


def _payload(day: OfficialKgupDay | None, identity: UnitIdentity) -> list[Any] | None:
    evidence = unit_evidence(day, identity, day.target_date) if day else None
    return evidence.payload if evidence else None
