"""The one figure shown beside the forecast of a day with an outage, for page, mail and file."""

import logging
from collections.abc import Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from itertools import pairwise
from math import fsum, isclose
from typing import Any, cast

from pyracast.background.failures import log_failure
from pyracast.forecast_method.contract import DatedFacts, PlantFacts, Site
from pyracast.incidents.capacity_in_service import partial_outages
from pyracast.incidents.capacity_timeline import PartialOutage, capacity_timeline
from pyracast.incidents.evidence import IncidentEvidence
from pyracast.incidents.models import PARTIAL_EFFECTS, IncidentKind, OutageEffect
from pyracast.local_time import local_day_bounds
from pyracast.plants.capacity import Row, in_force, plant_capacity
from pyracast.plants.incident_forecasts import KnownOutages, counted_losses, issue_power_intervals
from pyracast.plants.incident_policy import for_meter
from pyracast.plants.intervals import Span, merge_spans, overlaps_any
from pyracast.plants.issued_forecasts import capacity_for_source
from pyracast.plants.layout import dated_layouts, method_cap_mw
from pyracast.plants.method_outlook import issued_day, result_to_act_on, stops_laid_on
from pyracast.plants.models import MethodIssue, MethodIssueVersion, Plant, PlantConfiguration
from pyracast.plants.numerics import PowerInterval
from pyracast.shared_correction.part_out import HourPart
from pyracast.stored_data import decoding

from .part_out import (
    WHOLE_PLANT,
    DayWithoutLosses,
    forecast_parts,
    has_split_hours,
    limits_mw,
    sliced_power_steps,
    sliced_quarter_steps,
)
from .payloads import power_payload, quarter_figures

logger = logging.getLogger(__name__)

# A full stop as its record says it, and a loss of a part of the plant as the forecast counted it.
type Outage = IncidentEvidence | PartialOutage
type OutageKey = tuple[str, datetime, datetime | None, tuple[int, ...], float | None, float | None]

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

    effect: str
    stations_out: tuple[int, ...] = ()
    available_dc_mw: float | None = None
    grid_limit_mw: float | None = None

    def as_dict(self) -> dict[str, object]:
        return {
            "effect": self.effect,
            "stations_out": list(self.stations_out),
            "available_dc_mw": self.available_dc_mw,
            **({"grid_limit_mw": self.grid_limit_mw} if self.grid_limit_mw is not None else {}),
        }


@dataclass(frozen=True, slots=True)
class ReturnHourStates:
    """Energies (MWh) for each subset mask `0 .. 2^k - 1` of up to three running open-ended
    outages on the day. Bit `j` of `mask` is 1 while outage `j` is still running."""

    outages: tuple[OpenOutageItem, ...]
    hourly_states: tuple[dict[str, float], ...]
    quarter_states: tuple[dict[str, float], ...] = ()
    hours: tuple[str, ...] = ()

    def as_dict(self) -> dict[str, object]:
        data: dict[str, object] = {
            "outages": [item.as_dict() for item in self.outages],
            "hours": list(self.hours),
            "hourly_states": list(self.hourly_states),
        }
        if self.quarter_states:
            data["quarter_states"] = list(self.quarter_states)
        return data


@dataclass(frozen=True, slots=True)
class DayOutage:
    """One outage that counts in the forecast shown for a day."""

    effect: str
    starts_at: datetime
    ends_at: datetime | None
    stations_out: tuple[int, ...] = ()
    available_dc_mw: float | None = None
    grid_limit_mw: float | None = None
    low_price: bool = False

    def as_dict(self) -> dict[str, object]:
        return {
            "effect": self.effect,
            "starts_at": self.starts_at.astimezone(UTC).isoformat(),
            "ends_at": None if self.ends_at is None else self.ends_at.astimezone(UTC).isoformat(),
            "stations_out": list(self.stations_out),
            "available_dc_mw": self.available_dc_mw,
            **({"grid_limit_mw": self.grid_limit_mw} if self.grid_limit_mw is not None else {}),
            **({"low_price": True} if self.low_price else {}),
        }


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


