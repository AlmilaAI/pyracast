"""The forecast of a day with a loss of stations or panels, laid over the whole plant's."""

from collections.abc import Iterable, Iterator, Mapping, Sequence
from dataclasses import asdict, dataclass, field, fields, replace
from datetime import UTC, date, datetime, timedelta
from functools import cached_property
from itertools import pairwise
from math import fsum
from typing import Any, Self

import numpy as np

from pyracast.forecast_method.contract import DatedFacts, DayForecast, FloatArray, PlantFacts
from pyracast.forecast_method.open_blend import in_force_on
from pyracast.incidents.capacity_timeline import CapacityTimeline, PartialOutage
from pyracast.incidents.evidence import (
    decode_grid_limit,
    decode_instant,
    decode_moment,
    decode_panels,
    decode_stations,
)
from pyracast.local_time import local_day_bounds
from pyracast.plants.capacity import local_day
from pyracast.plants.numerics import PowerInterval
from pyracast.plants.quarter_forecast import capped_quarter_energies
from pyracast.shared_correction.part_out import (
    GridHour,
    HourPart,
    PartInService,
    PartSlice,
    WholeHour,
    WholePlantDay,
    with_part_out,
)
from pyracast.solar import Daylight, daylight_window

# In the stored stages of a forecast that a loss came near.
WHOLE_PLANT = "whole_plant"
_HOUR = timedelta(hours=1)
_QUARTER = timedelta(minutes=15)


@dataclass(frozen=True)
class DayWithoutLosses:
    """The whole plant's day and the losses its forecast counts, so that a figure for any other
    choice of losses needs no second calculation."""

    whole: WholePlantDay
    losses: tuple[PartialOutage, ...]
    altitude_m: float

    def as_dict(self) -> dict[str, object]:
        return {
            **self.whole.as_dict(),
            "altitude_m": self.altitude_m,
            "losses": [
                {
                    "starts_at": loss.starts_at.isoformat(),
                    "ends_at": None if loss.back_at is None else loss.back_at.isoformat(),
                    "stations_out": sorted(loss.stations),
                    "available_dc_mw": loss.panels_mw,
                    **(
                        {"grid_limit_mw": loss.grid_limit_mw}
                        if loss.grid_limit_mw is not None
                        else {}
                    ),
                }
                for loss in self.losses
            ],
        }

    @classmethod
    def recorded(cls, stages: Mapping[str, Any] | None) -> Self | None:
        """None where no loss came near the day, and for a forecast that kept no whole day."""
        stored = (stages or {}).get(WHOLE_PLANT)
        if stored is None:
            return None
        return cls(
            WholePlantDay.from_dict(stored),
            tuple(
                PartialOutage(
                    decode_instant(loss["starts_at"]),
                    decode_moment(loss["ends_at"]),
                    frozenset(decode_stations(loss["stations_out"])),
                    decode_panels(loss["available_dc_mw"]),
                    grid_limit_mw=decode_grid_limit(loss.get("grid_limit_mw")),
                )
                for loss in stored["losses"]
            ),
            float(stored["altitude_m"]),
        )


@dataclass(frozen=True)
class PartOutDay(DayForecast):
    """Its hours hold the losses; `parts` says per hour what they leave of the plant."""

    without_losses: DayWithoutLosses = field(kw_only=True)
    parts: tuple[HourPart, ...] = field(kw_only=True)

    @property
    def limits_mw(self) -> FloatArray:
        return limits_mw(self.parts, self.without_losses.whole.cap_mw)


def _hour_limit(part: HourPart, cap_mw: float) -> float:
    if part is None:
        return cap_mw
    if isinstance(part, PartInService):
        return part.export_mw
    if isinstance(part, GridHour):
        return fsum(part.quarters_mwh)
    if not part:
        return cap_mw
    total = fsum(piece.duration.total_seconds() for piece in part)
    return (
        fsum(
            piece.duration.total_seconds()
            * (cap_mw if piece.part is None else piece.part.export_mw)
            for piece in part
        )
        / total
    )


def limits_mw(parts: Iterable[HourPart], cap_mw: float) -> FloatArray:
    return np.array([_hour_limit(part, cap_mw) for part in parts])


