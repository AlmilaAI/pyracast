from dataclasses import dataclass
from datetime import date, datetime, timedelta

from pyracast.forecasts.models import ForecastSnapshot
from pyracast.local_time import local_day_bounds
from pyracast.plants.models import Plant
from tests.support.domain import NOW
from tests.support.provider_rows import (
    ProviderSystem,
    half_hours,
    publish_snapshot,
    snapshot_for,
    stored_calibration,
    with_provider_rows,
)
from tests.support.series_reads import HOUR, SeriesReads, local_day


def estimated_actuals(
    system: ProviderSystem,
    day: date,
    power_kw: float,
    collected_at: datetime,
    *,
    hours: tuple[int, int] = (0, 24),
) -> ForecastSnapshot:
    start, _ = local_day_bounds(day, system.region.timezone)
    snapshot = snapshot_for(
        system,
        day,
        collected_at=collected_at,
        source_kind="estimated_actuals",
        available_at=collected_at,
        normalized_intervals=half_hours(
            start + timedelta(hours=hours[0]), start + timedelta(hours=hours[1]), power_kw
        ),
    )
    snapshot.job.endpoint, snapshot.job.status = "estimated_actuals", "succeeded"
    snapshot.job.save(update_fields=("endpoint", "status"))
    return snapshot


@dataclass(frozen=True)
class ProviderReads(SeriesReads):
    system: ProviderSystem

    def snapshot(self, offset: int) -> ForecastSnapshot:
        day = local_day(offset)
        start, _ = local_day_bounds(day, self.system.region.timezone)
        return publish_snapshot(
            snapshot_for(self.system, day, power_kw=0.4, collected_at=min(NOW, start) - 12 * HOUR)
        )

    def seed_readings(self) -> None:
        for offset in (-2, -1, 0, 1, 2):
            self.snapshot(offset)
        stored_calibration(self.system, self.plant)
        estimated_actuals(self.system, local_day(-1), 0.25, NOW - HOUR)
        for offset in (-4, -3, -2, -1):
            self.meter(offset)


def with_provider_archive(read: SeriesReads) -> ProviderReads:
    return ProviderReads(
        with_provider_rows(read.system),
        Plant.objects.get(pk=read.plant.pk),
        read.facts,
        read.client,
    )
