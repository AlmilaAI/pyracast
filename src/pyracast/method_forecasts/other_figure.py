"""The one figure shown beside the forecast of a day with an outage, for page, mail and file."""

import logging
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from math import fsum, isclose
from typing import Any, cast

from pyracast.background.failures import log_failure
from pyracast.forecast_method.contract import DatedFacts, PlantFacts, Site
from pyracast.incidents.capacity_in_service import partial_outages
from pyracast.incidents.capacity_timeline import PartialOutage, capacity_timeline
from pyracast.incidents.evidence import IncidentEvidence
from pyracast.incidents.models import PARTIAL_EFFECTS, OutageEffect
from pyracast.local_time import local_day_bounds
from pyracast.plants.incident_forecasts import KnownOutages
from pyracast.plants.issued_forecasts import capacity_for_source
from pyracast.plants.layout import dated_layouts, method_cap_mw
from pyracast.plants.method_outlook import issued_day, stops_laid_on
from pyracast.plants.models import MethodIssue, MethodIssueVersion, PlantConfiguration
from pyracast.plants.numerics import PowerInterval
from pyracast.stored_data import decoding

from .part_out import DayWithoutLosses, limits_mw, parts_in_service
from .payloads import power_payload, quarter_figures

logger = logging.getLogger(__name__)

# A full stop as its record says it, and a loss of a part of the plant as the forecast counted it.
type Outage = IncidentEvidence | PartialOutage

_KEPT_KEYS = ("factor", "model_version", "configuration", "provenance")
MAX_RETURN_HOUR_OUTAGES = 3


class Assumption(StrEnum):
    OUTAGE_OVER = "outage_over"
    OUTAGE_GOES_ON = "outage_goes_on"
    NO_OUTAGE = "no_outage"


@dataclass(frozen=True, slots=True)
class OtherFigure:
    assumption: Assumption
    result: dict[str, Any]

    def as_dict(self) -> dict[str, Any]:
        return {"assumption": self.assumption.value, "result": self.result}


@dataclass(frozen=True, slots=True)
class OpenOutageItem:
    """One running outage without a known end offered as a return-hour choice."""

    title: str
    effect: str
    stations_out: tuple[int, ...] = ()
    available_dc_mw: float | None = None

    def as_dict(self) -> dict[str, object]:
        return {
            "title": self.title,
            "effect": self.effect,
            "stations_out": list(self.stations_out),
            "available_dc_mw": self.available_dc_mw,
        }


@dataclass(frozen=True, slots=True)
class ReturnHourStates:
    """Energies (MWh) for each subset mask `0 .. 2^k - 1` of up to three running open-ended
    outages on the day. Bit `j` of `mask` is 1 while outage `j` is still running."""

    outages: tuple[OpenOutageItem, ...]
    hourly_states: tuple[dict[str, float], ...]
    quarter_states: tuple[dict[str, float], ...] = ()

    def as_dict(self) -> dict[str, object]:
        data: dict[str, object] = {
            "outages": [item.as_dict() for item in self.outages],
            "hourly_states": list(self.hourly_states),
        }
        if self.quarter_states:
            data["quarter_states"] = list(self.quarter_states)
        return data


def _covers(outage: Outage, start: datetime, end: datetime) -> bool:
    return outage.starts_at < end and (outage.ends_at is None or outage.ends_at > start)


def assumed_instead(
    outages: Sequence[Outage], start: datetime, end: datetime, now: datetime
) -> Iterator[tuple[Assumption, tuple[Outage, ...]]]:
    """What a reader of the day from `start` to `end` may have to reckon with besides the forecast,
    the likeliest first, and the outages it leaves: one without an end is over, else one that should
    end goes on, else none comes. The first two are nobody's question once the day has passed."""
    if now < end:
        running = [row for row in outages if row.starts_at <= now and _covers(row, now, end)]
        if open_ended := [row for row in running if row.ends_at is None]:
            yield Assumption.OUTAGE_OVER, tuple(r for r in outages if r not in open_ended)
        elif ending := [row for row in running if row.ends_at is not None and row.ends_at < end]:
            yield (
                Assumption.OUTAGE_GOES_ON,
                tuple(replace(row, ends_at=None) if row in ending else row for row in outages),
            )
    if any(_covers(row, start, end) for row in outages):
        yield Assumption.NO_OUTAGE, ()


