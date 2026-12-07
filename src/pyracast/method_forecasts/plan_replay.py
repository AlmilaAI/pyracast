from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Any

from pyracast.forecast_method.contract import Member
from pyracast.forecasts.faults import CALCULATION_FAULTS, decoding, log_fault
from pyracast.hosted_weather.models import HostedRun
from pyracast.hosted_weather.points import coordinate_decimal
from pyracast.method_forecasts.gate import target_candidates
from pyracast.plants.issued_forecasts import plan_replay_issues
from pyracast.plants.models import MethodIssue


@dataclass(frozen=True, slots=True)
class _RetrospectiveWeather:
    member: Member
    run_id: int
    sha256: str
    run_time: datetime


@dataclass(frozen=True, slots=True)
class _RetrospectiveEvidence:
    configuration_assumed: bool
    latitude: Decimal
    longitude: Decimal
    as_of: datetime
    weather: tuple[_RetrospectiveWeather, ...]

    def supported_by(self, archive: dict[int, HostedRun]) -> bool:
        return all(
            (row := archive.get(run.run_id)) is not None
            and row.model == run.member.value
            and row.run_time == run.run_time
            and row.sha256 == run.sha256
            and row.latitude == self.latitude
            and row.longitude == self.longitude
            and row.fetched_at <= self.as_of
            for run in self.weather
        )


def _retrospective_weather(
    issue: MethodIssue, model: str, source: dict[str, Any]
) -> _RetrospectiveWeather:
    run_id = source["id"]
    digest = source["sha256"]
    run_time = datetime.fromisoformat(source["initialised_at"])
    member = Member(model)
    if (
        type(run_id) is not int
        or run_id <= 0
        or not isinstance(digest, str)
        or source["kind"] != "single_run"
        or run_time not in target_candidates(member, issue.reference_at, issue.target_date).ordered
    ):
        raise ValueError("The archived weather must identify an eligible named model run.")
    return _RetrospectiveWeather(member, run_id, digest, run_time)


def _retrospective_evidence(issue: MethodIssue) -> _RetrospectiveEvidence | None:
    try:
        with decoding("method_issue", issue.pk):
            assumed = issue.diagnostics["configuration_assumed"]
            site = issue.inputs["site"]
            as_of = datetime.fromisoformat(issue.inputs["as_of"])
            target_runs = issue.inputs["target_runs"]
            if (
                type(assumed) is not bool
                or as_of.utcoffset() is None
                or not isinstance(target_runs, dict)
                or len(target_runs) < 2
            ):
                raise ValueError("The replay lacks configuration or target weather provenance.")
            weather = tuple(
                _retrospective_weather(issue, model, source)
                for model, source in target_runs.items()
            )
            return _RetrospectiveEvidence(
                assumed,
                coordinate_decimal(site["latitude"]),
                coordinate_decimal(site["longitude"]),
                as_of,
                weather,
            )
    except CALCULATION_FAULTS as error:
        log_fault("plant", issue.plant_id, issue.target_date, "plan_comparison", error)
        return None


def verified_plan_replays(plant_id: int, ids: set[int]) -> dict[int, bool]:
    evidence = {
        issue.pk: recorded
        for issue in plan_replay_issues(plant_id, ids)
        if (recorded := _retrospective_evidence(issue)) is not None
    }
    weather_ids = {run.run_id for recorded in evidence.values() for run in recorded.weather}
    archive = (
        HostedRun.objects.filter(kind="single_run", mode="paid")
        .only("model", "run_time", "sha256", "latitude", "longitude", "fetched_at")
        .in_bulk(weather_ids)
    )
    return {
        pk: recorded.configuration_assumed
        for pk, recorded in evidence.items()
        if recorded.supported_by(archive)
    }
