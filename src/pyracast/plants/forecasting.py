from abc import abstractmethod
from collections.abc import Iterator
from datetime import UTC, date, datetime
from math import isfinite
from typing import Any, Protocol

from django.core.exceptions import ValidationError
from django.db.models import OuterRef, QuerySet, Subquery

from pyracast.errors import UNEXPECTED
from pyracast.forecasts.capacity_normalization import normalization_provenance
from pyracast.forecasts.faults import snapshot_row
from pyracast.forecasts.models import ForecastSnapshot
from pyracast.forecasts.sources import snapshot_rows
from pyracast.irradiance import local_day_bounds
from pyracast.plants.capacity import (
    Row,
    covering,
    in_force,
    local_day,
)
from pyracast.plants.intervals import FORECAST_INTERVAL_MINUTES
from pyracast.plants.models import (
    CalibrationActivation,
    CalibrationRun,
    CalibrationStatus,
    Plant,
    PlantConfiguration,
)
from pyracast.plants.numerics import PowerInterval, forecast
from pyracast.plants.transfer import (
    calibration_matches_transfer,
    reference_power_mw,
    tracking_modeled,
)
from pyracast.solar import Daylight, TimeWindows, daylight_energy_windows, daylight_window

SCENARIO_STATUSES = ("estimated", "planned", "unknown_impact")
SUMMARY_FIGURES = ("energy_mwh", "partial_energy_mwh", "coverage_fraction")


class MeterPoint(Protocol):
    @property
    @abstractmethod
    def measurement_basis(self) -> str:
        """The meter point that determines whether the export limit applies."""


def power_limit(configuration: MeterPoint, capacity: Row) -> float | None:
    limits = [capacity.inverter_capacity_mw]
    if configuration.measurement_basis == "net_export":
        limits.append(capacity.export_limit_mw)
    known = [value for value in limits if value is not None]
    return min(known) if known else None


def physical_power_ceiling_mw(capacity: Row) -> float:
    return (
        min(capacity.dc_capacity_mw, capacity.inverter_capacity_mw)
        if capacity.inverter_capacity_mw is not None
        else capacity.dc_capacity_mw
    )


def power_ceiling_mw(configuration: MeterPoint, capacity: Row) -> float:
    limit = power_limit(configuration, capacity)
    return min(capacity.dc_capacity_mw, limit) if limit is not None else capacity.dc_capacity_mw


def power_intervals(
    snapshot: ForecastSnapshot,
    configuration: PlantConfiguration,
    *,
    model_version: str,
    rows: tuple[Row, ...],
    source_intervals: tuple[dict[str, Any], ...] | None = None,
) -> tuple[PowerInterval, ...]:
    result = []
    binding = configuration.binding
    if binding is None or not isfinite(binding.capacity_kw) or binding.capacity_kw <= 0:
        raise ValueError("Invalid reference capacity")
    for row in snapshot_rows(snapshot) if source_intervals is None else source_intervals:
        with snapshot_row(row, snapshot.pk):
            begin, stop, power = _source_row(row)
        installed = in_force(rows, local_day(begin, configuration.timezone))
        result.append(
            PowerInterval(
                begin,
                stop,
                None
                if power is None or installed is None
                else reference_power_mw(
                    configuration,
                    begin,
                    stop,
                    power,
                    model_version=model_version,
                    dc_capacity_mw=installed.dc_capacity_mw,
                    rows=rows,
                ),
            )
        )
    return tuple(result)


def _source_row(row: object) -> tuple[datetime, datetime, float | None]:
    if not isinstance(row, dict):
        raise TypeError("A source interval is not an object.")
    start, end, power = row.get("start"), row.get("end"), row.get("power_kw")
    if not isinstance(start, str) or not isinstance(end, str):
        raise ValueError("Invalid source interval timestamps")
    if power is not None and (
        isinstance(power, bool)
        or not isinstance(power, int | float)
        or not isfinite(power)
        or power < 0
    ):
        raise ValueError("Invalid source power")
    for key in ("original_start", "original_end"):
        datetime.fromisoformat(row.get(key, start))
    return datetime.fromisoformat(start), datetime.fromisoformat(end), power


def _fits(
    run: CalibrationRun,
    configuration: PlantConfiguration,
    as_of: datetime,
    rows: tuple[Row, ...],
) -> bool:
    return (
        run.configuration_id == configuration.pk
        and run.binding_id == configuration.binding_id
        and run.plant_id == configuration.plant_id
        and run.status == CalibrationStatus.READY
        and run.factor is not None
        and run.completed_at is not None
        and run.completed_at <= as_of
        and run.cutoff_at <= as_of
        and run.created_at <= as_of
        and calibration_matches_transfer(run, configuration, rows)
    )


def calibration_at(
    configuration: PlantConfiguration,
    as_of: datetime,
    *,
    rows: tuple[Row, ...],
) -> CalibrationRun | None:
    activation = (
        CalibrationActivation.objects.select_related(
            "calibration__binding", "calibration__configuration"
        )
        .filter(configuration=configuration, created_at__lte=as_of)
        .order_by("-created_at", "-pk")
        .first()
    )
    if activation is None or activation.calibration is None:
        return None
    run = activation.calibration
    return run if _fits(run, configuration, as_of, rows) else None


