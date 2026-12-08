from collections.abc import Iterable
from dataclasses import dataclass

from pyracast.metering.models import (
    EpiasConnectionRevision,
    OfficialScheduleMapping,
    OfficialScheduleSource,
)
from pyracast.metering.operations import code_held_continuously
from pyracast.plants.models import Plant


@dataclass(frozen=True, slots=True)
class PlanIdentity:
    """What makes two automatic plan links the same: market unit and organization numbers are
    renumbered by the market and are not part of it."""

    plant_id: int
    plant_code: str | None
    unit_codes: frozenset[str]


def plan_identity(plant_id: int, plant_code: str | None, unit_codes: Iterable[str]) -> PlanIdentity:
    return PlanIdentity(plant_id, plant_code, frozenset(unit_codes))


def mapping_plan_identity(mapping: OfficialScheduleMapping) -> PlanIdentity:
    return plan_identity(
        mapping.plant_id,
        mapping.plant_eic,
        (unit.uevcb_eic for unit in mapping.units.all()),
    )


def continues_plan_link(
    current: OfficialScheduleMapping, source: EpiasConnectionRevision, identity: PlanIdentity
) -> bool:
    verified = current.verified_revision
    return (
        verified is not None
        and current.plant_eic is not None
        and mapping_plan_identity(current) == identity
        and code_held_continuously(
            current.plant, current.plant_eic, since=verified, through=source.connected_at
        )
    )


def vetoed(plant: Plant, identity: PlanIdentity) -> bool:
    removed = OfficialScheduleMapping.objects.filter(
        plant=plant,
        source=OfficialScheduleSource.EPIAS_PMS,
        plant_eic=identity.plant_code,
        revoked_by__isnull=False,
    ).prefetch_related("units")
    return any(mapping_plan_identity(mapping) == identity for mapping in removed)
