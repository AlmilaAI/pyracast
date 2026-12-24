from abc import abstractmethod
from collections.abc import Iterator
from datetime import UTC, date, datetime
from math import isfinite
from typing import Any, Protocol

from django.core.exceptions import ValidationError
from django.db.models import OuterRef, QuerySet, Subquery

from pyracast.errors import UNEXPECTED
from pyracast.plants.capacity import (
    Row,
)
from pyracast.plants.intervals import FORECAST_INTERVAL_MINUTES
from pyracast.plants.models import (
    Plant,
    PlantConfiguration,
)
from pyracast.solar import (
    forecast_cutoff,
)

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


def configuration_payload(configuration: PlantConfiguration, capacity: Row) -> dict[str, object]:
    return {
        "id": configuration.pk,
        "revision": configuration.revision,
        "dc_capacity_mw": capacity.dc_capacity_mw,
        "inverter_capacity_mw": capacity.inverter_capacity_mw,
        "export_limit_mw": capacity.export_limit_mw,
        "measurement_basis": configuration.measurement_basis,
    }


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
