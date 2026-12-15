from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from enum import StrEnum
from typing import TypedDict

from django.utils import timezone

from pyracast.background.deadlines import PROVIDER_REQUEST, TIME_LIMIT
from pyracast.forecast_method.contract import Member
from pyracast.forecast_method.weather_selection import RunSummary
from pyracast.hosted_weather.plan import HistoryItem
from pyracast.hosted_weather.selection import HeldItem, evaluate_held_weather
from pyracast.hosted_weather.store import store_series
from pyracast.openmeteo.access import Access
from pyracast.openmeteo.client import OpenMeteoError
from pyracast.openmeteo.fetch import fetch_run
from pyracast.openmeteo.series import HourWindow, Model
from pyracast.provider_retry import MAX_RETRY_AT
from pyracast.update_clock import window_checks

from .assemble import daylight_starts
from .gate import DAY, gate_run, previous_run, target_candidates
from .inputs import WeatherSite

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


def _item(member: Member, run: datetime) -> HistoryItem:
    return HistoryItem(Model(member.value), "single_run", run, HourWindow(run, run + 3 * DAY))


def _check(
    member: Member,
    run: datetime,
    day: date,
    held: HeldItem,
    *,
    requested: bool = False,
    requested_version: int | None = None,
    fault: RunOutcome | None = None,
) -> RunCheck:
    status = held.days[day]
    version: int | None
    if complete := status.selected:
        outcome = RunOutcome.COMPLETE if complete.version == requested_version else RunOutcome.HELD
        version = complete.version
    else:
        latest = held.latest
        permanent = latest is not None and not status.repairable
        outcome = RunOutcome.PERMANENT_GAP if permanent else fault or RunOutcome.PARTIAL
        version = latest.version if latest else None
    return RunCheck(member, run, day, outcome, version, requested)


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

    def _held(self, item: HistoryItem, days: tuple[date, ...]) -> HeldItem:
        return evaluate_held_weather(
            self.site.point,
            self.access.mode,
            {item: days},
            cutoff=timezone.now(),
            zone=self.site.plant.timezone,
            calculate=daylight_starts,
        )[item]

    def align(
        self, checks: tuple[RunCheck, ...], snapshot: tuple[RunSummary, ...], as_of: datetime
    ) -> tuple[RunCheck, ...]:
        required: dict[HistoryItem, tuple[date, ...]] = {}
        for check in checks:
            item = _item(check.member, check.run)
            required[item] = (*required.get(item, ()), check.day)
        held = evaluate_held_weather(
            self.site.point,
            self.access.mode,
            required,
            cutoff=as_of,
            zone=self.site.plant.timezone,
            calculate=daylight_starts,
            snapshot=snapshot,
        )
        return tuple(
            _check(
                check.member,
                check.run,
                check.day,
                held[_item(check.member, check.run)],
                requested=check.requested,
                requested_version=check.version if check.outcome == RunOutcome.COMPLETE else None,
            )
            if check.outcome in (*SETTLED, RunOutcome.PARTIAL)
            else check
            for check in checks
        )

    def _record_key_refusal(self) -> RunOutcome:
        self.key_refused = True
        self.outcomes["access"] = KEY_REFUSED
        self.refuse_key()
        return RunOutcome.KEY_REFUSED

    def _record_request_block(self, blocked_until: datetime) -> None:
        self.block_requests(blocked_until)
        self.blocked = True

    def _request(self, model: Model, run: datetime, version: int) -> RunOutcome | None:
        window = HourWindow(run, run + 3 * DAY)
        try:
            series = fetch_run(self.access, model, self.site.point, run, window, now=timezone.now)
        except OpenMeteoError as error:
            self.outcomes[f"{model.value}/{run.isoformat()}"] = error.code
            if error.code == KEY_REFUSED:
                return self._record_key_refusal()
            if error.retry_after_seconds is not None:
                now = timezone.now()
                limit = (MAX_RETRY_AT - now) // timedelta(seconds=1)
                self._record_request_block(
                    now + timedelta(seconds=min(error.retry_after_seconds, limit))
                )
            if error.status_code == 400:
                return RunOutcome.REFUSED
            return SCHEMA_OUTCOMES.get(error.code, RunOutcome.TRANSIENT)
        store_series(
            HistoryItem(model, "single_run", run, window), series, self.site.point, version=version
        )
        return None

    def _member(
        self, member: Member, run: datetime, days: tuple[date, ...]
    ) -> tuple[RunCheck, ...]:
        item = _item(member, run)
        held = self._held(item, days)
        initial = tuple(_check(member, run, day, held) for day in days)
        missing = {row.day for row in initial if row.outcome == RunOutcome.PARTIAL}
        if not missing or held.awaiting_publication or held.slot_blocked:
            return initial
        fault: RunOutcome | None
        version = None
        if self.key_refused:
            fault = RunOutcome.KEY_REFUSED
        elif self.blocked:
            fault = RunOutcome.BLOCKED
        elif self.paid_check and held.buyable(self.check_at):
            if self.elapsed() >= LAST_REQUEST_START:
                fault = RunOutcome.TRANSIENT
            else:
                version = held.next_version
                fault = self._request(item.model, run, version)
                if fault is None:
                    held = self._held(item, days)
        else:
            return initial
        return tuple(
            _check(
                member,
                run,
                day,
                held,
                requested=version is not None and day in missing,
                requested_version=version,
                fault=fault,
            )
            for day in days
        )

    def run(self, needed: dict[date, set[Member]]) -> tuple[RunCheck, ...]:
        gates = tuple(
            row
            for member in Member
            if (days := tuple(day for day, members in needed.items() if member in members))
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
                previous_checks.extend(self._member(gate.member, previous, (gate.day,)))
        return gates + tuple(previous_checks)