def _trial_parts(
    issue: MethodIssue,
    row: Row,
    day: DayWithoutLosses,
    losses: tuple[PartialOutage, ...],
    stored_steps: tuple[PowerInterval, ...],
) -> tuple[PlantFacts, tuple[HourPart, ...]]:
    configuration = cast(PlantConfiguration, issue.configuration)
    zone, target, cap_mw = configuration.timezone, issue.target_date, day.whole.cap_mw
    plant = PlantFacts(
        Site(configuration.latitude, configuration.longitude, day.altitude_m),
        zone,
        (DatedFacts(row.first_day, row.dc_capacity_mw, cap_mw),),
        dated_layouts((row,)),
    )
    parts = forecast_parts(
        capacity_timeline((row,), losses, zone),
        [step.start for step in stored_steps],
        day.whole,
        plant,
        target,
    )
    return plant, parts


def _with_losses(
    issue: MethodIssue,
    version: MethodIssueVersion | None,
    day: DayWithoutLosses,
    losses: tuple[PartialOutage, ...],
    stored: Mapping[str, Any],
    stored_steps: tuple[PowerInterval, ...],
) -> tuple[Mapping[str, Any], tuple[PowerInterval, ...], tuple[HourPart, ...]]:
    """The stored figures with other losses than the forecast counted."""
    configuration = cast(PlantConfiguration, issue.configuration)
    row = capacity_for_source(issue, version)
    target, cap_mw = issue.target_date, day.whole.cap_mw
    plant, parts = _trial_parts(issue, row, day, losses, stored_steps)
    steps = tuple(
        replace(step, power_mw=power)
        for step, power in zip(stored_steps, day.whole.left_by(parts), strict=True)
    )
    result = power_payload(steps, target, plant, row, 60, configuration.measurement_basis)
    result |= {key: stored[key] for key in _KEPT_KEYS if key in stored}
    if stored["resolution_minutes"] == 15:
        limit_mw = method_cap_mw(row, configuration.measurement_basis)
        result = quarter_figures(
            result,
            steps,
            target,
            plant,
            limit_mw,
            limits_mw(parts, cap_mw),
            whole=day.whole,
            parts=parts,
        )
    return result, steps, parts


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
    result, scenario = _under_outages(
        issue,
        version,
        losses=losses,
        stops=stops,
        resolution_minutes=resolution_minutes,
        now=now,
        day=day,
        stored=stored,
    )
    return dict(result_to_act_on(result, scenario))


def strict_forecast_under_outages(
    issue: MethodIssue,
    version: MethodIssueVersion | None,
    *,
    losses: tuple[PartialOutage, ...],
    stops: tuple[IncidentEvidence, ...],
    resolution_minutes: int,
    now: datetime,
    day: DayWithoutLosses | None = None,
    stored: tuple[Mapping[str, Any], tuple[PowerInterval, ...]] | None = None,
    recompute_losses: bool = False,
) -> dict[str, Any] | None:
    """Like `forecast_under_outages`, but returns None instead of falling back to the base
    forecast when a full-stop scenario is missing, unknown-impact, or incomplete."""
    result, scenario = _under_outages(
        issue,
        version,
        losses=losses,
        stops=stops,
        resolution_minutes=resolution_minutes,
        now=now,
        day=day,
        stored=stored,
        recompute_losses=recompute_losses,
    )
    if not stops:
        return result
    if scenario is None or scenario["status"] == "unknown_impact":
        return None
    affected = cast(dict[str, Any], scenario["result"])
    if (
        result.get("daylight", {}).get("energy_mwh") is not None
        and affected.get("daylight", {}).get("energy_mwh") is None
    ):
        return None
    return affected


def _under_outages(
    issue: MethodIssue,
    version: MethodIssueVersion | None,
    *,
    losses: tuple[PartialOutage, ...],
    stops: tuple[IncidentEvidence, ...],
    resolution_minutes: int,
    now: datetime,
    day: DayWithoutLosses | None = None,
    stored: tuple[Mapping[str, Any], tuple[PowerInterval, ...]] | None = None,
    recompute_losses: bool = False,
) -> tuple[dict[str, Any], dict[str, Any] | None]:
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
    losses = for_meter(losses, configuration.measurement_basis)
    parts: tuple[HourPart, ...] | None = None
    if day is not None and (recompute_losses or losses != counted):
        result, steps, parts = _with_losses(issue, version, day, losses, result, steps)
    day_stops = tuple(row for row in stops if _covers(row, start, end))
    scenario = None
    if day_stops:
        hourly_for_stops = steps
        steps_override: tuple[PowerInterval, ...] | None = None
        if day is not None and losses:
            if parts is None:
                row = capacity_for_source(issue, version)
                _, parts = _trial_parts(issue, row, day, losses, steps)
            if has_split_hours(parts):
                hour_starts = [step.start for step in steps]
                hourly_for_stops = sliced_power_steps(day.whole, parts, hour_starts)
                if result["resolution_minutes"] == 15:
                    with decoding("method_issue", 0 if issue.pk is None else issue.pk):
                        q_steps = issue_power_intervals(result, 15)
                    steps_override = sliced_quarter_steps(q_steps, day.whole, parts, hour_starts)
                else:
                    steps_override = hourly_for_stops
        scenario = cast(
            dict[str, Any],
            stops_laid_on(
                issue,
                version,
                result,
                hourly_for_stops,
                day_stops,
                now,
                steps_override=steps_override,
                recorded=False,
            ),
        )
    return dict(result), scenario


