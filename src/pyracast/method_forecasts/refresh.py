"""Compare a day's inputs independently of delivery order and wall-clock corrections."""

from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from hashlib import sha256
from typing import Any

from pyracast.background.deadlines import LEASE
from pyracast.forecast_method.contract import Member
from pyracast.plants.present_version import PRESENT_VERSION
from pyracast.update_clock import (
    GATHER_MAX,
    GATHER_QUIET,
    bid_sale_quiet_start,
    in_bid_closing_quiet,
    in_morning_protection,
)
from pyracast.weather_centres.runs import bid_run

from .assemble import canonical_json
from .centre_weather import sources_of

DAY = timedelta(days=1)
SOURCES = {m.value for m in Member} | {s.name.lower() for s in sources_of(PRESENT_VERSION)}


@dataclass(frozen=True)
class Run:
    start: datetime
    id: int
    arrival: datetime | None = None


def recorded(inputs: dict[str, Any]) -> dict[str, Run]:
    return {
        name: Run(datetime.fromisoformat(pin[key]), pin.get("id", 0))
        for pins, key in (
            (inputs.get("target_runs", {}), "initialised_at"),
            (inputs.get("centre_runs", {}).get("target", {}), "starts_at"),
        )
        for name, pin in (pins or {}).items()
        if name in SOURCES
    }


@dataclass(frozen=True)
class Shown:
    reference: datetime
    inputs: dict[str, Any]


@dataclass(frozen=True)
class Change:
    sources: set[str]
    meter_changed: bool
    bid: bool
    bid_settled: bool
    reason: str
    digest: str
    arrivals: list[datetime]
    meter: dict[str, int]


def newer_for_day(
    day: date,
    tomorrow: date,
    shown: Shown,
    weather: dict[str, Run],
    meter: dict[str, int],
    *,
    arrivals: dict[str, datetime] | None = None,
    revisions: tuple[int, ...] = (),
    calculated: dict[str, Any] | None = None,
    morning: datetime | None = None,
    checked: dict[str, datetime] | None = None,
    withdrawn: set[int] | None = None,
    bid_known: bool = False,
) -> Change:
    old = recorded(shown.inputs)
    changed = {k for k, r in weather.items() if k not in old or r.start > old[k].start}
    prior = shown.inputs.get("meter_state") or {}
    different = {k for k in meter.keys() | prior.keys() if meter.get(k) != prior.get(k)}
    times = [t for k in changed if (t := weather[k].arrival)]
    times.extend(t for k in different if (t := (arrivals or {}).get(k)))
    used = old.get("weathernext")
    bid_start = bid_run(day).starts_at
    bid = day == tomorrow and "weathernext" in changed and weather["weathernext"].start == bid_start
    reason = ""
    if calculated is not None:
        shared = old.keys() & weather.keys()
        older = {k for k in shared if weather[k].start < old[k].start}
        if withdrawn:
            hosted = shown.inputs.get("target_runs") or {}
            older -= {k for k in older if k in hosted and old[k].id in withdrawn}
        if older and (morning is None or (shown.reference >= morning and older == shared)):
            reason = "older_weather"
        if calculated.get("meter_sha256") == shown.inputs.get("meter_sha256"):
            different.clear()
    # A withheld correction can have read a newer run. It never becomes a pin of the base.
    advanced = any(k in old and at > old[k].start for k, at in (checked or {}).items())
    if not (morning or changed or different or advanced or reason):
        reason = "not_newer"
    runs = {source: run.id for source, run in weather.items()}
    state = canonical_json((day, runs, meter, revisions))
    digest = sha256(state.encode()).hexdigest()
    return Change(
        changed,
        bool(different),
        bid,
        bool(used and used.start >= bid_start) or (bid_known and not bid),
        reason,
        digest,
        times,
        meter,
    )


@dataclass
class RefreshPlan:
    slot: datetime
    days: dict[date, Change] = field(default_factory=dict)
    tried: dict[str, str] = field(default_factory=dict)
    active: bool = False
    checked: dict[date, dict[str, datetime]] = field(default_factory=dict)
    missing: set[date] = field(default_factory=set)

    @property
    def pending(self) -> dict[date, Change]:
        return {d: c for d, c in self.days.items() if not c.reason and c.digest not in self.tried}

    @property
    def outcomes(self) -> dict[str, str]:
        return {d.isoformat(): c.digest for d, c in self.pending.items()}

    def ready(self, morning: datetime, now: datetime) -> bool:
        if self.active or not (changes := self.pending):
            return False
        times = [at for change in changes.values() for at in change.arrivals]
        if not times:
            return True
        ready = min(max(times) + GATHER_QUIET, min(times) + GATHER_MAX)
        last = bid_sale_quiet_start(morning) - LEASE
        return now >= ready or (
            any(c.bid for c in changes.values()) and now < last <= ready + timedelta(minutes=1)
        )


def refresh_paused(now: datetime) -> bool:
    return in_morning_protection(now, LEASE) or in_bid_closing_quiet(now, LEASE)