def grid_hour(part: HourPart) -> bool:
    if isinstance(part, GridHour):
        return True
    if isinstance(part, tuple):
        return any(grid_hour(piece.part) for piece in part)
    return part is not None and part.export_mw < part.limit_mw


def has_split_hours(parts: Iterable[HourPart]) -> bool:
    return any(_split(part) for part in parts)


def _split(part: HourPart) -> bool:
    return isinstance(part, GridHour) or (isinstance(part, tuple) and len(part) > 1)


def _offset_slices(
    slices: tuple[tuple[timedelta, float | None, float], ...],
) -> list[tuple[timedelta, timedelta, float | None, float]]:
    cursor = timedelta()
    positioned: list[tuple[timedelta, timedelta, float | None, float]] = []
    for duration, power, limit in slices:
        positioned.append((cursor, cursor + duration, power, limit))
        cursor += duration
    return positioned


def quarter_part_profile(
    whole: WholePlantDay, parts: Sequence[HourPart]
) -> tuple[FloatArray, FloatArray | None]:
    """Per-quarter `(caps_mw, weights)` of shape `(len(parts), 4)` preserving sub-hour edges."""
    caps = np.empty((len(parts), 4), dtype=np.float64)
    weights = np.empty((len(parts), 4), dtype=np.float64)
    use_sky = not any(
        p.equipment_split if isinstance(p, GridHour) else isinstance(p, tuple) for p in parts
    )
    for hour_idx, (hour, part) in enumerate(zip(whole.hours, parts, strict=True)):
        if isinstance(part, GridHour):
            caps[hour_idx] = weights[hour_idx] = np.array(part.quarters_mwh) * 4
            continue
        positioned = _offset_slices(hour.slice_powers(part, whole.cap_mw))
        for q_idx in range(4):
            q_start = q_idx * _QUARTER
            q_end = (q_idx + 1) * _QUARTER
            cap_sum = 0.0
            weight_sum = 0.0
            for s_start, s_end, power, limit in positioned:
                overlap = (min(q_end, s_end) - max(q_start, s_start)).total_seconds()
                if overlap > 0.0:
                    cap_sum += overlap * limit
                    weight_sum += overlap * (0.0 if power is None else power)
            caps[hour_idx, q_idx] = min(whole.cap_mw, cap_sum / 900.0)
            weights[hour_idx, q_idx] = weight_sum / 900.0
    return caps, None if use_sky else weights


def sliced_power_steps(
    whole: WholePlantDay, parts: Sequence[HourPart], hour_starts: Sequence[datetime]
) -> tuple[PowerInterval, ...]:
    """Power intervals preserving sub-hour partial-loss boundaries for downstream stop overlays."""
    result: list[PowerInterval] = []
    for hour_start, hour, part in zip(hour_starts, whole.hours, parts, strict=True):
        if not _split(part) or hour.power_mw is None:
            result.append(
                PowerInterval(hour_start, hour_start + _HOUR, hour.left_by_hour(part, whole.cap_mw))
            )
            continue
        cursor = hour_start
        for duration, power, _ in hour.slice_powers(part, whole.cap_mw):
            end = cursor + duration
            result.append(PowerInterval(cursor, end, power))
            cursor = end
    return tuple(result)


def _allocate_capped(total: float, weights: Sequence[float], caps: Sequence[float]) -> list[float]:
    """Distribute `total` across arbitrary unequal-length pieces up to `caps`."""
    n = len(caps)
    energies = [0.0] * n
    if total <= 0.0 or fsum(caps) <= 0.0:
        return energies
    free = [i for i in range(n) if caps[i] > 0.0]
    remaining = total
    while free:
        w_sum = fsum(weights[i] for i in free)
        basis = weights if w_sum > 0.0 else caps
        b_sum = w_sum if w_sum > 0.0 else fsum(caps[i] for i in free)
        hit = [i for i in free if remaining * (basis[i] / b_sum) > caps[i]]
        if not hit:
            for i in free:
                energies[i] = remaining * (basis[i] / b_sum)
            break
        for i in hit:
            energies[i] = caps[i]
        free = [i for i in free if i not in hit]
        remaining = max(0.0, fsum([total, *(-energies[i] for i in range(n) if i not in free)]))
    return energies


