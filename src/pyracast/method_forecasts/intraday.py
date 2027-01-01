"""The one intraday round of a day calculated afterwards."""

from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, datetime, time, timedelta
from typing import Any, cast

from pyracast.forecast_method.contract import Member
from pyracast.plants.models import (
    MethodIssue,
    MethodIssueOrigin,
    MethodIssueStatus,
    PlantConfiguration,
)
from pyracast.weather_centres.collection import keep_past_renewal

from . import issue
from .assemble import WeatherSelection
from .inputs import SharedWork, WeatherSite, closing_at, prepare


def _new_weather(parent: MethodIssue, row: MethodIssue) -> bool:
    evening = datetime.combine(row.target_date - timedelta(days=1), time(18), UTC).isoformat()
    for member in (Member.IFS025, Member.AIFS025):
        fresh = row.inputs["target_runs"].get(member, {}).get("initialised_at")
        old = parent.inputs["target_runs"].get(member, {}).get("initialised_at")
        if fresh == evening and fresh != old:
            return True
    target = row.inputs.get("centre_runs", {}).get("target", {})
    return bool(target.get("weathernext", {}).get("starts_at") == evening)


def calculate(
    parent: MethodIssue,
    site: WeatherSite,
    known_by: datetime,
    elapsed: Callable[[], float],
    shared: SharedWork | None,
) -> dict[str, Any] | None:
    configuration = cast(PlantConfiguration, parent.configuration)
    day = parent.target_date
    until = datetime.combine(day, time(3, 35), UTC)
    site = replace(site, round_at=until)
    keep_past_renewal(day, (site.point.latitude, site.point.longitude), known_by)
    prepared = prepare(
        site,
        known_by,
        {},
        meter_known_by=datetime.fromisoformat(parent.inputs["meter_known_by"]),
        target_days=(day,),
        closing=closing_at(until),
        shared=shared,
        incident_revision_ids=parent.inputs["incident_revision_ids"],
    )
    (row,) = issue.compute_rows(
        site,
        configuration,
        prepared,
        elapsed,
        retry_database_errors=True,
        label=until,
        origin=MethodIssueOrigin.RETROSPECTIVE,
    )
    if row.status == MethodIssueStatus.METHOD_ERROR:
        return None
    if (
        row.status != MethodIssueStatus.ISSUED
        or row.version != parent.version
        or not _new_weather(parent, row)
    ):
        return {}
    selected = cast(WeatherSelection, prepared.weather_selection)
    return {
        "at": until.isoformat(),
        "payloads": row.payloads,
        "stages": row.stages,
        "steps": row.steps,
        "outage_scenarios": row.outage_scenarios,
        "diagnostics": row.diagnostics,
        "inputs": {
            "target_runs": row.inputs["target_runs"],
            "weather_until": row.inputs["weather_until"],
            "meter_known_by": row.inputs["meter_known_by"],
            "incident_revision_ids": row.inputs["incident_revision_ids"],
            "weather_ids": sorted(selected.history_ids | selected.target_ids),
            "centre_runs": {"target": row.inputs.get("centre_runs", {}).get("target", {})},
        },
    }


def store(parent: MethodIssue) -> None:
    # Issued rows are immutable. The caller holds the plant and row locks.
    MethodIssue.objects.filter(plant_id=parent.plant_id, pk=parent.pk).delete()
    MethodIssue.objects.bulk_create([parent])