def _level(
    rows: tuple[PartialOutage, ...], moment: datetime
) -> tuple[frozenset[int], float | None, float | None]:
    active = [
        row
        for row in rows
        if row.starts_at <= moment and (row.back_at is None or row.back_at > moment)
    ]
    return (
        frozenset(n for row in active for n in row.stations),
        min((row.panels_mw for row in active if row.panels_mw is not None), default=None),
        min((row.grid_limit_mw for row in active if row.grid_limit_mw is not None), default=None),
    )


def _changed_spans(
    counted: tuple[PartialOutage, ...],
    current: tuple[PartialOutage, ...],
    start: datetime,
    end: datetime,
) -> tuple[list[Span], list[Span]]:
    edges = {start, end}
    for row in (*counted, *current):
        for edge in (row.starts_at, row.back_at):
            if edge is not None and start < edge < end:
                edges.add(edge)
    equipment, grid = [], []
    for a, b in pairwise(sorted(edges)):
        before, after = _level(counted, a), _level(current, a)
        if before[:2] != after[:2]:
            equipment.append((a, b))
        elif before[2] != after[2]:
            grid.append((a, b))
    return equipment, grid


_QUARTER = timedelta(minutes=15)


def _intersections(changed: Sequence[Span], windows: Sequence[Span]) -> list[Span]:
    return [
        (max(left, start), min(right, end))
        for left, right in changed
        for start, end in windows
        if left < end and start < right
    ]


def _limited_energy(
    start: datetime,
    end: datetime,
    windows: tuple[Span, ...],
    zeros: list[Span],
    changed: list[Span],
    quarters: Mapping[datetime, float | None],
) -> float | None:
    # As in _grid_hour, a boundary quarter carries its entire energy in its lit part.
    # A wholly dark quarter adjacent to it retains the stored energy.
    if not zeros:
        return None
    kept = []
    while start < end:
        stop = start + _QUARTER
        lit = _intersections([(start, stop)], windows)
        if not lit or _intersections(lit, zeros) != lit:
            energy = quarters.get(start)
            if energy is None or overlaps_any(changed, start, stop):
                return None
            kept.append(energy)
        start = stop
    return fsum(kept)


def _apply_known_limits(
    result: dict[str, Any],
    spans: list[Span],
    windows: tuple[Span, ...],
    zeros: list[Span],
    quarters: Mapping[datetime, float | None],
    daylight_hours: Sequence[Span],
) -> None:
    pending = False
    missing: list[Span] = []
    removed = []
    for row in result["intervals"]:
        start, end = datetime.fromisoformat(row["start"]), datetime.fromisoformat(row["end"])
        if not overlaps_any(spans, start, end):
            continue
        if row["energy_mwh"] is None or not row.get("complete", True):
            missing.append((start, end))
            continue
        energy = _limited_energy(start, end, windows, zeros, spans, quarters)
        if energy is None:
            pending = True
            missing.append((start, end))
            row.update(
                energy_mwh=None,
                partial_energy_mwh=None,
                mean_power_mw=None,
                coverage_fraction=0.0,
                complete=False,
            )
        else:
            removed.append(row["energy_mwh"] - energy)
            row.update(
                energy_mwh=energy,
                partial_energy_mwh=energy,
                mean_power_mw=energy * 3600 / (end - start).total_seconds(),
            )
    for summary in (result, result.get("daylight")):
        if not summary:
            continue
        if missing and (summary is result or _intersections(missing, daylight_hours)):
            summary.update(
                energy_mwh=None, partial_energy_mwh=None, coverage_fraction=None, complete=False
            )
        elif removed:
            for key in ("energy_mwh", "partial_energy_mwh"):
                if summary.get(key) is not None:
                    summary[key] = max(0.0, summary[key] - fsum(removed))
    result["quality_flags"].append("outage_update_pending" if pending else "outage_adjusted")