def _split_quarter_interval(
    q_step: PowerInterval,
    overlaps: Sequence[tuple[datetime, datetime, float, float, float]],
) -> list[PowerInterval]:
    if q_step.power_mw is None:
        return [q_step]
    caps = [limit * (seconds / 3600.0) for _, _, seconds, _, limit in overlaps]
    weights = [(seconds / 3600.0) * power for _, _, seconds, power, _ in overlaps]
    energies = _allocate_capped(q_step.power_mw / 4.0, weights, caps)
    return [
        PowerInterval(s, e, energy / (seconds / 3600.0))
        for (s, e, seconds, _, _), energy in zip(overlaps, energies, strict=True)
    ]


def sliced_quarter_steps(
    quarter_steps: Sequence[PowerInterval],
    whole: WholePlantDay,
    parts: Sequence[HourPart],
    hour_starts: Sequence[datetime],
) -> tuple[PowerInterval, ...]:
    """Preserve mid-quarter partial-loss boundaries before laying on full stops."""
    if not has_split_hours(parts) or len(quarter_steps) != 4 * len(hour_starts):
        return tuple(quarter_steps)
    result: list[PowerInterval] = []
    for hour_idx, (hour_start, hour, part) in enumerate(
        zip(hour_starts, whole.hours, parts, strict=True)
    ):
        hour_quarters = quarter_steps[4 * hour_idx : 4 * (hour_idx + 1)]
        if not _split(part) or hour.power_mw is None:
            result.extend(hour_quarters)
            continue
        if grid_hour(part):
            result.extend(sliced_power_steps(replace(whole, hours=(hour,)), (part,), (hour_start,)))
        else:
            slices = hour.slice_powers(part, whole.cap_mw)
            result.extend(piece for _, piece in _quarter_pieces(hour_quarters, hour_start, slices))
    return tuple(result)


def _quarter_pieces(
    hour_quarters: Sequence[PowerInterval],
    hour_start: datetime,
    slices: tuple[tuple[timedelta, float | None, float], ...],
) -> Iterator[tuple[int, PowerInterval]]:
    positioned = _offset_slices(slices)
    for q_idx, q_step in enumerate(hour_quarters):
        q_start = q_idx * _QUARTER
        q_end = (q_idx + 1) * _QUARTER
        overlaps: list[tuple[datetime, datetime, float, float, float]] = []
        for s_start, s_end, power, limit in positioned:
            a = max(q_start, s_start)
            b = min(q_end, s_end)
            if b > a:
                overlaps.append(
                    (
                        hour_start + a,
                        hour_start + b,
                        (b - a).total_seconds(),
                        0.0 if power is None else power,
                        limit,
                    )
                )
        if len(overlaps) <= 1:
            yield q_idx, q_step
        else:
            for piece in _split_quarter_interval(q_step, overlaps):
                yield q_idx, piece


def recorded_stages(day: DayForecast) -> dict[str, object] | None:
    stages = {} if day.stages is None else asdict(day.stages)
    if isinstance(day, PartOutDay):
        stages[WHOLE_PLANT] = day.without_losses.as_dict()
    return stages or None


def _facts_on(plant: PlantFacts, day: date) -> DatedFacts:
    return plant.facts_by_date[in_force_on([row.first_day for row in plant.facts_by_date], day)]


