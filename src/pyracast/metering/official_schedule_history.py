from collections import defaultdict
from collections.abc import Collection, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime
from typing import TYPE_CHECKING, Any

from django.core.cache.backends.locmem import LocMemCache
from django.db.models import OuterRef, Subquery
from django.db.models.functions import Least

from pyracast.epias import SCHEDULE_ORG_BATCH, publication_digest
from pyracast.metering.models import (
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

    class _Activity(TypedDict):
        first_activity: date | None


_ABSENCE_CACHE = LocMemCache("plan_catalogue_absence", {"OPTIONS": {"MAX_ENTRIES": 8192}})


def _unit_check_keys(day: date, organizations: list[int]) -> Iterable[str]:
    for i in range(0, len(organizations), SCHEDULE_ORG_BATCH):
        yield Scope(
            "unit_check",
            day,
            {"organization_ids": sorted(organizations[i : i + SCHEDULE_ORG_BATCH])},
        ).key


def _unit_absent(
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

    batches = [catalogues.get(key) for key in _unit_check_keys(day, organizations)]
    return (
        all(batch is not None for batch in batches)
        and any(batches)
        and not any(
            unit["id"] in ids or unit["eic"] in eics for batch in batches for _, unit in batch or ()
        )
    )


def _activity(
    mapping_ids: Collection[int], known_by: datetime | None
) -> list[WithAnnotations[OfficialScheduleMapping, _Activity]]:
    receipts = complete_receipts().filter(mapping_id=OuterRef("pk"))
    attempts = OfficialAttempt.objects.filter(
        request__resource__uevcb_eic__in=OfficialScheduleUnit.objects.filter(
            mapping_id=OuterRef(OuterRef("pk"))
        ).values("uevcb_eic"),
        request__target_date__gte=OuterRef("starts_on"),
        uevcb_id__isnull=False,
    )
    if known_by is not None:
        receipts = receipts.filter(knowledge__available_at__lte=known_by)
        attempts = attempts.filter(started_at__lte=known_by)
    return list(
        OfficialScheduleMapping.objects.filter(
            pk__in=mapping_ids, source=OfficialScheduleSource.EPIAS_PMS
        )
        .annotate(
            first_activity=Least(
                Subquery(receipts.order_by("target_date").values("target_date")[:1]),
                Subquery(
                    attempts.order_by("request__target_date").values("request__target_date")[:1]
                ),
            )
        )
        .filter(first_activity__isnull=False)
        .prefetch_related("units")
    )


def _catalogue_absences(
    candidates: Sequence[tuple[OfficialScheduleMapping, date]], known_by: datetime | None
) -> frozenset[tuple[int, date]]:
    if not candidates:
        return frozenset()
    editions = OfficialEdition.objects.filter(
        resource__isnull=True,
        target_date__in={day for _, day in candidates},
        product__in=("plant_list", "organization_list", "units_by_plant", "unit_check"),
    )
    if known_by is not None:
        editions = editions.filter(retrieved_at__lte=known_by, created_at__lte=known_by)
    versions: dict[date, dict[str, tuple[int, str]]] = defaultdict(dict)
    for day, key, pk, digest in (
        editions.order_by("scope_key", "-edition_number")
        .distinct("scope_key")
        .values_list("target_date", "scope_key", "pk", "content_sha256")
    ):
        versions[day][key] = pk, digest
    keys = {
        (mapping.pk, day): publication_digest(
            [
                day,
                mapping.plant_eic,
                mapping.pms_plant_id,
                sorted((unit.uevcb_id, unit.uevcb_eic) for unit in mapping.units.all()),
                versions[day],
            ]
        )
        for mapping, day in candidates
    }
    results = _ABSENCE_CACHE.get_many(keys.values())
    missing = [
        (mapping, day) for mapping, day in candidates if keys[mapping.pk, day] not in results
    ]
    catalogue_keys = {
        Scope(product, day, {}).key
        for _, day in missing
        for product in ("plant_list", "organization_list")
    }
    observed = {key: pk for rows in versions.values() for key, (pk, _) in rows.items()}
    catalogue = dict(
        OfficialEdition.objects.filter(
            pk__in=[observed[key] for key in catalogue_keys & observed.keys()]
        ).values_list("scope_key", "payload")
    )
    scoped: set[str] = set()
    for mapping, day in missing:
        organizations = catalogue.get(Scope("organization_list", day, {}).key, [])
        scoped.update(_unit_check_keys(day, organizations))
        scoped.update(
            Scope("units_by_plant", day, {"pms_plant_id": row["id"]}).key
            for row in catalogue.get(Scope("plant_list", day, {}).key, ())
            if row["eic"] == mapping.plant_eic
        )
    catalogue.update(
        OfficialEdition.objects.filter(
            pk__in=[observed[key] for key in scoped & observed.keys()]
        ).values_list("scope_key", "payload")
    )
    fresh = {
        keys[mapping.pk, day]: _unit_absent(mapping, day, catalogue) for mapping, day in missing
    }
    _ABSENCE_CACHE.set_many(fresh, timeout=None)
    results.update(fresh)
    return frozenset(identity for identity, key in keys.items() if results[key])


@dataclass(frozen=True, slots=True)
class PlanHistory:
    absent: frozenset[tuple[int, date]]

    @classmethod
    def read(
        cls,
        mapping_ids: Collection[int],
        first: date,
        last: date | None = None,
        *,
        known_by: datetime | None = None,
    ) -> PlanHistory:
        mappings = {
            mapping.pk: mapping
            for mapping in _activity(mapping_ids, known_by)
            if mapping.first_activity is not None
            and mapping.first_activity > max(first, mapping.starts_on)
        }
        rows = OfficialScheduleJob.objects.filter(mapping_id__in=mappings, target_date__gte=first)
        if last is not None:
            rows = rows.filter(target_date__lte=last)
        candidates = [
            (mapping, day)
            for pk, day in rows.values_list("mapping_id", "target_date")
            if (mapping := mappings[pk]).first_activity is not None
            and mapping.starts_on <= day < mapping.first_activity
        ]
        return cls(_catalogue_absences(candidates, known_by))

    def expected_days[M: OfficialScheduleMapping](self, days: dict[date, M]) -> dict[date, M]:
        return {
            day: mapping for day, mapping in days.items() if (mapping.pk, day) not in self.absent
        }

    def spans(
        self, mapping_id: int, first: date, end: date | None
    ) -> Iterator[tuple[date, date | None]]:
        for day in sorted(
            day
            for key, day in self.absent
            if key == mapping_id and day >= first and (end is None or day < end)
        ):
            if first < day:
                yield first, day
            first = day + DAY
        if end is None or first < end:
            yield first, end
