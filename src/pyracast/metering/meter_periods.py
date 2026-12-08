"""A meter period is the unbroken run of revisions of one connection that measure the same meter:
the same plant code and realtime id, a settlement id that is unchanged or learnt, and no other
connection holding the code in between. Collection, outage scope and settlement evidence carry
across the revisions of one period; every activation keeps its own fence."""

from typing import TYPE_CHECKING

from django.db.models import OuterRef, Q, Subquery

from pyracast.metering.models import EpiasConnection, EpiasConnectionRevision

if TYPE_CHECKING:
    from pyracast.metering.operations import VerifiedMeter


def held_since(previous: EpiasConnectionRevision) -> bool:
    """Whether another connection recorded the code after this revision; read under the code
    lock, which every revision writer holds."""
    return (
        EpiasConnectionRevision.objects.filter(eic=previous.eic, pk__gt=previous.pk)
        .exclude(connection_id=previous.connection_id)
        .exists()
    )


def next_meter_period_start(
    previous: EpiasConnectionRevision | None,
    previous_settlement_id: int | None,
    meter: VerifiedMeter,
    settlement_id: int | None,
    revision: int,
) -> int:
    if (
        previous is None
        or previous.revision != revision - 1
        or (previous.eic, previous.provider_plant_id) != (meter.eic, meter.provider_plant_id)
        or (previous_settlement_id is not None and previous_settlement_id != settlement_id)
        or held_since(previous)
    ):
        return revision
    return previous.meter_period_start


def meter_period_start(connection: EpiasConnection) -> int:
    start = (
        EpiasConnectionRevision.objects.filter(connection=connection, revision=connection.revision)
        .values_list("meter_period_start", flat=True)
        .first()
    )
    return connection.revision if start is None else start


def meter_period_jobs(connection: EpiasConnection, *, prefix: str = "") -> Q:
    """Collection jobs of the connection's current meter period, every activation of it."""
    return Q(
        **{
            f"{prefix}connection": connection,
            f"{prefix}connection_revision__gte": meter_period_start(connection),
            f"{prefix}connection_revision__lte": connection.revision,
        }
    )


def current_meter_period_start() -> Subquery:
    """The meter period start of the outer revision's connection at its current revision."""
    return Subquery(
        EpiasConnectionRevision.objects.filter(
            connection_id=OuterRef("connection_id"), revision=OuterRef("connection__revision")
        ).values("meter_period_start")[:1]
    )


def meter_period_first_revision() -> Subquery:
    """The first revision of the outer revision's meter period: the period's identity."""
    return Subquery(
        EpiasConnectionRevision.objects.filter(
            connection_id=OuterRef("connection_id"), revision=OuterRef("meter_period_start")
        ).values("pk")[:1]
    )