def _with_losses(
    issue: MethodIssue,
    version: MethodIssueVersion | None,
    day: DayWithoutLosses,
    losses: tuple[PartialOutage, ...],
    stored: Mapping[str, Any],
    stored_steps: tuple[PowerInterval, ...],
) -> tuple[Mapping[str, Any], tuple[PowerInterval, ...]]:
    """The stored figures with other losses than the forecast counted."""
    configuration = cast(PlantConfiguration, issue.configuration)
    row = capacity_for_source(issue, version)
    zone, target, cap_mw = configuration.timezone, issue.target_date, day.whole.cap_mw
    parts = parts_in_service(
        capacity_timeline((row,), losses, zone), [step.start for step in stored_steps], cap_mw
    )
    steps = tuple(
        replace(step, power_mw=power)
        for step, power in zip(stored_steps, day.whole.left_by(parts), strict=True)
    )
    plant = PlantFacts(
        Site(configuration.latitude, configuration.longitude, day.altitude_m),
        zone,
        (DatedFacts(row.first_day, row.dc_capacity_mw, cap_mw),),
        dated_layouts((row,)),
    )
    result = power_payload(steps, target, plant, row, 60, configuration.measurement_basis)
    result |= {key: stored[key] for key in _KEPT_KEYS if key in stored}
    if stored["resolution_minutes"] == 15:
        limit_mw = method_cap_mw(row, configuration.measurement_basis)
        result = quarter_figures(result, steps, target, plant, limit_mw, limits_mw(parts, cap_mw))
    return result, steps


def _reads_the_same(one: Mapping[str, Any], other: Mapping[str, Any]) -> bool:
    def energies(result: Mapping[str, Any]) -> list[float | None]:
        return [row["energy_mwh"] for row in result["intervals"]]

    pairs = list(zip(energies(one), energies(other), strict=True))
    return all(
        a is b is None or (a is not None and b is not None and isclose(a, b, abs_tol=1e-9))
        for a, b in pairs
    )


def forecast_under_outages(
    issue: MethodIssue,
    version: MethodIssueVersion | None,
    *,
    losses: tuple[PartialOutage, ...],
    stops: tuple[IncidentEvidence, ...],
    resolution_minutes: int,
    now: datetime,
    day: DayWithoutLosses | None = None,
    stored: tuple[Mapping[str, Any], tuple[PowerInterval, ...]] | None = None,
) -> dict[str, Any]:
    """Read-only forecast of `issue` under a trial set of partial losses and full stops.
    Writes nothing and leaves the stored forecast untouched."""
    configuration = cast(PlantConfiguration, issue.configuration)
    start, end = local_day_bounds(issue.target_date, configuration.timezone)
    if day is None:
        with decoding("method_issue", issue.pk):
            day = DayWithoutLosses.recorded((version or issue).stages)
    if stored is None:
        base_result, _, steps = issued_day(issue, version, resolution_minutes)
        result: Mapping[str, Any] = base_result
    else:
        result, steps = stored
    counted = day.losses if day else ()
    if day is not None and losses != counted:
        result, steps = _with_losses(issue, version, day, losses, result, steps)
    day_stops = tuple(row for row in stops if row.stops_plant and _covers(row, start, end))
    if scenario := stops_laid_on(issue, version, result, steps, day_stops, now):
        result = scenario["result"]
    return dict(result)


