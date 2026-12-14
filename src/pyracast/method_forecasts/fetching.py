from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from enum import StrEnum
from typing import TypedDict

from django.utils import timezone

from pyracast.background.deadlines import PROVIDER_REQUEST, TIME_LIMIT
from pyracast.forecast_method.contract import Member
from pyracast.forecast_method.weather_selection import missing_daylight
from pyracast.hosted_weather.completeness import can_complete
from pyracast.hosted_weather.plan import HistoryItem
from pyracast.hosted_weather.store import store_series
from pyracast.openmeteo.access import Access
from pyracast.openmeteo.client import OpenMeteoError
from pyracast.openmeteo.fetch import fetch_run
from pyracast.openmeteo.series import HourWindow, Model
from pyracast.provider_retry import MAX_RETRY_AT
from pyracast.update_clock import window_checks

from .assemble import StoredWeather, daylight_starts, hours_on, weather_hours_on
from .gate import DAY, gate_run, previous_run, target_candidates
from .inputs import WeatherSite, held_weather, read_weather

COMPUTE_RESERVE = timedelta(seconds=120)
COMPUTE_START_LIMIT = (TIME_LIMIT - COMPUTE_RESERVE).total_seconds()
LAST_REQUEST_START = COMPUTE_START_LIMIT - PROVIDER_REQUEST.total_seconds()
KEY_REFUSED = "provider_access_denied"
REQUEST_PREVIOUS = True


class RunOutcome(StrEnum):
    HELD = "held"
    COMPLETE = "complete"
    PARTIAL = "partial"
    PERMANENT_GAP = "permanent_gap"
    REFUSED = "refused_400"
    EMPTY = "empty"
    INVALID = "invalid"
    TRANSIENT = "transient"
    BLOCKED = "skipped_retry_after"
    KEY_REFUSED = "key_refused"


COMPLETE = (RunOutcome.COMPLETE, RunOutcome.HELD)
SETTLED = (*COMPLETE, RunOutcome.PERMANENT_GAP)
LATE = (RunOutcome.REFUSED, RunOutcome.PARTIAL, RunOutcome.EMPTY)
SCHEMA_OUTCOMES = {
    "provider_run_empty": RunOutcome.EMPTY,
    "invalid_provider_schema": RunOutcome.INVALID,
}


class RunRecord(TypedDict):
    member: str
    run: str
    day: str
    outcome: str
    version: int | None
    requested: bool


@dataclass(frozen=True)
class RunCheck:
    member: Member
    run: datetime
    day: date
    outcome: RunOutcome
    version: int | None
    requested: bool

    def record(self) -> RunRecord:
        return {
            "member": self.member,
            "run": self.run.isoformat(),
            "day": self.day.isoformat(),
            "outcome": self.outcome,
            "version": self.version,
            "requested": self.requested,
        }

    @classmethod
    def from_record(cls, record: RunRecord) -> RunCheck:
        return cls(
            Member(record["member"]),
            datetime.fromisoformat(record["run"]),
            date.fromisoformat(record["day"]),
            RunOutcome(record["outcome"]),
            record["version"],
            record["requested"],
        )


@dataclass(frozen=True)
class Coverage:
    starts: tuple[datetime, ...]
    daylight: frozenset[datetime]

    def missing(self, row: StoredWeather) -> tuple[datetime, ...]:
        return missing_daylight(weather_hours_on(row, self.starts), self.daylight.__contains__)