def forecast_daylight(
    configuration: PlantConfiguration,
    target_date: date,
    source_intervals: list[dict[str, Any]] | tuple[dict[str, Any], ...],
) -> tuple[Daylight, TimeWindows]:
    daylight = daylight_window(
        target_date, configuration.timezone, configuration.latitude, configuration.longitude
    )
    windows = daylight_energy_windows(
        daylight,
        (
            (
                datetime.fromisoformat(row.get("original_start", row["start"])),
                datetime.fromisoformat(row.get("original_end", row["end"])),
            )
            for row in source_intervals
        ),
    )
    return daylight, windows


def configuration_payload(configuration: PlantConfiguration, capacity: Row) -> dict[str, object]:
    return {
        "id": configuration.pk,
        "revision": configuration.revision,
        "dc_capacity_mw": capacity.dc_capacity_mw,
        "inverter_capacity_mw": capacity.inverter_capacity_mw,
        "export_limit_mw": capacity.export_limit_mw,
        "measurement_basis": configuration.measurement_basis,
    }


def forecast_payload(
    configuration: PlantConfiguration,
    snapshot: ForecastSnapshot,
    calibration: CalibrationRun | None,
    target_date: date,
    resolution_minutes: int,
    *,
    model_version: str,
    rows: tuple[Row, ...],
) -> dict[str, object]:
    capacity = covering(rows, target_date)
    limit = power_limit(configuration, capacity)
    start, end = local_day_bounds(target_date, configuration.timezone)
    selected = snapshot_rows(snapshot)
    intervals = power_intervals(
        snapshot, configuration, model_version=model_version, source_intervals=selected, rows=rows
    )
    daylight, energy_windows = forecast_daylight(configuration, target_date, selected)
    result = forecast(
        intervals,
        start=start,
        end=end,
        resolution_minutes=resolution_minutes,
        limit_mw=limit,
        factor=calibration.factor
        if calibration is not None and calibration.factor is not None
        else 1,
        daylight=daylight,
        energy_windows=energy_windows,
    )
    flags = list(result["quality_flags"]) if isinstance(result["quality_flags"], list) else []
    result["model_version"] = model_version
    flags.extend(
        (
            "unvalidated_reference_transfer",
            "assumed_tracker_geometry"
            if tracking_modeled(configuration, rows)
            else "geometry_not_modeled",
        )
    )
    if calibration is None:
        flags.append("uncalibrated")
    elif calibration.result.get("provisional_production"):
        flags.append("provisional_production_calibration")
    if limit is None:
        flags.append("output_limit_unknown")
    result["quality_flags"] = flags
    result["configuration"] = configuration_payload(configuration, capacity)
    result["provenance"] = {
        "selection_policy": "single-snapshot-forecast-projection-v1",
        "snapshot_id": snapshot.pk,
        "binding_id": configuration.binding_id,
        "capacity_normalization": normalization_provenance(snapshot),
        "source_kind": snapshot.source_kind,
        "collected_at": snapshot.collected_at.isoformat(),
        "lead_hours": (start - snapshot.collected_at).total_seconds() / 3600,
        "issued_at": snapshot.issued_at.isoformat() if snapshot.issued_at else None,
        "calibration_id": calibration.pk if calibration else None,
        "calibration_assessment": calibration.assessment if calibration else "uncalibrated",
        "calibration_cutoff_at": calibration.cutoff_at.isoformat() if calibration else None,
        "calibration_dataset_sha256": calibration.dataset_sha256 if calibration else None,
    }
    return result


def require_resolution(resolution_minutes: int) -> None:
    if isinstance(resolution_minutes, bool) or resolution_minutes not in FORECAST_INTERVAL_MINUTES:
        raise ValidationError(UNEXPECTED)


def stored_scenario(scenario: object) -> None:
    scenario = _stored_object(scenario)
    if scenario["status"] not in SCENARIO_STATUSES:
        raise ValueError("A stored outage scenario has no known status.")
    stored_instant(scenario["evaluated_at"])
    revisions = scenario["incident_revision_ids"]
    if not isinstance(revisions, list) or any(type(revision) is not int for revision in revisions):
        raise TypeError("Stored outage revision IDs are not an array of integers.")
    for incident in _stored_rows(scenario["incidents"]):
        _stored_fields(
            incident,
            (int,),
            "id",
            "incident_id",
            "revision_id",
            "revision",
            "declared_configuration_id",
        )
        _stored_fields(incident, (str,), "kind", "title", "notes", "recorded_at", "starts_at")
        _stored_fields(incident, (str, type(None)), "ends_at", "cancelled_at")
        _stored_fields(incident, (str,), "effect")
        _stored_fields(incident, (list,), "stations_out")
        # Scenarios frozen before effects hold the three old figures instead.
        _stored_figures(incident, "available_dc_mw", "available_inverter_mw", "available_export_mw")
    stored_result(scenario["result"])


