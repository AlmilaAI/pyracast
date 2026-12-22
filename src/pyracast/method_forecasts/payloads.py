import json
import logging
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import asdict
from datetime import UTC, date, datetime
from typing import cast

import numpy as np
from django.core.serializers.json import DjangoJSONEncoder

from pyracast.background.failures import log_failure
from pyracast.forecast_method.contract import DayForecast, PlantFacts
from pyracast.forecast_method.open_blend import in_force_on
from pyracast.irradiance import local_day_bounds
from pyracast.plants.capacity import Row
from pyracast.plants.forecasting import configuration_payload
from pyracast.plants.incident_forecasts import (
    MethodDayPower,
    incident_scenario,
    issue_power_intervals,
    scenario_records,
)
from pyracast.plants.intervals import DEFAULT_FORECAST_INTERVAL_MINUTES
from pyracast.plants.layout import method_cap_mw
from pyracast.plants.models import PlantConfiguration
from pyracast.plants.numerics import PowerInterval, forecast
from pyracast.plants.quarter_forecast import quarter_payload
from pyracast.shared_correction.base_record import InverterAcInService, cap_in_service
from pyracast.solar import Daylight, daylight_energy_windows, daylight_window

from .computed_day import ComputedDay
from .gate import HOUR

logger = logging.getLogger(__name__)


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
    inverter_ac: Sequence[InverterAcInService] = (),
) -> dict[str, object]:
    """`inverter_ac` is what lowered the power cap of the day's hours, if anything did."""
    steps = hourly_power(day)
    daylight = _daylight(day.day, plant)
    start, end = local_day_bounds(day.day, plant.timezone)
    limit_mw = method_cap_mw(capacity, configuration.measurement_basis)
    method_day = MethodDayPower(steps, daylight, capacity)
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
    hourly_payload = power_payload(
        steps,
        day.day,
        plant,
        capacity,
        DEFAULT_FORECAST_INTERVAL_MINUTES,
        configuration.measurement_basis,
    )
    hourly_payload.update(common)
    hourly_payload["quality_flags"] = [
        flag
        for flag in cast(list[str], hourly_payload["quality_flags"])
        if flag != "unvalidated_plant_proxy"
    ]
    incidents = scenario_records(configuration.plant_id, start, end, slot)
    hourly_scenario = incident_scenario(
        {
            "plant_id": configuration.plant_id,
            "configuration_id": configuration.pk,
            "calibration_id": None,
            "result": hourly_payload,
        },
        day.day,
        DEFAULT_FORECAST_INTERVAL_MINUTES,
        slot,
        method_day=method_day,
        configuration=configuration,
        incidents=incidents,
    ).scenario
    payloads: dict[str, dict[str, object]] = {"60": hourly_payload}
    scenarios: dict[str, dict[str, object] | None] = {"60": hourly_scenario}
    try:
        facts_index = in_force_on([item.first_day for item in plant.facts_by_date], day.day)
        layout_index = in_force_on([item.first_day for item in plant.layouts_by_date], day.day)
        if facts_index < 0 or layout_index < 0:
            raise ValueError("Missing dated facts or layout for target day")
        facts = plant.facts_by_date[facts_index]
        layout = plant.layouts_by_date[layout_index]
        if facts.export_limit_mw != limit_mw:
            raise ValueError("Dated facts export limit does not match capacity cap")
        hourly_energy_windows = daylight_energy_windows(
            daylight, ((step.start, step.end) for step in steps)
        )
        quarter_result = quarter_payload(
            hourly_payload,
            site=plant.site,
            facts=facts,
            layout=layout,
            start=start,
            end=end,
            daylight=daylight,
            energy_windows=hourly_energy_windows,
            limit_mw=limit_mw,
            factor=1.0,
            hourly_cap_mw=cap_in_service(
                np.full(len(steps), facts.export_limit_mw),
                np.array(
                    [step.start.astimezone(UTC).replace(tzinfo=None) for step in steps],
                    "datetime64[s]",
                ),
                inverter_ac,
            ),
            provenance_extra=None,
        )
        quarter_steps = issue_power_intervals(quarter_result, 15)
        quarter_scenario = incident_scenario(
            {
                "plant_id": configuration.plant_id,
                "configuration_id": configuration.pk,
                "calibration_id": None,
                "result": quarter_result,
            },
            day.day,
            15,
            slot,
            method_day=MethodDayPower(quarter_steps, daylight, capacity, hourly_steps=steps),
            configuration=configuration,
            incidents=incidents,
            hourly_scenario=hourly_scenario,
        ).scenario
    except Exception as error:
        log_failure(
            logger,
            "method_quarter_payload_failed",
            error,
            plant_id=configuration.plant_id,
            day=day.day,
        )
    else:
        payloads["15"] = quarter_result
        scenarios["15"] = quarter_scenario
    return {
        "payloads": payloads,
        "outage_scenarios": _json(scenarios),
        "stages": _json(asdict(day.stages)) if day.stages is not None else None,
        "steps": recorded_steps(steps, day),
    }


def day_diagnostics(day: ComputedDay) -> dict[str, object]:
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
        }
    return result