@dataclass
class Fetches:
    access: Access
    site: WeatherSite
    check_at: datetime
    elapsed: Callable[[], float]
    refuse_key: Callable[[], None]
    block_requests: Callable[[datetime], None]
    key_refused: bool
    blocked: bool
    paid_check: bool
    outcomes: dict[str, str] = field(default_factory=dict)

    def _versions(self, model: Model, run: datetime) -> tuple[StoredWeather, ...]:
        rows = (
            held_weather(self.site.point, self.access.mode)
            .filter(model=model, kind="single_run", first_hour=run, fetched_at__lte=timezone.now())
            .order_by("-version")
        )
        return tuple(map(read_weather, rows))

    def _request(self, model: Model, run: datetime, version: int) -> RunOutcome | None:
        window = HourWindow(run, run + 3 * DAY)
        try:
            series = fetch_run(self.access, model, self.site.point, run, window, now=timezone.now)
        except OpenMeteoError as error:
            self.outcomes[f"{model.value}/{run.isoformat()}"] = error.code
            self.key_refused = error.code == KEY_REFUSED
            if self.key_refused:
                self.outcomes["access"] = KEY_REFUSED
                self.refuse_key()
                return RunOutcome.KEY_REFUSED
            if error.retry_after_seconds is not None:
                now = timezone.now()
                limit = (MAX_RETRY_AT - now) // timedelta(seconds=1)
                self.block_requests(now + timedelta(seconds=min(error.retry_after_seconds, limit)))
                self.blocked = True
            if error.status_code == 400:
                return RunOutcome.REFUSED
            return SCHEMA_OUTCOMES.get(error.code, RunOutcome.TRANSIENT)
        store_series(
            HistoryItem(model, "single_run", run, window), series, self.site.point, version=version
        )
        return None

    def _member(
        self, member: Member, run: datetime, days: dict[date, Coverage]
    ) -> tuple[RunCheck, ...]:
        model = Model(member.value)
        versions = self._versions(model, run)
        initial = self._coverage(member, run, days, versions)
        needed = any(row.outcome == RunOutcome.PARTIAL for row in initial)
        latest = versions[0] if versions else None
        if not needed:
            return initial
        fault: RunOutcome | None
        if self.key_refused:
            fault = RunOutcome.KEY_REFUSED
        elif self.blocked:
            fault = RunOutcome.BLOCKED
        elif self.paid_check and (latest is None or latest.fetched_at < self.check_at):
            if self.elapsed() >= LAST_REQUEST_START:
                return self._coverage(member, run, days, versions, fault=RunOutcome.TRANSIENT)
            version = 1 if latest is None else latest.version + 1
            fault = self._request(model, run, version)
            versions = self._versions(model, run) if fault is None else versions
            requested = frozenset(row.day for row in initial if row.outcome == RunOutcome.PARTIAL)
            return self._coverage(
                member,
                run,
                days,
                versions,
                fault=fault,
                requested=requested,
                requested_version=version,
            )
        else:
            return initial
        return self._coverage(member, run, days, versions, fault=fault)

    @staticmethod
    def _coverage(
        member: Member,
        run: datetime,
        days: dict[date, Coverage],
        versions: tuple[StoredWeather, ...],
        *,
        fault: RunOutcome | None = None,
        requested: frozenset[date] = frozenset(),
        requested_version: int | None = None,
    ) -> tuple[RunCheck, ...]:
        records = []
        latest = versions[0] if versions else None
        model = Model(member.value)
        for day, coverage in days.items():
            complete = next((row for row in versions if not coverage.missing(row)), None)
            version: int | None
            if complete is not None:
                outcome = (
                    RunOutcome.COMPLETE
                    if complete.version == requested_version
                    else RunOutcome.HELD
                )
                version = complete.version
            else:
                permanent = latest is not None and not can_complete(
                    model, run, latest.fetched_at, coverage.missing(latest)
                )
                outcome = RunOutcome.PERMANENT_GAP if permanent else fault or RunOutcome.PARTIAL
                version = latest.version if latest is not None else None
            records.append(RunCheck(member, run, day, outcome, version, day in requested))
        return tuple(records)

    def run(self, needed: dict[date, set[Member]]) -> tuple[RunCheck, ...]:
        location = self.site.plant
        coverage = {
            day: Coverage(starts, daylight_starts(location.site, starts))
            for day in needed
            for starts in (hours_on(day, location.timezone),)
        }
        gates = tuple(
            row
            for member in Member
            if (
                days := {day: coverage[day] for day, members in needed.items() if member in members}
            )
            for row in self._member(member, gate_run(member, self.site.slot), days)
        )
        if not (
            REQUEST_PREVIOUS
            and self.paid_check
            and self.check_at == window_checks(self.site.slot)[-1]
        ):
            return gates
        previous_checks: list[RunCheck] = []
        for gate in gates:
            if gate.outcome in COMPLETE:
                continue
            previous = previous_run(gate.member, self.site.slot)
            if (
                previous is not None
                and previous in target_candidates(gate.member, self.site.slot, gate.day).fallbacks
            ):
                previous_checks.extend(
                    self._member(gate.member, previous, {gate.day: coverage[gate.day]})
                )
        return gates + tuple(previous_checks)
