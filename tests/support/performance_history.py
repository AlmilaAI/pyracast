from dataclasses import dataclass
from datetime import date, datetime, timedelta

from pyracast.forecasts.models import ForecastSnapshot
from pyracast.irradiance import local_day_bounds
from pyracast.plants.models import (
    CalibrationActivation,
    CalibrationRun,
    Plant,
    PlantConfiguration,
)
from tests.support.domain import NOW, ProviderSystem, with_provider_site
from tests.support.plant_operations import half_hours, publish_snapshot, snapshot_for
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


def activated_calibration(
    system: ProviderSystem,
    configuration: PlantConfiguration,
    factor: float,
    first_training_day: date,
    activated_at: datetime,
    *,
    transfer_model: str | None = None,
) -> CalibrationRun:
    run = CalibrationRun.objects.create(
        plant_id=configuration.plant_id,
        configuration=configuration,
        binding=system.binding,
        requested_by=system.member,
        window_start=first_training_day,
        window_end=first_training_day + timedelta(days=6),
        cutoff_at=activated_at,
        completed_at=activated_at,
        status="ready",
        factor=factor,
        result={
            "training_day_dates": [
                (first_training_day + timedelta(days=offset)).isoformat() for offset in range(7)
            ]
        }
        | ({"transfer_model": transfer_model} if transfer_model is not None else {}),
    )
    CalibrationRun.objects.filter(pk=run.pk).update(created_at=activated_at)
    activation = CalibrationActivation.objects.create(
        plant_id=configuration.plant_id,
        configuration=configuration,
        calibration=run,
        actor=system.member,
    )
    CalibrationActivation.objects.filter(pk=activation.pk).update(created_at=activated_at)
    return run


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
        configuration = self.plant.current_configuration
        assert configuration is not None
        activated_calibration(
            self.system, configuration, 0.8, local_day(-20), NOW - timedelta(days=10)
        )
        estimated_actuals(self.system, local_day(-1), 0.25, NOW - HOUR)
        for offset in (-4, -3, -2, -1):
            self.meter(offset)


def with_provider_archive(read: SeriesReads) -> ProviderReads:
    return ProviderReads(
        with_provider_site(read.system),
        Plant.objects.get(pk=read.plant.pk),
        read.facts,
        read.client,
    )