@dataclass(frozen=True)
class LossesOnDays:
    """The partial losses that a forecast counts, on its target days."""

    plant: PlantFacts
    days: tuple[date, ...]
    timeline: CapacityTimeline
    known_at: datetime

    @cached_property
    def first_day(self) -> date | None:
        return min((day for day in self.days if self._near(day)), default=None)

    def _bounds(self, day: date) -> tuple[datetime, datetime]:
        return local_day_bounds(day, self.plant.timezone)

    def _near(self, day: date) -> tuple[PartialOutage, ...]:
        """The losses on the day, and those before it that may go on into it."""
        start, end = self._bounds(day)
        since = min(start, self.known_at)
        every = (loss for period in self.timeline.periods for loss in period.capacity.losses)
        return tuple(
            loss
            for loss in dict.fromkeys(every)
            if loss.starts_at < end and (loss.back_at is None or loss.back_at > since)
        )

    def plant_whole_from(self, day: date) -> PlantFacts:
        start, _ = self._bounds(day)
        first_days = {day} | {
            local_day(period.starts_at, self.plant.timezone)
            for period in self.timeline.periods
            if period.starts_at > start
        }
        whole = (
            DatedFacts(
                first,
                self.timeline.at(self._bounds(first)[0]).capacity.row.dc_capacity_mw,
                _facts_on(self.plant, first).export_limit_mw,
            )
            for first in sorted(first_days)
        )
        before = (row for row in self.plant.facts_by_date if row.first_day < day)
        return replace(self.plant, facts_by_date=(*before, *whole))

    def laid_on(self, day: DayForecast, uncapped_mw: FloatArray | None) -> DayForecast:
        """`day` is of the whole plant and `uncapped_mw` what its base held before the cap."""
        near = self._near(day.day)
        if not day.hours or not near:
            return day
        cap_mw = _facts_on(self.plant, day.day).export_limit_mw
        whole = WholePlantDay.of(day, uncapped_mw, cap_mw)
        parts = forecast_parts(
            self.timeline, [hour.start for hour in day.hours], whole, self.plant, day.day
        )
        left = with_part_out(day, whole, parts)
        known = {item.name: getattr(left, item.name) for item in fields(DayForecast)}
        kept = DayWithoutLosses(whole, near, self.plant.site.altitude_m)
        return PartOutDay(**known, without_losses=kept, parts=parts)


def parts_in_service(
    timeline: CapacityTimeline,
    hours: Sequence[datetime],
    cap_mw: float,
    *,
    equipment_only: bool = False,
) -> tuple[HourPart, ...]:
    result: list[HourPart] = []
    for hour in hours:
        pieces: list[PartSlice] = []
        for start, end, capacity in timeline.slices(hour, hour + _HOUR):
            if equipment_only:
                capacity = replace(
                    capacity,
                    losses=tuple(loss for loss in capacity.losses if loss.grid_limit_mw is None),
                )
            part = capacity.part_in_service(cap_mw)
            duration = end - start
            if equipment_only and pieces and pieces[-1].part == part:
                duration += pieces.pop().duration
            pieces.append(PartSlice(duration, part))
        first = pieces[0].part
        result.append(first if all(piece.part == first for piece in pieces) else tuple(pieces))
    return tuple(result)


def _equipment_quarters(
    plant: PlantFacts,
    target: date,
    whole: WholePlantDay,
    equipment: Sequence[HourPart],
    starts: Sequence[datetime],
) -> FloatArray:
    caps, weights = (
        quarter_part_profile(whole, equipment) if has_split_hours(equipment) else (None, None)
    )
    layout = plant.layouts_by_date[
        in_force_on([row.first_day for row in plant.layouts_by_date], target)
    ]
    return capped_quarter_energies(
        plant.site,
        _facts_on(plant, target),
        layout,
        np.array(
            [np.datetime64(start.astimezone(UTC).replace(tzinfo=None), "s") for start in starts]
        ),
        np.array([power or 0.0 for power in whole.left_by(equipment)], dtype=np.float64),
        limits_mw(equipment, whole.cap_mw),
        quarter_caps_mw=caps,
        quarter_weights=weights,
    )


def _profile_limit(supply: Sequence[tuple[float, float]], upper: float, grid: float) -> float:
    # Solve sum(duration * min(supply, ceiling)) = upper. A smaller upper
    # can only lower the ceiling, never shift energy into a weaker quarter.
    if upper >= fsum(power * (seconds / 3600) for power, seconds in supply):
        return grid
    remaining = fsum(seconds for _, seconds in supply)
    budget = upper * 3600
    for power, seconds in sorted(supply):
        if budget <= power * remaining:
            return min(grid, max(0.0, budget / remaining))
        budget -= seconds * power
        remaining -= seconds
    return grid


def _lit_supply(
    supply_steps: Sequence[tuple[int, PowerInterval]], daylight: Daylight, cap: float
) -> Iterator[tuple[int, timedelta, timedelta, float, bool]]:
    hour_start = supply_steps[0][1].start
    for quarter, step in supply_steps:
        edges = sorted(
            {
                step.start,
                step.end,
                *(
                    edge
                    for window in daylight.windows
                    for edge in window
                    if step.start < edge < step.end
                ),
            }
        )
        spans = [
            (left, right, any(a <= left < b for a, b in daylight.windows))
            for left, right in pairwise(edges)
        ]
        lit = sum((right - left for left, right, up in spans if up), timedelta())
        power = step.power_mw or 0.0
        duration = step.end - step.start
        clipped = False
        if lit < duration:
            required = power * duration.total_seconds()
            clipped = required > cap * lit.total_seconds()
            power = min(cap, required / lit.total_seconds()) if lit else 0.0
        for left, right, up in spans:
            yield quarter, left - hour_start, right - hour_start, power if up else 0.0, clipped


