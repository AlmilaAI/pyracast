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

from . import issue, yesterday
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
) -> dict[str, Any]:
    configuration = cast(PlantConfiguration, parent.configuration)
    day = parent.target_date
    until = datetime.combine(day, time(3, 35), UTC)
    site = replace(site, round_at=until)
    keep_past_renewal(day, (site.point.latitude, site.point.longitude), known_by)
    closing = closing_at(until)
    through = yesterday.teaches(site, day, until)
    while True:
        prepared = prepare(
            site,
            known_by,
            {},
            # D-2 is the closing's record. Only yesterday can add new readings.
            meter_known_by=until - timedelta(microseconds=1)
            if through
            else datetime.fromisoformat(parent.inputs["meter_known_by"]),
            target_days=(day,),
            closing=closing,
            shared=shared,
            read_through=through,
            incident_revision_ids=parent.inputs["incident_revision_ids"],
        )
        if through is None:
            (row,) = issue.compute_rows(
                site,
                configuration,
                prepared,
                elapsed,
                retry_database_errors=True,
                label=until,
                origin=MethodIssueOrigin.RETROSPECTIVE,
            )
            break
        if yesterday.unreadable(prepared) is None:
            answer = issue.row_that_knows_yesterday(
                site, configuration, prepared, elapsed, label=until
            )
            if isinstance(answer, MethodIssue):
                row = answer
                break
        through = None
    if row.status != MethodIssueStatus.ISSUED or not _new_weather(parent, row):
        return {}
    return {
        "at": until.isoformat(),
        "payloads": row.payloads,
        "stages": row.stages,
        "steps": row.steps,
        "outage_scenarios": row.outage_scenarios,
        "inputs": row.inputs,
        "diagnostics": row.diagnostics,
    }
