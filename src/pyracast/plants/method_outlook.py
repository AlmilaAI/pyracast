from copy import deepcopy
from dataclasses import dataclass
from datetime import UTC, date, datetime
from typing import Any, cast

from pyracast.forecasts.faults import decoding, finite_numbers
from pyracast.forecasts.selection import ForecastSelection
from pyracast.plants.capacity import Row
from pyracast.plants.forecasting import (
    missing_forecast,
    require_resolution,
    stored_figure,
    stored_result,
    stored_scenario,
)
from pyracast.plants.incident_forecasts import (
    MethodDayPower,
    incident_scenario,
    issue_power_intervals,
)
from pyracast.plants.intervals import DEFAULT_FORECAST_INTERVAL_MINUTES, select_interval_payload
from pyracast.plants.issued_forecasts import capacity_for_issue, issue_is_stale
from pyracast.plants.models import MethodIssue, Plant, PlantConfiguration
from pyracast.plants.numerics import PowerInterval
from pyracast.solar import daylight_window


@dataclass(frozen=True, slots=True)
class Issue:
    slot_at: datetime
    issued_at: datetime


@dataclass(frozen=True, slots=True)
class IssueFigureSource:
    issue_id: int
    slot_at: datetime
    issued_at: datetime
    payloads: Any
    steps: Any
    outage_scenarios: Any
    capacity_row: Row | None = None
    version_id: int | None = None


def issue_figure_source(issue: MethodIssue) -> IssueFigureSource:
    return IssueFigureSource(
        issue_id=issue.pk,
        slot_at=issue.slot_at,
        issued_at=issue.issued_at,
        payloads=issue.payloads,
        steps=issue.steps,
        outage_scenarios=issue.outage_scenarios,
    )


def past_method_issue(
    issue: MethodIssue, resolution_minutes: int = DEFAULT_FORECAST_INTERVAL_MINUTES
) -> tuple[dict[str, Any], Issue, dict[str, Any] | None]:
    require_resolution(resolution_minutes)
    source = issue_figure_source(issue)
    with decoding("method_issue", source.issue_id):
        served_minutes, result, public_issue = _issue_result(source, resolution_minutes)
        return result, public_issue, _frozen_scenario(source.outage_scenarios, served_minutes)


def _issue_result(
    source: IssueFigureSource, resolution_minutes: int
) -> tuple[int, dict[str, Any], Issue]:
    served_minutes, result = _decode_issue_result(source, resolution_minutes)
    return served_minutes, result, Issue(source.slot_at, source.issued_at)


def retrospective_value(
    issue: MethodIssue, resolution_minutes: int = DEFAULT_FORECAST_INTERVAL_MINUTES
) -> dict[str, Any]:
    require_resolution(resolution_minutes)
    source = issue_figure_source(issue)
    with decoding("method_issue", source.issue_id):
        _, result = _decode_issue_result(source, resolution_minutes)
        return result


def _validated_result(raw: object, expected_minutes: int) -> dict[str, Any]:
    result = stored_result(raw)
    finite_numbers(result)
    if result["resolution_minutes"] != expected_minutes:
        raise ValueError("Stored issue resolution does not match its selected interval.")
    limit = stored_figure(result["limit_mw"])
    if limit is not None and limit <= 0:
        raise ValueError("Stored issue limit must be positive.")
    if "configuration" not in result:
        raise KeyError("configuration")
    return result


def _decode_issue_result(
    source: IssueFigureSource, resolution_minutes: int
) -> tuple[int, dict[str, Any]]:
    served_minutes, raw = select_interval_payload(source.payloads, resolution_minutes)
    result = _validated_result(raw, served_minutes)
    if served_minutes != DEFAULT_FORECAST_INTERVAL_MINUTES:
        _validated_result(
            cast(dict[str, object], source.payloads)["60"],
            DEFAULT_FORECAST_INTERVAL_MINUTES,
        )
    return served_minutes, result


