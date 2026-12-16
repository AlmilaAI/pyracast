from dataclasses import dataclass
from datetime import datetime
from typing import Protocol

from pyracast.epias import EpiasDay
from pyracast.metering.collection_models import MeterPeriod, MeterRequirement


@dataclass(frozen=True, slots=True)
class Receipt:
    data: EpiasDay
    available_at: datetime


def matches_period(data: EpiasDay, period: MeterPeriod) -> bool:
    feed = period.collection
    return (
        data.plant.id,
        data.plant.eic,
        data.source_kind,
        data.day,
        data.end_day or data.day,
    ) == (
        feed.provider_plant_id,
        feed.eic,
        feed.source_kind,
        period.period_start,
        period.period_end,
    )


class MeterPeriodStore(Protocol):
    def held(self, requirement: MeterRequirement) -> Receipt | None: ...
    def retain(self, requirement: MeterRequirement, receipt: Receipt) -> None: ...


store: MeterPeriodStore | None = None