def other_figure(
    issue: MethodIssue,
    version: MethodIssueVersion | None,
    shown: Mapping[str, Any],
    known: KnownOutages,
    now: datetime,
) -> OtherFigure | None:
    """`shown` is the forecast, full stops included. `known` holds the records that last beyond
    `now` or touch the day; an end stated since the forecast counts, though it moves no figure. None
    where nothing else would read differently, or the day's loss is not in the forecast yet."""
    configuration = cast(PlantConfiguration, issue.configuration)
    with decoding("method_issue", issue.pk):
        day = DayWithoutLosses.recorded((version or issue).stages)
    counted = day.losses if day else ()
    losses = counted if known.losses is None else partial_outages(known.losses)
    start, end = local_day_bounds(issue.target_date, configuration.timezone)
    if day is None and any(_covers(row, start, end) for row in losses):
        return None
    full_stops = tuple(row for row in known.stops if row.stops_plant)
    base_result, _, base_steps = issued_day(issue, version, shown["resolution_minutes"])
    stored = (base_result, base_steps)
    for assumption, left in assumed_instead((*full_stops, *losses), start, end, now):
        left_losses = tuple(row for row in left if isinstance(row, PartialOutage))
        left_stops = tuple(row for row in left if isinstance(row, IncidentEvidence))
        result = forecast_under_outages(
            issue,
            version,
            losses=left_losses,
            stops=left_stops,
            resolution_minutes=shown["resolution_minutes"],
            now=now,
            day=day,
            stored=stored,
        )
        if not _reads_the_same(result, shown):
            return OtherFigure(assumption, result)
    return None


def safe_other_figure(
    issue: MethodIssue,
    version: MethodIssueVersion | None,
    shown: Mapping[str, Any],
    known: KnownOutages,
    now: datetime,
) -> dict[str, Any] | None:
    """Beside the forecast, which it never holds back."""
    try:
        figure = other_figure(issue, version, shown, known, now)
    except Exception as error:
        log_failure(
            logger, "other_figure_failed", error, plant_id=issue.plant_id, issue_id=issue.pk
        )
        return None
    return None if figure is None else figure.as_dict()


def _open_item(outage: Outage) -> OpenOutageItem:
    if isinstance(outage, IncidentEvidence):
        return OpenOutageItem(
            title=outage.title.strip(),
            effect=outage.effect.value,
            stations_out=outage.stations_out,
            available_dc_mw=outage.available_dc_mw,
        )
    effect = OutageEffect.STATIONS_OUT if outage.stations else OutageEffect.REDUCED_CAPACITY
    return OpenOutageItem(
        title="",
        effect=effect.value,
        stations_out=tuple(sorted(outage.stations)),
        available_dc_mw=outage.panels_mw,
    )


