from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from typing import Any

from pyracast.forecast_method.contract import Member, Site
from pyracast.forecast_method.weather_selection import daylight_starts, hours_on, newest_complete
from pyracast.hosted_weather.models import HostedRun
from pyracast.hosted_weather.points import coordinate_decimal
from pyracast.hosted_weather.selection import admissible_runs, summaries, summary
from pyracast.method_forecasts.gate import Closing, cycle_at, runs_for_target
from pyracast.method_forecasts.inputs import pinned_ids
from pyracast.openmeteo.access import Mode
from pyracast.plants.issued_forecasts import plan_replay_issues
from pyracast.plants.models import MethodIssue
from pyracast.stored_data import CALCULATION_FAULTS, decoding, log_fault
from pyracast.update_clock import qualified_zone


@dataclass(frozen=True, slots=True)
class _RetrospectiveWeather:
    member: Member
    run_id: int
    sha256: str
    kind: str
    first_hour: datetime


@dataclass(frozen=True, slots=True)
class _RetrospectiveEvidence:
    configuration_assumed: bool
    latitude: Decimal
    longitude: Decimal
    as_of: datetime
    weather: tuple[_RetrospectiveWeather, ...]
    site: Site
    timezone: str
    day: date
    pins: frozenset[int]

    def supported_by(self, archive: dict[int, HostedRun]) -> bool:
        daylight = daylight_starts(self.site, hours_on(self.day, self.timezone))
        candidates = [
            summary(row)
            for pk in self.pins
            if (row := archive.get(pk)) is not None
            and row.latitude == self.latitude
            and row.longitude == self.longitude
            and row.availability.available_at <= self.as_of
            and (not hasattr(row, "withdrawal") or row.withdrawal.withdrawn_at > self.as_of)
        ]
        for run in self.weather:
            versions = (
                row
                for row in candidates
                if (row.member, row.kind, row.first_hour) == (run.member, run.kind, run.first_hour)
            )
            chosen = newest_complete(versions, lambda _: daylight)
            if chosen is None or chosen.id != run.run_id or chosen.sha256 != run.sha256:
                return False
        return True


def _refuse_later_centre_runs(closing: Closing, target: dict[str, dict[str, str]]) -> None:
    if any(datetime.fromisoformat(run["published_at"]) >= closing.until for run in target.values()):
        raise ValueError("The archived weather was published after the closing.")


def _retrospective_weather(
    issue: MethodIssue, model: str, source: dict[str, Any], closing: Closing | None
) -> _RetrospectiveWeather:
    run_id = source["id"]
    digest = source["sha256"]
    kind, day = source["kind"], issue.target_date
    member = Member(model)
    if kind == "fixed_48h":
        first_hour = cycle_at(day, 0)
        eligible = closing is not None and closing.admits_fixed_lead(member, day, 2)
    else:
        first_hour = datetime.fromisoformat(source["initialised_at"])
        eligible = kind == "single_run" and first_hour in runs_for_target(
            member, issue.reference_at, day, closing
        )
    if type(run_id) is not int or run_id <= 0 or not isinstance(digest, str) or not eligible:
        raise ValueError("The archived weather must identify an eligible model run.")
    return _RetrospectiveWeather(member, run_id, digest, kind, first_hour)


def _retrospective_evidence(issue: MethodIssue) -> _RetrospectiveEvidence | None:
    try:
        with decoding("method_issue", issue.pk):
            assumed = issue.diagnostics["configuration_assumed"]
            site = issue.inputs["site"]
            as_of = datetime.fromisoformat(issue.inputs["as_of"])
            target_runs = issue.inputs["target_runs"]
            if (
                issue.mode != Mode.PAID
                or not qualified_zone(site["timezone"])
                or type(assumed) is not bool
                or as_of.utcoffset() is None
                or not isinstance(target_runs, dict)
                or len(target_runs) < 2
            ):
                raise ValueError("The replay lacks configuration or target weather provenance.")
            closing = Closing.recorded(issue.inputs)
            if closing is not None and "centre_runs" in issue.inputs:
                _refuse_later_centre_runs(closing, issue.inputs["centre_runs"]["target"])
            weather = tuple(
                _retrospective_weather(issue, model, source, closing)
                for model, source in target_runs.items()
            )
            return _RetrospectiveEvidence(
                assumed,
                coordinate_decimal(site["latitude"]),
                coordinate_decimal(site["longitude"]),
                as_of,
                weather,
                Site(site["latitude"], site["longitude"], issue.facts.altitude_m),
                site["timezone"],
                issue.target_date,
                frozenset(pinned_ids(issue.inputs["weather_ids"]))
                if "weather_ids" in issue.inputs
                else frozenset(run.run_id for run in weather),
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
    if not evidence:
        return {}
    weather_ids = {pk for recorded in evidence.values() for pk in recorded.pins}
    cutoff = max(recorded.as_of for recorded in evidence.values())
    used = [run for recorded in evidence.values() for run in recorded.weather]
    earliest = min(recorded.as_of for recorded in evidence.values())
    rows = admissible_runs(Mode.PAID, cutoff, earliest=earliest).filter(
        kind__in={run.kind for run in used},
        pk__in=weather_ids,
        first_hour__in={run.first_hour for run in used},
    )
    archive = {row.pk: row for row in summaries(rows)}
    return {
        pk: recorded.configuration_assumed
        for pk, recorded in evidence.items()
        if recorded.supported_by(archive)
    }
