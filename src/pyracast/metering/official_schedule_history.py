from collections.abc import Collection, Mapping
from dataclasses import dataclass
from datetime import date
from functools import reduce
from operator import or_
from typing import TYPE_CHECKING, Any

from django.db.models import Exists, F, OuterRef, Q, Subquery

from pyracast.epias import SCHEDULE_ORG_BATCH
from pyracast.metering.models import (
    EpiasJobError,
    EpiasJobStatus,
    OfficialScheduleJob,
    OfficialScheduleMapping,
    OfficialScheduleSource,
    OfficialScheduleUnit,
)
from pyracast.metering.official_acquisition import Scope
from pyracast.metering.official_publication_models import OfficialAttempt, OfficialEdition
from pyracast.metering.official_schedule_knowledge import complete_receipts
from pyracast.metering.official_schedule_policy import DAY

if TYPE_CHECKING:
    from typing import TypedDict

    from django_stubs_ext import WithAnnotations

    class _FirstPlan(TypedDict):
        first_plan: date


_SKIPPABLE_JOBS = Q(recheck_requested_at__isnull=True) & (
    Q(last_error=EpiasJobError.UNPUBLISHED_DATA)
    | Q(
        status__in=(EpiasJobStatus.PENDING, EpiasJobStatus.RUNNING, EpiasJobStatus.SUPERSEDED),
        last_error="",
        repair_requested=False,
    )
)


def _unit_absent_before_first_plan(
    mapping: OfficialScheduleMapping, day: date, catalogues: Mapping[str, list[Any]]
) -> bool:
    def catalogue(product: str, **params: Any) -> list[Any]:
        return catalogues.get(Scope(product, day, params).key, [])

    organizations = catalogue("organization_list")
    plants = catalogue("plant_list")
    if not organizations or not plants:
        return False
    units = list(mapping.units.all())
    eics = {unit.uevcb_eic for unit in units}
    ids = {unit.uevcb_id for unit in units}
    matching_plants = [row for row in plants if row["eic"] == mapping.plant_eic]
    if matching_plants:
        if len(matching_plants) != 1:
            return False
        listed = catalogue("units_by_plant", pms_plant_id=matching_plants[0]["id"])
        listed_ids = {unit["id"] for unit in listed}
        if (
            len(listed_ids) != len(listed)
            or len(listed) != len(eics)
            or {unit["eic"] for unit in listed} != eics
        ):
            return False
        ids.update(listed_ids)
    elif any(row["id"] == mapping.pms_plant_id for row in plants):
        return False

    groups = (
        Scope(
            "unit_check",
            day,
            {"organization_ids": sorted(organizations[i : i + SCHEDULE_ORG_BATCH])},
        )
        for i in range(0, len(organizations), SCHEDULE_ORG_BATCH)
    )
    batches = [catalogues.get(group.key) for group in groups]
    return (
        all(batch is not None for batch in batches)
        and any(batches)
        and not any(
            unit["id"] in ids or unit["eic"] in eics for batch in batches for _, unit in batch or ()
        )
    )


def plan_history_starts(mapping_ids: Collection[int], first: date) -> dict[int, date]:
    receipts = (
        complete_receipts()
        .filter(
            mapping_id=OuterRef("pk"),
            outcome="coherent",
            target_date__gte=OuterRef("starts_on"),
        )
        .filter(Q(mapping__ends_before__isnull=True) | Q(target_date__lt=F("mapping__ends_before")))
        .order_by("target_date")
    )
    unit_eics = OfficialScheduleUnit.objects.filter(mapping_id=OuterRef(OuterRef("pk"))).values(
        "uevcb_eic"
    )
    older_plans = OfficialAttempt.objects.filter(
        request__resource__uevcb_eic__in=unit_eics,
        request__target_date__gte=OuterRef("starts_on"),
        request__target_date__lt=OuterRef("first_plan"),
        uevcb_id__isnull=False,
    )
    mappings: list[WithAnnotations[OfficialScheduleMapping, _FirstPlan]] = list(
        OfficialScheduleMapping.objects.filter(
            pk__in=mapping_ids, source=OfficialScheduleSource.EPIAS_PMS
        )
        .annotate(first_plan=Subquery(receipts.values("target_date")[:1]))
        .filter(first_plan__gt=first)
        .filter(first_plan__gt=F("starts_on"))
        .filter(~Exists(older_plans))
        .prefetch_related("units")
    )
    catalogues = dict(
        OfficialEdition.objects.filter(
            resource__isnull=True,
            target_date__in={mapping.first_plan - DAY for mapping in mappings},
            product__in=("plant_list", "organization_list", "units_by_plant", "unit_check"),
        )
        .order_by("scope_key", "-edition_number")
        .distinct("scope_key")
        .values_list("scope_key", "payload")
    )
    return {
        mapping.pk: mapping.first_plan
        for mapping in mappings
        if _unit_absent_before_first_plan(mapping, mapping.first_plan - DAY, catalogues)
    }


def before_plan_history(starts: Mapping[int, date]) -> Q:
    return reduce(
        or_,
        (Q(mapping_id=mapping_id, target_date__lt=day) for mapping_id, day in starts.items()),
        Q(pk__in=()),
    )


def pre_market_jobs(starts: Mapping[int, date]) -> Q:
    return before_plan_history(starts) & _SKIPPABLE_JOBS


@dataclass(frozen=True, slots=True)
class PlanHistory:
    starts: Mapping[int, date]
    earlier_jobs: frozenset[tuple[int, date]]

    @classmethod
    def read(cls, mapping_ids: Collection[int], first: date) -> PlanHistory:
        starts = plan_history_starts(mapping_ids, first)
        # An actual fault still needs attention when it predates the inferred start.
        earlier_jobs = frozenset(
            OfficialScheduleJob.objects.filter(before_plan_history(starts))
            .exclude(_SKIPPABLE_JOBS)
            .values_list("mapping_id", "target_date")
        )
        return cls(starts, earlier_jobs)

    def expected_days[M: OfficialScheduleMapping](self, days: dict[date, M]) -> dict[date, M]:
        if not self.starts:
            return days
        return {
            day: mapping
            for day, mapping in days.items()
            if day >= self.starts.get(mapping.pk, day) or (mapping.pk, day) in self.earlier_jobs
        }