def _hourly_energy_map(
    result: Mapping[str, Any], day_start: datetime
) -> tuple[dict[str, float] | None, dict[str, float] | None]:
    """`(hourly_map, quarter_map)` keyed by UTC ISO start; None if any interval is incomplete."""
    rows = cast(list[Mapping[str, Any]], result["intervals"])
    if result["resolution_minutes"] == 60:
        hourly: dict[str, float] = {}
        for row in rows:
            if row.get("complete") is not True or row.get("energy_mwh") is None:
                return None, None
            hourly[datetime.fromisoformat(row["start"]).astimezone(UTC).isoformat()] = float(
                row["energy_mwh"]
            )
        return hourly, None
    start_utc = day_start.astimezone(UTC)
    quarters: dict[str, float] = {}
    buckets: dict[int, list[float]] = {}
    for row in rows:
        if row.get("complete") is not True or row.get("energy_mwh") is None:
            return None, None
        begin = datetime.fromisoformat(row["start"]).astimezone(UTC)
        energy = float(row["energy_mwh"])
        quarters[begin.isoformat()] = energy
        hour_idx = int((begin - start_utc).total_seconds() // 3600)
        buckets.setdefault(hour_idx, []).append(energy)
    hourly = {}
    for hour_idx in sorted(buckets):
        if len(buckets[hour_idx]) != 4:
            return None, None
        hour_start = (start_utc + timedelta(hours=hour_idx)).isoformat()
        hourly[hour_start] = fsum(buckets[hour_idx])
    return hourly, quarters


def return_hour_states(
    issue: MethodIssue,
    version: MethodIssueVersion | None,
    shown: Mapping[str, Any],
    known: KnownOutages,
    now: datetime,
) -> ReturnHourStates | None:
    """Subset energies for 1..3 running open-ended outages on the day; None otherwise."""
    configuration = cast(PlantConfiguration, issue.configuration)
    start, end = local_day_bounds(issue.target_date, configuration.timezone)
    if now >= end:
        return None
    with decoding("method_issue", issue.pk):
        day = DayWithoutLosses.recorded((version or issue).stages)
    counted = day.losses if day else ()
    raw_losses: Sequence[Outage] = (
        counted
        if known.losses is None
        else tuple(
            row
            for row in known.losses
            if row.cancelled_at is None and row.effect in PARTIAL_EFFECTS
        )
    )
    if day is None and any(_covers(row, start, end) for row in raw_losses):
        return None
    full_stops = tuple(row for row in known.stops if row.stops_plant)
    all_outages: tuple[Outage, ...] = (*full_stops, *raw_losses)
    open_outages = tuple(
        sorted(
            (
                row
                for row in all_outages
                if row.starts_at <= now and row.ends_at is None and _covers(row, now, end)
            ),
            key=lambda row: (
                row.starts_at,
                row.incident_id if isinstance(row, IncidentEvidence) else 0,
            ),
        )
    )
    if not (1 <= len(open_outages) <= MAX_RETURN_HOUR_OUTAGES):
        return None

    open_set = set(open_outages)
    fixed = tuple(row for row in all_outages if row not in open_set)
    base_result, _, base_steps = issued_day(issue, version, shown["resolution_minutes"])
    stored = (base_result, base_steps)

    def as_partial(row: Outage) -> PartialOutage:
        if isinstance(row, PartialOutage):
            return row
        return PartialOutage(
            row.starts_at, row.ends_at, frozenset(row.stations_out), row.available_dc_mw
        )

    hourly_states: list[dict[str, float]] = []
    quarter_states: list[dict[str, float]] = []
    mask_zero_result: dict[str, Any] | None = None
    full_mask = (1 << len(open_outages)) - 1
    all_active_result: dict[str, Any] | None = None
    for mask in range(1 << len(open_outages)):
        active: list[Outage] = list(fixed)
        for bit, outage in enumerate(open_outages):
            if (mask >> bit) & 1:
                active.append(outage)
        mask_stops = tuple(
            row for row in active if isinstance(row, IncidentEvidence) and row.stops_plant
        )
        mask_losses = tuple(
            as_partial(row)
            for row in active
            if isinstance(row, PartialOutage) or not row.stops_plant
        )
        result = forecast_under_outages(
            issue,
            version,
            losses=mask_losses,
            stops=mask_stops,
            resolution_minutes=shown["resolution_minutes"],
            now=now,
            day=day,
            stored=stored,
        )
        if mask == 0:
            mask_zero_result = result
        if mask == full_mask:
            all_active_result = result
        hourly, quarters = _hourly_energy_map(result, start)
        if hourly is None:
            return None
        hourly_states.append(hourly)
        if quarters is not None:
            quarter_states.append(quarters)
    if (
        mask_zero_result is None
        or all_active_result is None
        or _reads_the_same(mask_zero_result, shown)
        or not _reads_the_same(all_active_result, shown)
    ):
        return None
    return ReturnHourStates(
        outages=tuple(_open_item(row) for row in open_outages),
        hourly_states=tuple(hourly_states),
        quarter_states=tuple(quarter_states),
    )


def safe_return_hour_states(
    issue: MethodIssue,
    version: MethodIssueVersion | None,
    shown: Mapping[str, Any],
    known: KnownOutages,
    now: datetime,
) -> dict[str, object] | None:
    """Interactive return-hour table beside the forecast, which it never holds back."""
    try:
        states = return_hour_states(issue, version, shown, known, now)
    except Exception as error:
        log_failure(
            logger, "return_hour_states_failed", error, plant_id=issue.plant_id, issue_id=issue.pk
        )
        return None
    return None if states is None else states.as_dict()
