import json
import logging
from collections import Counter
from collections.abc import Mapping
from dataclasses import asdict
from datetime import date, datetime

from django.core.serializers.json import DjangoJSONEncoder

from pyracast.background.failures import log_failure
from pyracast.forecast_method.contract import DayForecast, FloatArray, PlantFacts
from pyracast.forecast_method.open_blend import in_force_on
from pyracast.local_time import local_day_bounds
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
from pyracast.shared_correction.part_out import GridHour, HourPart, WholePlantDay
from pyracast.solar import Daylight, daylight_energy_windows, daylight_window

from .computed_day import ComputedDay, hourly_power
from .part_out import (
    PartOutDay,
    has_split_hours,
    quarter_part_profile,
    recorded_stages,
    sliced_power_steps,
    sliced_quarter_steps,
)

logger = logging.getLogger(__name__)


def _json(value: object) -> object:
    return json.loads(json.dumps(value, cls=DjangoJSONEncoder, allow_nan=False))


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
    records: list[dict[str, object]] = [
        {
            **asdict(step),
            "start": step.start.isoformat(),
            "end": step.end.isoformat(),
            "source": hour.source,
        }
        for step, hour in zip(steps, day.hours, strict=True)
    ]
    if isinstance(day, PartOutDay):
        for row, step, part in zip(records, steps, day.parts, strict=True):
            if isinstance(part, GridHour):
                cursor = step.start
                slices = []
                for duration, power in part.pieces:
                    end = cursor + duration
                    slices.append(
                        {
                            "start": cursor.isoformat(),
                            "end": end.isoformat(),
                            "power_mw": power,
                        }
                    )
                    cursor = end
                row["grid_slices"] = slices
    return records


def _daylight(day: date, plant: PlantFacts) -> Daylight:
    return daylight_window(day, plant.timezone, plant.site.latitude, plant.site.longitude)


def quarter_figures(
    hourly_payload: Mapping[str, object],
    steps: tuple[PowerInterval, ...],
    day: date,
    plant: PlantFacts,
    limit_mw: float,
    hourly_cap_mw: FloatArray | None,
    *,
    whole: WholePlantDay | None = None,
    parts: tuple[HourPart, ...] = (),
) -> dict[str, object]:
    facts_index = in_force_on([item.first_day for item in plant.facts_by_date], day)
    layout_index = in_force_on([item.first_day for item in plant.layouts_by_date], day)
    if facts_index < 0 or layout_index < 0:
        raise ValueError("Missing dated facts or layout for target day")
    facts = plant.facts_by_date[facts_index]
    if facts.export_limit_mw != limit_mw:
        raise ValueError("Dated facts export limit does not match capacity cap")
    start, end = local_day_bounds(day, plant.timezone)
    daylight = _daylight(day, plant)
    caps, weights = (
        quarter_part_profile(whole, parts)
        if whole is not None and has_split_hours(parts)
        else (None, None)
    )
    return quarter_payload(
        hourly_payload,
        site=plant.site,
        facts=facts,
        layout=plant.layouts_by_date[layout_index],
        start=start,
        end=end,
        daylight=daylight,
        energy_windows=daylight_energy_windows(
            daylight, ((step.start, step.end) for step in steps)
        ),
        limit_mw=limit_mw,
        factor=1.0,
        hourly_cap_mw=hourly_cap_mw,
        quarter_caps_mw=caps,
        quarter_weights=weights,
        delivered={i: p.quarters_mwh for i, p in enumerate(parts) if isinstance(p, GridHour)},
    )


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
    daylight = _daylight(day.day, plant)
    start, end = local_day_bounds(day.day, plant.timezone)
    limit_mw = method_cap_mw(capacity, configuration.measurement_basis)
    part_split = isinstance(day, PartOutDay) and has_split_hours(day.parts)
    hour_starts = [step.start for step in steps]
    hourly_slices = (
        sliced_power_steps(day.without_losses.whole, day.parts, hour_starts)
        if isinstance(day, PartOutDay) and part_split
        else steps
    )
    method_day = MethodDayPower(hourly_slices, daylight, capacity)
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
    incidents = scenario_records(configuration.plant_id, start, end, slot)
    hourly_scenario = incident_scenario(
        hourly_payload,
        configuration,
        method_day,
        incidents,
        DEFAULT_FORECAST_INTERVAL_MINUTES,
        slot,
    )
    payloads: dict[str, dict[str, object]] = {"60": hourly_payload}
    scenarios: dict[str, dict[str, object] | None] = {"60": hourly_scenario}
    quarter_slices: tuple[PowerInterval, ...] = ()
    try:
        quarter_result = quarter_figures(
            hourly_payload,
            steps,
            day.day,
            plant,
            limit_mw,
            day.limits_mw if isinstance(day, PartOutDay) else None,
            whole=day.without_losses.whole if isinstance(day, PartOutDay) else None,
            parts=day.parts if isinstance(day, PartOutDay) else (),
        )
        quarter_steps = issue_power_intervals(quarter_result, 15)
        quarter_slices = (
            sliced_quarter_steps(quarter_steps, day.without_losses.whole, day.parts, hour_starts)
            if isinstance(day, PartOutDay) and part_split
            else quarter_steps
        )
        quarter_scenario = incident_scenario(
            quarter_result,
            configuration,
            MethodDayPower(quarter_slices, daylight, capacity, hourly_steps=hourly_slices),
            incidents,
            15,
            slot,
            hourly_scenario=hourly_scenario,
        )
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
    stages = recorded_stages(day)
    if isinstance(day, PartOutDay) and stages is not None:
        # Equipment-only hours have different hourly and quarter profiles for stops.
        split = {
            str(i): {
                str(minutes): [
                    {"start": p.start.isoformat(), "end": p.end.isoformat(), "power_mw": p.power_mw}
                    for p in intervals
                    if steps[i].start <= p.start < steps[i].end
                ]
                for minutes, intervals in ((60, hourly_slices), (15, quarter_slices))
                if intervals
            }
            for i, part in enumerate(day.parts)
            if isinstance(part, tuple)
        }
        if split:
            stages["equipment_slices"] = split
    return {
        "payloads": payloads,
        "outage_scenarios": _json(scenarios),
        "stages": _json(stages),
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
