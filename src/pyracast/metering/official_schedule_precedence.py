from collections.abc import Iterable
from datetime import date, timedelta

from django.db.models import Exists, F, OuterRef, Q, QuerySet

from pyracast.metering.models import (
    OfficialScheduleMapping,
    OfficialScheduleSnapshot,
    OfficialScheduleSource,
)


def covers_day(day: date | OuterRef) -> Q:
    return Q(starts_on__lte=day) & (Q(ends_before__isnull=True) | Q(ends_before__gt=day))


def _manual_mapping(plant: OuterRef, day: date | OuterRef) -> Exists:
    return Exists(
        OfficialScheduleMapping.objects.filter(
            covers_day(day),
            plant_id=plant,
            source=OfficialScheduleSource.MANUAL,
            revoked_at__isnull=True,
        )
    )


def preferred_schedule_mappings(
    candidates: QuerySet[OfficialScheduleMapping], day: date | OuterRef
) -> QuerySet[OfficialScheduleMapping]:
    return candidates.filter(
        covers_day(day),
        Q(source=OfficialScheduleSource.MANUAL)
        | ~_manual_mapping(
            OuterRef("plant_id"), OuterRef(day) if isinstance(day, OuterRef) else day
        ),
    )


def preferred_schedule_snapshots(
    candidates: QuerySet[OfficialScheduleSnapshot],
) -> QuerySet[OfficialScheduleSnapshot]:
    return candidates.filter(
        Q(mapping__ends_before__isnull=True) | Q(mapping__ends_before__gt=F("target_date")),
        Q(mapping__source=OfficialScheduleSource.MANUAL)
        | ~_manual_mapping(OuterRef("mapping__plant_id"), OuterRef("target_date")),
        mapping__starts_on__lte=F("target_date"),
    )


def preferred_schedule_days(
    mappings: Iterable[OfficialScheduleMapping], first: date, last: date
) -> dict[date, OfficialScheduleMapping]:
    preferred: dict[date, OfficialScheduleMapping] = {}
    for mapping in mappings:
        start = max(first, mapping.starts_on)
        end = min(last + timedelta(days=1), mapping.ends_before or last + timedelta(days=1))
        for offset in range((end - start).days):
            day = start + timedelta(days=offset)
            if mapping.source == OfficialScheduleSource.MANUAL or day not in preferred:
                preferred[day] = mapping
    return preferred