def _state_ceiling(
    hour: WholeHour,
    cap: float,
    equipment: PartInService,
    supply: Sequence[tuple[float, float]],
    upper: float | None,
    limit: float,
) -> float:
    if limit >= equipment.limit_mw:
        return limit
    full = hour.left_by(equipment, cap)
    if not full or upper is None or upper >= full:
        return limit
    # Apply the step loss fraction only to supply from this equipment state.
    energy = fsum(power * (seconds / 3600) for power, seconds in supply)
    return _profile_limit(supply, energy * (upper / full), limit)


def _grid_hour(
    hour: WholeHour,
    cap: float,
    states: HourPart,
    supply_steps: Sequence[tuple[int, PowerInterval]],
    daylight: Daylight,
    original: FloatArray,
    equipment_split: bool,
) -> GridHour:
    slices = _offset_slices(hour.slice_powers(states, cap))
    active = [piece.part for piece in states] if isinstance(states, tuple) else [states]
    supply = _lit_supply(supply_steps, daylight, cap)
    # Group by equipment alone. A grid change must not change the supply it clips.
    baseline: dict[PartInService, list[tuple[float, float]]] = {}
    spans = []
    bounds = {}
    clipped: set[int] = set()
    for quarter, begin, end, power, daylight_clipped in supply:
        if daylight_clipped:
            clipped.add(quarter)
        for state, (left, right, upper, limit) in zip(active, slices, strict=True):
            duration = min(end, right) - max(begin, left)
            if duration <= timedelta():
                continue
            key = (
                replace(state, grid_limit_mw=None)
                if isinstance(state, PartInService)
                else PartInService(1, cap)
            )
            baseline.setdefault(key, []).append((power, duration.total_seconds()))
            bounds[key, limit] = upper
            spans.append((quarter, duration, power, key, limit))

    ceilings = {
        (key, limit): _state_ceiling(hour, cap, key, baseline[key], upper, limit)
        for (key, limit), upper in bounds.items()
    }
    pieces = []
    energies: list[list[float]] = [[] for _ in range(4)]
    for q, duration, power, key, limit in spans:
        delivered = min(power, ceilings[key, limit])
        pieces.append((duration, delivered))
        energies[q].append(delivered * (duration.total_seconds() / 3600))
        if delivered < power:
            clipped.add(q)
    quarters = tuple(
        fsum(values) if q in clipped else float(original[q]) for q, values in enumerate(energies)
    )
    return GridHour(tuple(pieces), quarters, equipment_split)


def forecast_parts(
    timeline: CapacityTimeline,
    starts: Sequence[datetime],
    whole: WholePlantDay,
    plant: PlantFacts,
    target: date,
) -> tuple[HourPart, ...]:
    parts = parts_in_service(timeline, starts, whole.cap_mw)
    if not any(map(grid_hour, parts)):
        return parts
    equipment = parts_in_service(timeline, starts, whole.cap_mw, equipment_only=True)
    quarters = _equipment_quarters(plant, target, whole, equipment, starts)
    daylight = daylight_window(target, plant.timezone, plant.site.latitude, plant.site.longitude)
    result = list(parts)
    for idx, (start, part, hour) in enumerate(zip(starts, parts, whole.hours, strict=True)):
        if not grid_hour(part) or hour.power_mw is None:
            continue
        profile = tuple(
            PowerInterval(
                start + timedelta(minutes=15 * q),
                start + timedelta(minutes=15 * (q + 1)),
                float(energy * 4),
            )
            for q, energy in enumerate(quarters[idx])
        )
        supply = tuple(
            _quarter_pieces(profile, start, hour.slice_powers(equipment[idx], whole.cap_mw))
        )
        result[idx] = _grid_hour(
            hour,
            whole.cap_mw,
            part,
            supply,
            daylight,
            quarters[idx],
            isinstance(equipment[idx], tuple),
        )
    return tuple(result)
