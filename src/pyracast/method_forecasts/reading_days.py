"""How many days and hours of readings plants have, all of them in one query."""

from collections import defaultdict
from collections.abc import Collection
from dataclasses import dataclass
from datetime import date, datetime

from django.db.models import Count, F, Max, Value
from django.db.models.functions import TruncDate, TruncHour

from pyracast.db import JsonPathCount
from pyracast.epias import TIMEZONE
from pyracast.forecast_method.levels import MIN_DAY_HOURS, MIN_METER_DAYS, MIN_METER_HOURS
from pyracast.local_time import local_day_bounds
from pyracast.metering.models import READING_ROWS
from pyracast.plants.measurements import current_meter_publications
from pyracast.plants.observations import observation_heads

DAY_HOURS = 24


@dataclass(frozen=True)
class ReadingDays:
    """At most what a calculation counts: hours of the night or of an outage are in it too."""

    days: int = 0
    hours: int = 0

    @property
    def enough(self) -> bool:
        return self.days >= MIN_METER_DAYS and self.hours >= MIN_METER_HOURS


def reading_days(plants: Collection[int], until: date, now: datetime) -> dict[int, ReadingDays]:
    """Of the days before `until`, as known at `now`; none for a plant without such a day."""
    if not plants:
        return {}
    entered = (
        observation_heads(cutoff=now)
        .filter(
            plant_id__in=plants,
            is_reverted=False,
            measurement_basis=F("plant__current_configuration__measurement_basis"),
            starts_at__lt=local_day_bounds(until, TIMEZONE.key)[0],
        )
        .order_by()
        .values_list(F("plant_id"), TruncDate("starts_at", tzinfo=TIMEZONE))
        .annotate(hours=Count(TruncHour("starts_at"), distinct=True))
    )
    from_the_market = (
        current_meter_publications(now)
        .filter(connection__plant_id__in=plants, target_date__lt=until)
        .order_by()
        .values_list(F("connection__plant_id"), "target_date")
        .annotate(hours=Max(JsonPathCount("readings", Value(READING_ROWS))))
    )
    hours: dict[int, dict[date, int]] = defaultdict(lambda: defaultdict(int))
    for plant, day, count in entered.union(from_the_market, all=True):
        hours[plant][day] = min(hours[plant][day] + count, DAY_HOURS)
    counted = {pk: [n for n in days.values() if n >= MIN_DAY_HOURS] for pk, days in hours.items()}
    return {pk: ReadingDays(len(days), sum(days)) for pk, days in counted.items()}
