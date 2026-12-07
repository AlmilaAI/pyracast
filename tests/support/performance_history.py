from datetime import date, datetime, timedelta

from pyracast.forecasts.models import ForecastSnapshot
from pyracast.irradiance import local_day_bounds
from pyracast.plants.models import (
    CalibrationActivation,
    CalibrationRun,
    PlantConfiguration,
)
from tests.support.domain import System
from tests.support.plant_operations import half_hours, snapshot_for


def estimated_actuals(
    system: System,
    day: date,
    power_kw: float,
    collected_at: datetime,
    *,
    hours: tuple[int, int] = (0, 24),
) -> ForecastSnapshot:
    start, _ = local_day_bounds(day, system.binding.timezone)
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
    system: System,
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