def _current_issue(
    source: IssueFigureSource, resolution_minutes: int
) -> tuple[
    int,
    dict[str, Any],
    Issue,
    tuple[PowerInterval, ...],
    tuple[PowerInterval, ...],
]:
    require_resolution(resolution_minutes)
    with decoding("method_issue", source.issue_id):
        served_minutes, result, public_issue = _issue_result(source, resolution_minutes)
        hourly_steps = _issue_steps(source.steps)
        scenario_steps = issue_power_intervals(result, served_minutes, hourly_steps=hourly_steps)
        return served_minutes, result, public_issue, hourly_steps, scenario_steps


def method_outlook(
    plant: Plant,
    issue: MethodIssue | None,
    target_date: date,
    now: datetime,
    *,
    resolution_minutes: int = DEFAULT_FORECAST_INTERVAL_MINUTES,
    past: bool,
    selection: ForecastSelection | None,
) -> dict[str, Any]:
    require_resolution(resolution_minutes)
    if issue is None:
        return missing_forecast(plant, target_date, now)
    if past:
        stored, public_issue, scenario = past_method_issue(issue, resolution_minutes)
        live_issue: tuple[int, tuple[PowerInterval, ...], tuple[PowerInterval, ...]] | None = None
    else:
        served_minutes, stored, public_issue, hourly_steps, scenario_steps = _current_issue(
            issue_figure_source(issue), resolution_minutes
        )
        scenario = None
        live_issue = (served_minutes, hourly_steps, scenario_steps)
    result = deepcopy(stored)
    configuration = cast(PlantConfiguration, issue.configuration)
    if past:
        result["quality_flags"].append("archived_forecast")
    if configuration.pk != plant.current_configuration_id:
        result["quality_flags"].append("previous_configuration")
    stale = not past and issue_is_stale(issue, now)
    outlook = {
        "plant_id": plant.pk,
        "date": target_date.isoformat(),
        "timezone": configuration.timezone,
        "as_of": (min(now, issue.cutoff_at) if past else now).astimezone(UTC).isoformat(),
        "configuration_id": configuration.pk,
        "freshness": "archived" if past else "stale" if stale else "fresh",
        "stale_reason": "collection_overdue" if stale else None,
        "unavailable_reason": None,
        "result": result,
        "selection": selection,
        "issue": public_issue,
        "outage_scenario": scenario,
    }
    if live_issue is not None:
        served_minutes, hourly_steps, scenario_steps = live_issue
        daylight = daylight_window(
            target_date, configuration.timezone, configuration.latitude, configuration.longitude
        )
        power = MethodDayPower(
            scenario_steps,
            daylight,
            capacity_for_issue(issue),
            hourly_steps=hourly_steps if served_minutes == 15 else None,
        )
        outlook["outage_scenario"] = incident_scenario(
            outlook, target_date, served_minutes, now, method_day=power
        ).scenario
    return outlook


def _frozen_scenario(scenarios: Any, served_minutes: int) -> dict[str, Any] | None:
    if not isinstance(scenarios, dict):
        raise TypeError("Stored outage scenarios are not an object.")
    scenario = scenarios[str(served_minutes)]
    if scenario is None:
        return None
    stored_scenario(scenario)
    finite_numbers(scenario)
    if scenario["result"]["resolution_minutes"] != served_minutes:
        raise ValueError("Stored outage scenario resolution does not match its selected interval.")
    return cast(dict[str, Any], scenario)


def _issue_steps(stored: object) -> tuple[PowerInterval, ...]:
    if not isinstance(stored, list) or not stored:
        raise TypeError("Stored issue steps are not a nonempty array.")
    steps: list[PowerInterval] = []
    for row in stored:
        start, end = _step_instant(row["start"]), _step_instant(row["end"])
        power = stored_figure(row["power_mw"])
        if power is None or power < 0:
            raise ValueError("Stored issue step power must be nonnegative.")
        if end <= start or (steps and start < steps[-1].end):
            raise ValueError("Stored issue steps must be ascending and non-overlapping.")
        steps.append(PowerInterval(start, end, power))
    return tuple(steps)


def _step_instant(value: str) -> datetime:
    moment = datetime.fromisoformat(value)
    if moment.utcoffset() is None:
        raise ValueError("Stored issue step has no UTC offset.")
    return moment.astimezone(UTC)
