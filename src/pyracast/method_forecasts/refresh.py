"""Compare a day's inputs independently of delivery order and wall-clock corrections."""

from collections.abc import Collection
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from hashlib import sha256
from typing import Any

from pyracast.background.deadlines import LEASE
from pyracast.forecast_method.contract import Member
from pyracast.plants.present_version import PRESENT_VERSION
from pyracast.update_clock import bid_sale_quiet_start, gathering, rounds_rest
from pyracast.weather_centres.runs import bid_run

from .assemble import canonical_json
from .calculation import DUAL_AXIS
from .centre_weather import sources_of
from .clock_evidence import effect

DAY = timedelta(days=1)
CLOCK_KEY = "clock"
_OUTSIDE = "outside_what_was_learnt:"
DCAC_WITHHELD = _OUTSIDE + "dcac"
SOURCES = {m.value for m in Member} | {s.name.lower() for s in sources_of(PRESENT_VERSION)}


def dcac_withheld(reason: str | None) -> bool:
    return (
        reason is not None
        and reason.startswith(_OUTSIDE)
        and "dcac" in reason.removeprefix(_OUTSIDE).split("+")
    )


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
        # A past day may read a model at a fixed lead, which no newer run of it refreshes.
        if name in SOURCES and key in pin
    }


@dataclass(frozen=True)
class Shown:
    reference: datetime
    inputs: dict[str, Any]
    correction_withheld: str | None = None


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
    check_clock: bool = False


def _corrected(inputs: dict[str, Any]) -> bool:
    return bool((inputs.get("calculation") or {}).get("corrected", True))


def _withdrawn_sources(
    inputs: dict[str, Any], used: dict[str, Run], withdrawn: set[int]
) -> set[str]:
    # Only the hosted runs can be withdrawn; a centre run's number can equal one of theirs.
    return {k for k in inputs.get("target_runs") or {} if k in used and used[k].id in withdrawn}


def _holds_newer_record(shown: dict[str, Any], calculated: dict[str, Any]) -> bool:
    """Whether it was made with another capacity or with an outage that the shown one lacks."""
    known = set(shown.get("incident_revision_ids") or ())
    outage = set(calculated.get("incident_revision_ids") or ()) - known
    return bool(outage) or calculated.get("capacity_id") != shown.get("capacity_id")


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
    withdrawn: set[int] | None = None,
    lost: Collection[str] = (),
    bid_known: bool = False,
) -> Change:
    """A source whose shown run is `lost` may go back to an older one."""
    if calculated is None and (
        shown.correction_withheld == DUAL_AXIS or dcac_withheld(shown.correction_withheld)
    ):
        weather = {key: run for key, run in weather.items() if key in Member}
        bid_known = True
    old = recorded(shown.inputs)
    taken_back = _withdrawn_sources(shown.inputs, old, withdrawn or set())
    # A withdrawn run can be issued again for the same start.
    changed = {
        k
        for k, r in weather.items()
        if k not in old
        or r.start > old[k].start
        or (k in taken_back and r.start == old[k].start and r.id != old[k].id)
    }
    prior = shown.inputs.get("meter_state") or {}
    different = {k for k in meter.keys() | prior.keys() if meter.get(k) != prior.get(k)}
    times = [t for k in changed if (t := weather[k].arrival)]
    times.extend(t for k in different if (t := (arrivals or {}).get(k)))
    check_clock = calculated is None and CLOCK_KEY in different
    used = old.get("weathernext")
    bid_start = bid_run(day).starts_at
    bid = day == tomorrow and "weathernext" in changed and weather["weathernext"].start == bid_start
    reason = ""
    if calculated is not None:
        shared = old.keys() & weather.keys()
        older = {k for k in shared if weather[k].start < old[k].start} - taken_back - {*lost}
        if all(
            calculated.get(k) == shown.inputs.get(k) for k in ("meter_sha256", "age_hours_sha256")
        ):
            different.clear()
        # An older edition may change learned MWh without changing what the clock rule does.
        if CLOCK_KEY in different and effect(shown.inputs) == effect(calculated):
            different.remove(CLOCK_KEY)
        # A renewal that brings a change of the plant's record is shown whatever weather it had.
        record_changed = morning is None and bool(
            different - {CLOCK_KEY} or _holds_newer_record(shown.inputs, calculated)
        )
        if not record_changed:
            if older and (morning is None or (shown.reference >= morning and older == shared)):
                reason = "older_weather"
            # The measured worth: a lost source costs more than the newer runs of others bring,
            # and a fresh morning beats the day before even without one.
            elif morning is None and (
                old.keys() - weather.keys() - taken_back
                or (_corrected(shown.inputs) and not _corrected(calculated))
            ):
                reason = "knows_less"
    if not (morning or changed or different or reason):
        reason = "not_newer"
    runs = {source: run.id for source, run in weather.items()}
    state = canonical_json((day, runs, meter, revisions))
    digest = sha256(state.encode()).hexdigest()
    return Change(
        changed,
        bool(different - {CLOCK_KEY}) if check_clock else bool(different),
        bid,
        bool(used and used.start >= bid_start) or (bid_known and not bid),
        reason,
        digest,
        times,
        meter,
        check_clock,
    )


@dataclass
class RefreshPlan:
    slot: datetime
    days: dict[date, Change] = field(default_factory=dict)
    tried: dict[str, str] = field(default_factory=dict)
    active: bool = False
    missing: set[date] = field(default_factory=set)
    # Days that no round has forecast for the plant yet.
    first: set[date] = field(default_factory=set)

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
        quiet, longest = gathering(now)
        ready = min(max(times) + quiet, min(times) + longest)
        last = bid_sale_quiet_start(morning) - LEASE
        return now >= ready or (
            any(c.bid for c in changes.values()) and now < last <= ready + timedelta(minutes=1)
        )


def refresh_paused(now: datetime) -> bool:
    return rounds_rest(now, LEASE)
