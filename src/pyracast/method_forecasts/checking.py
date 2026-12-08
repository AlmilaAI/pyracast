from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import date, datetime

from pyracast.forecast_method.contract import Member
from pyracast.irradiance import local_day_bounds
from pyracast.plants.measurements import meter_configurations_at, select_configuration_meter
from pyracast.plants.models import MethodIssue, MethodIssueStatus
from pyracast.update_clock import catch_up_checks, window_checks

from .assemble import daylight_starts, horizons, hours_on, slot_day
from .fetching import COMPLETE, LATE, SETTLED, RunCheck, RunOutcome
from .gate import DAY, gate_run
from .inputs import WeatherSite
from .models import SlotPhase


def next_check(checks: tuple[datetime, ...], now: datetime) -> datetime | None:
    return next((at for at in checks if at > now), None)


def check_label(slot_at: datetime, check_at: datetime) -> datetime:
    return slot_at if check_at in window_checks(slot_at) else check_at


def checked_days(site: WeatherSite) -> tuple[date, ...]:
    zone = site.plant.timezone
    return slot_day(site.slot, zone), *horizons(site.slot, zone)


def meter_day_complete(site: WeatherSite) -> bool:
    configurations = meter_configurations_at(site.facts.plant, site.slot)
    if not configurations:
        return False
    current = configurations[-1]
    zone = current.timezone
    today = slot_day(site.slot, zone)
    yesterday = today - DAY
    if yesterday < current.production_start:
        return False
    start, end = local_day_bounds(yesterday, zone)
    rows, _ = select_configuration_meter(configurations, start, end, site.slot)
    daylight = daylight_starts(site.plant.site, hours_on(yesterday, zone))
    return bool(daylight) and daylight <= {row.starts_at for row in rows}


def picked_gate(row: MethodIssue, member: Member, run: datetime) -> bool:
    selected = row.inputs.get("target_runs", {}).get(member.value, {})
    initialised = selected.get("initialised_at")
    return isinstance(initialised, str) and initialised == run.isoformat()


class Progress:
    def __init__(self, rows: Iterable[MethodIssue]) -> None:
        self.issued: dict[date, MethodIssue] = {}
        self.labels: set[tuple[date, datetime]] = set()
        self.add(rows)

    def add(self, rows: Iterable[MethodIssue]) -> None:
        for row in rows:
            self.labels.add((row.target_date, row.slot_at))
            if row.status == MethodIssueStatus.ISSUED:
                self.issued[row.target_date] = row

    def committed(self, day: date, label: datetime) -> bool:
        return (day, label) in self.labels

    def needed(self, site: WeatherSite, label: datetime, catch_up: bool) -> dict[date, set[Member]]:
        return {
            day: {
                member
                for member in Member
                if (row := self.issued.get(day)) is None
                or not picked_gate(row, member, gate_run(member, site.slot))
            }
            for day in checked_days(site)
            if not self.committed(day, label) and (catch_up or day not in self.issued)
        }

    def accepts(self, row: MethodIssue, catch_up: bool) -> bool:
        if not catch_up:
            return True
        previous = self.issued.get(row.target_date)
        return previous is None or any(
            picked_gate(row, member, gate := gate_run(member, row.reference_at))
            and not picked_gate(previous, member, gate)
            for member in Member
        )


@dataclass(frozen=True)
class MorningCheck:
    site: WeatherSite
    at: datetime
    as_of: datetime
    progress: Progress
    runs: tuple[RunCheck, ...]
    outcomes: dict[str, str]
    catch_up: bool
    refused: bool

    @property
    def gate_records(self) -> tuple[RunCheck, ...]:
        return tuple(run for run in self.runs if run.run == gate_run(run.member, self.site.slot))

    @property
    def ends_window(self) -> bool:
        return not self.catch_up and (self.refused or self.at == window_checks(self.site.slot)[-1])

    def ready(self, needed: dict[date, set[Member]]) -> set[date]:
        if self.catch_up:
            return {
                day
                for day in needed
                if day not in self.progress.issued
                or any(run.day == day and run.outcome in COMPLETE for run in self.runs)
            }
        if self.ends_window:
            return set(needed)
        unresolved = {run.day for run in self.runs if run.outcome not in SETTLED}
        return set(needed) - unresolved

    def following(
        self, now: datetime, previous_gaps: set[tuple[date, Member]]
    ) -> tuple[SlotPhase, datetime] | None:
        if self.refused:
            return None
        window = window_checks(self.site.slot)
        missing_days = set(checked_days(self.site)) - self.progress.issued.keys()
        if not self.catch_up and self.at < window[-1]:
            if not missing_days:
                return None
            return SlotPhase.WINDOW, next_check(window, now) or window[-1]
        gaps = previous_gaps | {
            (run.day, run.member)
            for run in self.gate_records
            if run.outcome == RunOutcome.PERMANENT_GAP
        }
        recoverable = any(
            (day, member) not in gaps
            and not picked_gate(row, member, gate_run(member, self.site.slot))
            for day, row in self.progress.issued.items()
            for member in Member
        )
        if (missing_days or recoverable) and (
            following := next_check(catch_up_checks(self.site.slot), now)
        ):
            return SlotPhase.CATCH_UP, following
        return None

    def _fallbacks(self, row: MethodIssue) -> dict[str, str]:
        return {
            run.member.value: run.outcome
            for run in self.gate_records
            if run.day == row.target_date and not picked_gate(row, run.member, run.run)
        }

    def issued(self, rows: Sequence[MethodIssue]) -> list[dict[str, object]]:
        return [
            {
                "day": row.target_date.isoformat(),
                "label": row.slot_at.isoformat(),
                "status": row.status,
                "runs": row.inputs.get("target_runs", {}),
                "fallbacks": self._fallbacks(row),
            }
            for row in sorted(rows, key=lambda row: row.target_date)
        ]

    def late_days(self, rows: Sequence[MethodIssue]) -> list[str]:
        if self.refused or self.at < window_checks(self.site.slot)[-1]:
            return []
        return sorted(
            {
                row.target_date.isoformat()
                for row in rows
                if any(reason in LATE for reason in self._fallbacks(row).values())
            }
        )