def current_outage_figure(
    plant: Plant,
    issue: MethodIssue,
    version: MethodIssueVersion | None,
    result: dict[str, Any],
    steps: tuple[PowerInterval, ...],
    known: KnownOutages,
    now: datetime,
    *,
    pinned_capacity: bool = False,
) -> tuple[dict[str, Any], dict[str, Any] | None]:
    source = version or issue
    with decoding("method_issue", issue.pk):
        stages = (
            {WHOLE_PLANT: source.whole_plant} if hasattr(source, "whole_plant") else source.stages
        )
        day = DayWithoutLosses.recorded(stages)
    configuration = cast(PlantConfiguration, issue.configuration)
    start, end = steps[0].start, steps[-1].end
    counted = (
        day.losses
        if day
        else for_meter(
            partial_outages(counted_losses(plant.pk, source)), configuration.measurement_basis
        )
    )
    current = for_meter(partial_outages(known.losses or ()), configuration.measurement_basis)
    equipment, grid = (
        _changed_spans(counted, current, start, end) if known.losses is not None else ([], [])
    )
    stops = tuple(row for row in known.stops if row.overlaps(start, end))
    if (equipment or grid) and day is not None:
        pinned = capacity_for_source(issue, version)
        latest = (
            pinned if pinned_capacity else in_force(plant_capacity(plant)[1], issue.target_date)
        )
        if (
            latest is not None
            and pinned.limits == latest.limits
            and pinned.arrays == latest.arrays
            and pinned.stations == latest.stations
            and pinned.inverter_station_count == latest.inverter_station_count
        ):
            adjusted, scenario = _under_outages(
                issue,
                version,
                losses=current,
                stops=stops,
                resolution_minutes=result["resolution_minutes"],
                now=now,
                day=day,
                stored=(result, steps),
            )
            for shown in (adjusted, scenario["result"] if scenario else None):
                if shown is not None:
                    shown["quality_flags"] = list(
                        dict.fromkeys(
                            [
                                *result["quality_flags"],
                                *shown.get("quality_flags", ()),
                                "outage_adjusted",
                            ]
                        )
                    )
            return adjusted, scenario
    scenario = stops_laid_on(issue, version, result, steps, stops, now) if stops else None
    if equipment or grid:
        windows = tuple(
            (datetime.fromisoformat(row["start"]), datetime.fromisoformat(row["end"]))
            for row in result.get("daylight", {}).get("windows", ())
        )
        if "windows" not in result.get("daylight", {}):
            windows = ((start, end),)
        # A new equipment loss cannot reduce a whole zero hour. A previously reduced
        # zero, or a dark quarter of a nonzero hour, gives no such guarantee.
        uncertain = [
            (step.start, step.end)
            for step in steps
            if step.power_mw != 0
            or step.end - step.start != timedelta(hours=1)
            or any(
                loss.starts_at < step.end and (loss.back_at is None or loss.back_at > step.start)
                for loss in counted
            )
        ]
        changed = merge_spans(
            [*_intersections(equipment, uncertain), *_intersections(grid, windows)]
        )
        if not changed:
            return result, scenario
        zeros = merge_spans(
            (loss.starts_at, loss.back_at or end) for loss in current if loss.grid_limit_mw == 0
        )
        quarters = {}
        if zeros and result["resolution_minutes"] == 60 and "15" in (source.payloads or {}):
            quarter_result, _, _ = issued_day(issue, version, 15)
            quarters = {
                datetime.fromisoformat(row["start"]): row["energy_mwh"]
                for row in quarter_result["intervals"]
            }
        daylight_hours = [
            (step.start, step.end) for step in steps if overlaps_any(windows, step.start, step.end)
        ]
        _apply_known_limits(result, changed, windows, zeros, quarters, daylight_hours)
        if scenario:
            unresolved = changed
            for stop in stops:
                if stop.stops_plant:
                    unresolved = [
                        (left, right)
                        for a, b in unresolved
                        for left, right in (
                            (a, min(b, stop.starts_at)),
                            (max(a, stop.ends_at or end), b),
                        )
                        if left < right
                    ]
            unaffected = {
                q: value
                for q, value in quarters.items()
                if not any(stop.stops_plant and stop.overlaps(q, q + _QUARTER) for stop in stops)
            }
            _apply_known_limits(
                scenario["result"], unresolved, windows, zeros, unaffected, daylight_hours
            )
            if scenario["status"] != "unknown_impact":
                result = scenario["result"]
    return result, scenario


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
    if "outage_update_pending" in shown.get("quality_flags", ()):
        return None
    configuration = cast(PlantConfiguration, issue.configuration)
    with decoding("method_issue", issue.pk):
        day = DayWithoutLosses.recorded((version or issue).stages)
    counted = day.losses if day else ()
    losses = for_meter(
        counted if known.losses is None else partial_outages(known.losses),
        configuration.measurement_basis,
    )
    start, end = local_day_bounds(issue.target_date, configuration.timezone)
    if day is None and (
        "outage_adjusted" in shown.get("quality_flags", ())
        or any(_covers(row, start, end) for row in losses)
    ):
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