def stored_result(result: object) -> dict[str, Any]:
    result = _stored_object(result)
    _stored_flags(result["quality_flags"])
    _stored_fields(result, (bool,), "complete")
    _stored_fields(result, (int,), "resolution_minutes")
    _stored_figures(result, *SUMMARY_FIGURES, "limit_mw")
    for key in ("start", "end"):
        if key in result:
            stored_instant(result[key])
    if "daylight" in result:
        _stored_daylight(result["daylight"])
    if "configuration" in result:
        configuration = _stored_object(result["configuration"])
        _stored_fields(configuration, (int,), "id", "revision")
        _stored_fields(configuration, (str,), "measurement_basis")
        _stored_figures(configuration, "dc_capacity_mw", "inverter_capacity_mw", "export_limit_mw")
    for row in _stored_rows(result["intervals"]):
        stored_instant(row["start"])
        stored_instant(row["end"])
        _stored_fields(row, (bool,), "complete")
        _stored_figures(row, *SUMMARY_FIGURES, "mean_power_mw")
        if "quality_flags" in row:
            _stored_flags(row["quality_flags"])
    return result


def _stored_daylight(value: object) -> None:
    daylight = _stored_object(value)
    _stored_fields(daylight, (str,), "status")
    _stored_fields(daylight, (str, type(None)), "sunrise", "sunset")
    _stored_fields(daylight, (bool,), "complete")
    _stored_figures(
        daylight,
        *SUMMARY_FIGURES,
        "duration_seconds",
        "coverage_seconds",
        "valid_coverage_seconds",
        "input_coverage_seconds",
        "input_coverage_fraction",
    )
    if "windows" in daylight:
        for row in _stored_rows(daylight["windows"]):
            if stored_instant(row["end"]) <= stored_instant(row["start"]):
                raise ValueError("A stored daylight window does not end after it starts.")


def _stored_object(value: object) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise TypeError("A stored record is not an object.")
    return value


def _stored_rows(value: object) -> Iterator[dict[str, Any]]:
    if not isinstance(value, list):
        raise TypeError("Stored rows are not an array.")
    return (_stored_object(row) for row in value)


def _stored_flags(value: object) -> None:
    if not isinstance(value, list) or any(not isinstance(flag, str) for flag in value):
        raise TypeError("Stored quality flags are not an array of strings.")


def _stored_fields(row: dict[str, Any], allowed: tuple[type, ...], *keys: str) -> None:
    if any(key in row and type(row[key]) not in allowed for key in keys):
        raise TypeError("A stored field has an invalid type.")


def _stored_figures(row: dict[str, Any], *keys: str) -> None:
    for key in keys:
        stored_figure(row.get(key))


def stored_figure(value: object) -> float | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int | float):
        raise TypeError("A stored figure is not a number.")
    number = float(value)
    if not isfinite(number):
        raise ValueError("A stored figure is not finite.")
    return number


def stored_instant(value: object) -> datetime:
    if not isinstance(value, str):
        raise TypeError("A stored instant is not text.")
    moment = datetime.fromisoformat(value)
    if moment.utcoffset() is None:
        raise ValueError("A stored instant has no UTC offset.")
    return moment.astimezone(UTC)


def _known_configurations(now: datetime) -> QuerySet[PlantConfiguration]:
    return PlantConfiguration.objects.filter(created_at__lte=now).order_by("-created_at", "-pk")


def with_latest_known_configuration(plants: QuerySet[Plant], now: datetime) -> QuerySet[Plant]:
    newest = _known_configurations(now).filter(plant_id=OuterRef("pk"))
    return plants.select_related("current_configuration").annotate(
        latest_known_configuration_id=Subquery(newest.values("pk")[:1])
    )


def _configuration_before_cutoff(
    plant: Plant, target_date: date, now: datetime
) -> PlantConfiguration | None:
    from pyracast.plants.forecast_archive import forecast_cutoff

    if plant.current_configuration_id and plant.current_configuration_id == getattr(
        plant, "latest_known_configuration_id", None
    ):
        current = plant.current_configuration
        if current is not None and current.created_at < forecast_cutoff(target_date, current):
            return current
    return next(
        (
            candidate
            for candidate in _known_configurations(now).filter(plant=plant)
            if candidate.created_at < forecast_cutoff(target_date, candidate)
        ),
        None,
    )


def missing_forecast(plant: Plant, target_date: date, now: datetime) -> dict[str, object]:
    configuration = _configuration_before_cutoff(plant, target_date, now)
    return {
        "plant_id": plant.pk,
        "date": target_date.isoformat(),
        "timezone": plant.region.timezone,
        "as_of": now.astimezone(UTC).isoformat(),
        "configuration_id": configuration.pk if configuration else None,
        "freshness": "missing",
        "stale_reason": None,
        "unavailable_reason": "forecast_unavailable"
        if configuration is not None
        else "configuration_unavailable",
        "result": None,
        "outage_scenario": None,
        "provisional_record_days": None,
        "issue": None,
        "selection": None,
    }
