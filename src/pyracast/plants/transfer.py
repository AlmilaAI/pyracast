from collections.abc import Sequence
from datetime import datetime

from pyracast.plants import tracking
from pyracast.plants.capacity import Row
from pyracast.plants.layout import single_axis_for_reference
from pyracast.plants.models import CalibrationRun, PlantConfiguration
from pyracast.plants.numerics import MODEL_VERSION

HORIZONTAL_IRRADIANCE_MODEL = "horizontal-irradiance-v1"


def tracking_modeled(configuration: PlantConfiguration, rows: Sequence[Row]) -> bool:
    """Tracker geometry needs a horizontal reference whose DC capacity is known."""
    binding = configuration.binding
    return (
        single_axis_for_reference(rows)
        and binding is not None
        and binding.dc_capacity_kw is not None
        and binding.dc_capacity_kw > 0
        and 0 <= binding.losses_percent < 100
    )


def recorded_transfer(run: CalibrationRun) -> object:
    """A calibration without `transfer_model` predates the tracker transfer: direct."""
    return run.result.get("transfer_model", MODEL_VERSION)


def _tracker_model(value: object) -> str | None:
    return next((model for model in tracking.MODELS if model == value), None)


def transfer_model(
    configuration: PlantConfiguration, calibration: CalibrationRun | None, rows: Sequence[Row]
) -> str:
    """The model a new result is computed under: a tracker plant keeps the geometry version
    its calibration was fitted under and takes the default without one."""
    if not tracking_modeled(configuration, rows):
        return MODEL_VERSION
    recorded = None if calibration is None else _tracker_model(recorded_transfer(calibration))
    return tracking.DEFAULT_MODEL if recorded is None else recorded


def calibration_matches_transfer(
    run: CalibrationRun, configuration: PlantConfiguration, rows: Sequence[Row]
) -> bool:
    recorded = recorded_transfer(run)
    if tracking_modeled(configuration, rows):
        return _tracker_model(recorded) is not None
    return recorded == MODEL_VERSION


def reference_power_mw(
    configuration: PlantConfiguration,
    start: datetime,
    end: datetime,
    power_kw: float,
    *,
    model_version: str,
    dc_capacity_mw: float,
    rows: Sequence[Row],
) -> float:
    """Uncalibrated plant-basis power for one reference interval mean under the model a
    result records."""
    if model_version != MODEL_VERSION and model_version not in tracking.MODELS:
        raise ValueError("Unknown transfer model")
    binding = configuration.binding
    if binding is None:
        raise ValueError("Missing reference site")
    power_mw = power_kw / binding.capacity_kw * dc_capacity_mw
    if (
        model_version == MODEL_VERSION
        or not tracking_modeled(configuration, rows)
        or binding.dc_capacity_kw is None
    ):
        return power_mw
    loss_free = power_kw / binding.dc_capacity_kw / (1 - binding.losses_percent / 100)
    return power_mw * tracking.interval_gain(
        start, end, loss_free, configuration.latitude, configuration.longitude, model=model_version
    )


def satellite_transfer_model(rows: Sequence[Row]) -> str:
    """Satellite GHI is irradiance, not a reference site's power: the tracker gain needs no
    reference site, and a plant without a single-axis array stays on horizontal radiation."""
    if single_axis_for_reference(rows):
        return tracking.DEFAULT_MODEL
    return HORIZONTAL_IRRADIANCE_MODEL


def irradiance_power_mw(
    configuration: PlantConfiguration,
    start: datetime,
    end: datetime,
    ghi_wm2: float,
    *,
    model_version: str,
    dc_capacity_mw: float,
) -> float:
    """Uncalibrated plant-basis power for one interval mean of global horizontal irradiance."""
    if model_version != HORIZONTAL_IRRADIANCE_MODEL and model_version not in tracking.MODELS:
        raise ValueError("Unknown transfer model")
    power_mw = dc_capacity_mw * ghi_wm2 / 1000
    if model_version == HORIZONTAL_IRRADIANCE_MODEL:
        return power_mw
    return power_mw * tracking.interval_gain_from_ghi(
        start, end, ghi_wm2, configuration.latitude, configuration.longitude, model=model_version
    )