def _partial_effect(loss: PartialOutage) -> OutageEffect:
    if loss.grid_limit_mw is not None:
        return OutageEffect.GRID_LIMIT
    return OutageEffect.STATIONS_OUT if loss.stations else OutageEffect.REDUCED_CAPACITY


def _open_item(outage: Outage) -> OpenOutageItem:
    if isinstance(outage, IncidentEvidence):
        return OpenOutageItem(
            effect=outage.effect.value,
            stations_out=outage.stations_out,
            available_dc_mw=outage.available_dc_mw,
            grid_limit_mw=outage.grid_limit_mw,
        )
    effect = _partial_effect(outage)
    return OpenOutageItem(
        effect=effect.value,
        stations_out=tuple(sorted(outage.stations)),
        available_dc_mw=outage.panels_mw,
        grid_limit_mw=outage.grid_limit_mw,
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


@dataclass(frozen=True, slots=True)
class PrecomputedReturnHours:
    """Return-hour states prepared outside delivery locks, validated by identity before reuse."""

    issue_id: int
    version_id: int | None
    resolution_minutes: int
    all_outages: tuple[OutageKey, ...]
    open_outages: tuple[OutageKey, ...]
    states: ReturnHourStates


def _outage_key(row: Outage) -> OutageKey:
    if isinstance(row, IncidentEvidence):
        return (
            row.effect.value,
            row.starts_at.astimezone(UTC),
            None if row.ends_at is None else row.ends_at.astimezone(UTC),
            row.stations_out,
            row.available_dc_mw,
            row.grid_limit_mw,
        )
    effect = _partial_effect(row)
    return (
        effect.value,
        row.starts_at.astimezone(UTC),
        None if row.back_at is None else row.back_at.astimezone(UTC),
        tuple(sorted(row.stations)),
        row.panels_mw,
        row.grid_limit_mw,
    )


def _maps_match(one: Mapping[str, float], other: Mapping[str, float]) -> bool:
    return one.keys() == other.keys() and all(
        isclose(one[key], other[key], abs_tol=1e-9) for key in one
    )


def _as_partial(row: Outage) -> PartialOutage:
    if isinstance(row, PartialOutage):
        return row
    return PartialOutage(
        row.starts_at,
        row.ends_at,
        frozenset(row.stations_out),
        row.available_dc_mw,
        grid_limit_mw=row.grid_limit_mw,
    )


def _has_subhour_edge(losses: Iterable[PartialOutage], start: datetime, end: datetime) -> bool:
    start_utc, end_utc = start.astimezone(UTC), end.astimezone(UTC)
    for loss in losses:
        for edge in (loss.starts_at, loss.back_at):
            if edge is None:
                continue
            moment = edge.astimezone(UTC)
            if start_utc < moment < end_utc and (moment - start_utc).total_seconds() % 3600 != 0:
                return True
    return False


@dataclass(frozen=True, slots=True)
class _DayOpenOutages:
    start: datetime
    end: datetime
    day: DayWithoutLosses | None
    counted: tuple[PartialOutage, ...]
    raw_losses: Sequence[Outage]
    full_stops: tuple[IncidentEvidence, ...]
    all_outages: tuple[Outage, ...]
    open_outages: tuple[Outage, ...]

    def identity(self) -> tuple[tuple[OutageKey, ...], tuple[OutageKey, ...]]:
        keys = (_outage_key(row) for row in self.all_outages if _covers(row, self.start, self.end))
        # Dated ends sort before open ends. The open choices keep their mask bit positions.
        all_keys = tuple(sorted(keys, key=lambda key: (key[2] is None, key)))
        return all_keys, tuple(_outage_key(row) for row in self.open_outages)


def _day_open_outages(
    issue: MethodIssue,
    version: MethodIssueVersion | None,
    known: KnownOutages,
    now: datetime,
) -> _DayOpenOutages | None:
    configuration = cast(PlantConfiguration, issue.configuration)
    start, end = local_day_bounds(issue.target_date, configuration.timezone)
    if now >= start:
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
    raw_losses = for_meter(raw_losses, configuration.measurement_basis)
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
    return _DayOpenOutages(
        start=start,
        end=end,
        day=day,
        counted=counted,
        raw_losses=raw_losses,
        full_stops=full_stops,
        all_outages=all_outages,
        open_outages=open_outages,
    )


def _matching_precomputed(
    precomputed: PrecomputedReturnHours | None,
    *,
    identity: tuple[int, int | None, int, tuple[OutageKey, ...], tuple[OutageKey, ...]],
    shown: Mapping[str, Any],
    over_result: Mapping[str, Any] | None,
    start: datetime,
) -> ReturnHourStates | None:
    if precomputed is None:
        return None
    actual = (
        precomputed.issue_id,
        precomputed.version_id,
        precomputed.resolution_minutes,
        precomputed.all_outages,
        precomputed.open_outages,
    )
    if actual != identity:
        return None
    shown_h, shown_q = _hourly_energy_map(shown, start)
    if shown_h is None or not _maps_match(precomputed.states.hourly_states[-1], shown_h):
        return None
    if shown_q is not None and (
        not precomputed.states.quarter_states
        or not _maps_match(precomputed.states.quarter_states[-1], shown_q)
    ):
        return None
    if over_result is not None and _reads_the_same(over_result, shown):
        return None
    return precomputed.states


def daylight_hour_starts(result: Mapping[str, Any], hourly_keys: Iterable[str]) -> tuple[str, ...]:
    """Ordered UTC ISO hour starts overlapping the day's daylight windows; empty if incomplete."""
    daylight = result.get("daylight")
    raw_windows = daylight.get("windows") if isinstance(daylight, Mapping) else None
    if (
        not isinstance(daylight, Mapping)
        or daylight.get("complete") is not True
        or not isinstance(raw_windows, list)
        or not raw_windows
    ):
        return ()
    windows = tuple(
        (
            datetime.fromisoformat(w["start"]).astimezone(UTC),
            datetime.fromisoformat(w["end"]).astimezone(UTC),
        )
        for w in raw_windows
    )
    return tuple(
        key
        for key in hourly_keys
        if any(
            (begin := datetime.fromisoformat(key).astimezone(UTC)) < w_end
            and begin + timedelta(hours=1) > w_start
            for w_start, w_end in windows
        )
    )


def _can_reuse_shown(resolved: _DayOpenOutages) -> bool:
    active_partials = frozenset(
        _as_partial(row)
        for row in resolved.raw_losses
        if _covers(row, resolved.start, resolved.end)
    )
    counted_partials = frozenset(
        row for row in resolved.counted if _covers(row, resolved.start, resolved.end)
    )
    day_stops = tuple(
        row for row in resolved.full_stops if _covers(row, resolved.start, resolved.end)
    )
    return active_partials == counted_partials and not (
        day_stops and _has_subhour_edge(counted_partials, resolved.start, resolved.end)
    )


def _mask_result(
    issue: MethodIssue,
    version: MethodIssueVersion | None,
    resolved: _DayOpenOutages,
    fixed: tuple[Outage, ...],
    mask: int,
    res_minutes: int,
    now: datetime,
    stored: tuple[Mapping[str, Any], tuple[PowerInterval, ...]],
) -> dict[str, Any]:
    active = [*fixed, *(o for bit, o in enumerate(resolved.open_outages) if (mask >> bit) & 1)]
    return forecast_under_outages(
        issue,
        version,
        losses=tuple(
            _as_partial(r) for r in active if isinstance(r, PartialOutage) or not r.stops_plant
        ),
        stops=tuple(r for r in active if isinstance(r, IncidentEvidence) and r.stops_plant),
        resolution_minutes=res_minutes,
        now=now,
        day=resolved.day,
        stored=stored,
    )


def _sunlit_base(
    issue: MethodIssue,
    version: MethodIssueVersion | None,
    shown: Mapping[str, Any],
    resolved: _DayOpenOutages,
) -> tuple[int, Mapping[str, Any], tuple[PowerInterval, ...], tuple[str, ...]] | None:
    shown_h, _ = _hourly_energy_map(shown, resolved.start)
    shown_dl = shown.get("daylight")
    if shown_h is None or not isinstance(shown_dl, Mapping) or shown_dl.get("complete") is not True:
        return None
    res_minutes = int(shown["resolution_minutes"])
    base_result, _, base_steps = issued_day(issue, version, res_minutes)
    hours = daylight_hour_starts(base_result, shown_h)
    if not hours:
        return None
    return res_minutes, base_result, base_steps, hours


def return_hours_available(
    issue: MethodIssue,
    version: MethodIssueVersion | None,
    shown: Mapping[str, Any],
    known: KnownOutages,
    other: Mapping[str, Any] | None,
    now: datetime,
) -> bool:
    """Single server rule for whether page and file offer return-hour choices for this day."""
    if not isinstance(other, Mapping) or other.get("assumption") != Assumption.OUTAGE_OVER:
        return False
    resolved = _day_open_outages(issue, version, known, now)
    if resolved is None:
        return False
    base = _sunlit_base(issue, version, shown, resolved)
    if base is None:
        return False
    res_minutes, base_result, base_steps, _ = base
    over_result = cast(Mapping[str, Any], other["result"])
    if _hourly_energy_map(over_result, resolved.start)[0] is None or _reads_the_same(
        over_result, shown
    ):
        return False
    if _can_reuse_shown(resolved):
        return True
    fixed = tuple(row for row in resolved.all_outages if row not in set(resolved.open_outages))
    full_mask = (1 << len(resolved.open_outages)) - 1
    return _reads_the_same(
        _mask_result(
            issue, version, resolved, fixed, full_mask, res_minutes, now, (base_result, base_steps)
        ),
        shown,
    )


def safe_return_hours_available(
    issue: MethodIssue,
    version: MethodIssueVersion | None,
    shown: Mapping[str, Any],
    known: KnownOutages,
    other: Mapping[str, Any] | None,
    now: datetime,
) -> bool:
    try:
        return return_hours_available(issue, version, shown, known, other, now)
    except Exception as error:
        log_failure(
            logger,
            "return_hours_available_failed",
            error,
            plant_id=issue.plant_id,
            issue_id=issue.pk,
        )
        return False


def day_outages(
    issue: MethodIssue,
    version: MethodIssueVersion | None,
    known: KnownOutages,
    day_start: datetime,
    day_end: datetime,
    *,
    scenario: Mapping[str, Any] | None,
) -> tuple[DayOutage, ...]:
    """Distinct outages that count in the shown forecast for `[day_start, day_end)`."""
    items: list[DayOutage] = []
    if scenario is not None and scenario.get("status") != "unknown_impact":
        items.extend(
            DayOutage(
                OutageEffect.PLANT_STOPPED.value,
                stop.starts_at,
                stop.ends_at,
                low_price=stop.kind == IncidentKind.PRICE,
            )
            for stop in known.stops
            if stop.stops_plant and _covers(stop, day_start, day_end)
        )
    with decoding("method_issue", issue.pk):
        day = DayWithoutLosses.recorded((version or issue).stages)
    losses = (
        for_meter(
            partial_outages(known.losses),
            cast(PlantConfiguration, issue.configuration).measurement_basis,
        )
        if known.losses is not None
        else (day.losses if day else ())
    )
    if losses:
        items.extend(
            DayOutage(
                _partial_effect(loss).value,
                loss.starts_at,
                loss.back_at,
                tuple(sorted(loss.stations)),
                loss.panels_mw,
                loss.grid_limit_mw,
            )
            for loss in losses
            if loss.starts_at < day_end and (loss.back_at is None or loss.back_at > day_start)
        )
    far = datetime.max.replace(tzinfo=UTC)
    return tuple(
        dict.fromkeys(
            sorted(
                items,
                key=lambda o: (
                    o.starts_at.astimezone(UTC),
                    o.ends_at is None,
                    far if o.ends_at is None else o.ends_at.astimezone(UTC),
                    o.effect,
                    o.stations_out,
                    o.available_dc_mw or 0.0,
                    o.grid_limit_mw,
                ),
            )
        )
    )


def safe_day_outages(
    issue: MethodIssue,
    version: MethodIssueVersion | None,
    known: KnownOutages,
    day_start: datetime,
    day_end: datetime,
    *,
    scenario: Mapping[str, Any] | None,
) -> list[dict[str, object]]:
    try:
        return [
            o.as_dict()
            for o in day_outages(issue, version, known, day_start, day_end, scenario=scenario)
        ]
    except Exception as error:
        log_failure(logger, "day_outages_failed", error, plant_id=issue.plant_id, issue_id=issue.pk)
        return []


def return_hour_states(
    issue: MethodIssue,
    version: MethodIssueVersion | None,
    shown: Mapping[str, Any],
    known: KnownOutages,
    now: datetime,
    *,
    over_result: Mapping[str, Any] | None = None,
    precomputed: PrecomputedReturnHours | None = None,
) -> ReturnHourStates | None:
    """Subset energies for 1..3 running open-ended outages on the day; None otherwise."""
    resolved = _day_open_outages(issue, version, known, now)
    if resolved is None:
        return None
    base = _sunlit_base(issue, version, shown, resolved)
    if base is None:
        return None
    res_minutes, base_result, base_steps, hours = base

    version_id = None if version is None else version.pk
    all_key, open_key = resolved.identity()
    reused = _matching_precomputed(
        precomputed,
        identity=(issue.pk, version_id, res_minutes, all_key, open_key),
        shown=shown,
        over_result=over_result,
        start=resolved.start,
    )
    if reused is not None:
        return reused

    open_set = set(resolved.open_outages)
    fixed = tuple(row for row in resolved.all_outages if row not in open_set)
    full_mask = (1 << len(resolved.open_outages)) - 1
    can_reuse_shown = _can_reuse_shown(resolved)

    stored: tuple[Mapping[str, Any], tuple[PowerInterval, ...]] = (base_result, base_steps)
    hourly_states: list[dict[str, float]] = []
    quarter_states: list[dict[str, float]] = []
    mask_zero_result: Mapping[str, Any] | None = None
    all_active_result: Mapping[str, Any] | None = None
    for mask in range(1 << len(resolved.open_outages)):
        if mask == 0 and over_result is not None:
            result: Mapping[str, Any] = over_result
        elif mask == full_mask and can_reuse_shown:
            result = shown
        else:
            result = _mask_result(issue, version, resolved, fixed, mask, res_minutes, now, stored)
        if mask == 0:
            mask_zero_result = result
        if mask == full_mask:
            all_active_result = result
        hourly, quarters = _hourly_energy_map(result, resolved.start)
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
        outages=tuple(_open_item(row) for row in resolved.open_outages),
        hourly_states=tuple(hourly_states),
        quarter_states=tuple(quarter_states),
        hours=hours,
    )


