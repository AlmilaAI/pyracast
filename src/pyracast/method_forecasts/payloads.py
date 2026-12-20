import json
from collections import Counter
from collections.abc import Mapping
from dataclasses import asdict
from datetime import date, datetime
from typing import cast

from django.core.serializers.json import DjangoJSONEncoder

from pyracast.forecast_method.contract import DayForecast, PlantFacts
from pyracast.irradiance import local_day_bounds
from pyracast.plants.capacity import Row
from pyracast.plants.forecasting import configuration_payload
from pyracast.plants.incident_forecasts import MethodDayPower, incident_scenario
from pyracast.plants.intervals import DEFAULT_FORECAST_INTERVAL_MINUTES
from pyracast.plants.layout import method_cap_mw
from pyracast.plants.models import PlantConfiguration
from pyracast.plants.numerics import PowerInterval, forecast
from pyracast.solar import Daylight, daylight_window

from .gate import HOUR


def _json(value: object) -> object:
    return json.loads(json.dumps(value, cls=DjangoJSONEncoder, allow_nan=False))


def hourly_power(day: DayForecast) -> tuple[PowerInterval, ...]:
    return tuple(PowerInterval(hour.start, hour.start + HOUR, hour.power_mw) for hour in day.hours)


def power_payload(
    steps: tuple[PowerInterval, ...],
    day: date,
    plant: PlantFacts,
    capacity: Row,
    resolution: int,
    measurement_basis: str,
) -> dict[str, object]:
    start, end = local_day_bounds(day, plant.timezone)
    payload = forecast(
        steps,
        start=start,
        end=end,
        resolution_minutes=resolution,
        limit_mw=method_cap_mw(capacity, measurement_basis),
        daylight=_daylight(day, plant),
    )
    if payload["complete"] is not True:
        raise ValueError("An issued day requires complete hourly power")
    return payload


def recorded_steps(steps: tuple[PowerInterval, ...], day: DayForecast) -> list[dict[str, object]]:
    return [
        {
            **asdict(step),
            "start": step.start.isoformat(),
            "end": step.end.isoformat(),
            "source": hour.source,
        }
        for step, hour in zip(steps, day.hours, strict=True)
    ]


def _daylight(day: date, plant: PlantFacts) -> Daylight:
    return daylight_window(day, plant.timezone, plant.site.latitude, plant.site.longitude)


def figures(
    day: DayForecast,
    plant: PlantFacts,
    capacity: Row,
    configuration: PlantConfiguration,
    version: str,
    slot: datetime,
    issued_at: datetime,
    *,
    label: datetime,
) -> dict[str, object]:
    steps = hourly_power(day)
    method_day = MethodDayPower(steps, _daylight(day.day, plant), capacity)
    common: Mapping[str, object] = {
        "model_version": version,
        "configuration": configuration_payload(configuration, capacity),
        "provenance": {
            "series": version,
            "slot_at": label.isoformat(),
            "issued_at": issued_at.isoformat(),
            "members": [member.value for member in day.members_used],
        },
    }
    payloads = {}
    scenarios = {}
    for resolution in (DEFAULT_FORECAST_INTERVAL_MINUTES,):
        payload = power_payload(
            steps, day.day, plant, capacity, resolution, configuration.measurement_basis
        )
        payload.update(common)
        payload["quality_flags"] = [
            flag
            for flag in cast(list[str], payload["quality_flags"])
            if flag != "unvalidated_plant_proxy"
        ]
        payloads[str(resolution)] = payload
        scenarios[str(resolution)] = incident_scenario(
            {
                "plant_id": configuration.plant_id,
                "configuration_id": configuration.pk,
                "calibration_id": None,
                "result": payload,
            },
            day.day,
            resolution,
            slot,
            method_day=method_day,
        ).scenario
    return {
        "payloads": payloads,
        "outage_scenarios": _json(scenarios),
        "stages": _json(asdict(day.stages)) if day.stages is not None else None,
        "steps": recorded_steps(steps, day),
    }


def day_diagnostics(day: DayForecast) -> dict[str, object]:
    method = asdict(day.diagnostics)
    counts = method.pop("member_meter_counts")
    result: dict[str, object] = {
        "method": _json(method),
        "members": [member.value for member in day.members_used],
        "source_counts": Counter(hour.source for hour in day.hours),
    }
    if day.status in ("short_meter_history", "short_analog_history"):
        result["history_progress"] = {
            "stage": day.status,
            "member_meter_counts": [list(pair) for pair in counts],
            "daylight_hours": day.diagnostics.analog_history_hours
            if day.status == "short_analog_history"
            else None,
        }
    return result
