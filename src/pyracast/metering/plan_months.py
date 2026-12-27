import logging
from dataclasses import dataclass, field
from datetime import date, timedelta
from decimal import Decimal
from typing import Any

from pyracast.epias import EpiasClient, EpiasError, OfficialKgupDay
from pyracast.metering.official_evidence import UnitIdentity, unit_evidence
from pyracast.metering.official_publication_models import OfficialEdition, OfficialResource

logger = logging.getLogger(__name__)
type PlanDays = dict[date, OfficialKgupDay]


def _month_unusable(error: EpiasError) -> bool:
    """The month's answer is of no use, but the source still answers: its days are asked alone."""
    return error.received or error.http_status == 400 or error.transport == "too_large"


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
        key = identity, first
        if key not in self._read:
            following = (first + timedelta(days=31)).replace(day=1)
            last = min(following, today) - timedelta(days=1)
            held = _held_plans(resource, identity, first, last)
            if day > last or not any(
                Decimal(energy) for payload in held.values() for _, energy in payload
            ):
                return None
            self._read[key] = _confirmed_month(
                provider, resource, identity, held, first, last, deadline
            )
        return self._read[key].get(day)


def _held_plans(
    resource: OfficialResource, identity: UnitIdentity, first: date, last: date
) -> dict[date, list[Any]]:
    return dict(
        OfficialEdition.objects.filter(
            resource=resource,
            product="plan",
            target_date__range=(first, last),
            organization_id=identity.organization_id,
            uevcb_id=identity.uevcb_id,
        )
        .order_by("target_date", "-edition_number")
        .distinct("target_date")
        .values_list("target_date", "payload")
    )


def _confirmed_month(
    provider: EpiasClient,
    resource: OfficialResource,
    identity: UnitIdentity,
    held: dict[date, list[Any]],
    first: date,
    last: date,
    deadline: float | None,
) -> PlanDays:
    try:
        days = provider.first_kgup_days(
            identity.organization_id, identity.uevcb_id, first, last, deadline=deadline
        )
    except EpiasError as error:
        if not _month_unusable(error):
            raise
        logger.warning(
            "official_schedule_month_unusable resource=%s month=%s error=%s",
            resource.pk,
            first,
            error,
        )
        return {}
    different = [
        day for day, payload in held.items() if _payload(days.get(day), identity) != payload
    ]
    if different:
        logger.warning(
            "official_schedule_month_differs resource=%s month=%s days=%s",
            resource.pk,
            first,
            ",".join(map(str, different)),
        )
        return {}
    return days


def _payload(day: OfficialKgupDay | None, identity: UnitIdentity) -> list[Any] | None:
    evidence = unit_evidence(day, identity, day.target_date) if day else None
    return evidence.payload if evidence else None