def prepare_return_hour_states(
    issue: MethodIssue,
    version: MethodIssueVersion | None,
    known: KnownOutages,
    resolution_minutes: int,
    now: datetime,
) -> PrecomputedReturnHours | None:
    """Prepare return-hour states outside delivery locks for reuse once identity is confirmed."""
    resolved = _day_open_outages(issue, version, known, now)
    if resolved is None:
        return None
    base_result, _, base_steps = issued_day(issue, version, resolution_minutes)
    day_stops = tuple(row for row in known.stops if row.overlaps(resolved.start, resolved.end))
    scenario = stops_laid_on(issue, version, base_result, base_steps, day_stops, now)
    shown = result_to_act_on(base_result, scenario)
    states = return_hour_states(issue, version, shown, known, now)
    if states is None:
        return None
    all_key, open_key = resolved.identity()
    return PrecomputedReturnHours(
        issue_id=issue.pk,
        version_id=None if version is None else version.pk,
        resolution_minutes=int(shown["resolution_minutes"]),
        all_outages=all_key,
        open_outages=open_key,
        states=states,
    )


def safe_return_hour_states(
    issue: MethodIssue,
    version: MethodIssueVersion | None,
    shown: Mapping[str, Any],
    known: KnownOutages,
    now: datetime,
    *,
    over_result: Mapping[str, Any] | None = None,
    precomputed: PrecomputedReturnHours | None = None,
) -> dict[str, object] | None:
    """Interactive return-hour table beside the forecast, which it never holds back."""
    try:
        states = return_hour_states(
            issue,
            version,
            shown,
            known,
            now,
            over_result=over_result,
            precomputed=precomputed,
        )
    except Exception as error:
        log_failure(
            logger, "return_hour_states_failed", error, plant_id=issue.plant_id, issue_id=issue.pk
        )
        return None
    return None if states is None else states.as_dict()
