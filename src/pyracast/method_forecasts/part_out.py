"""The forecast of a day with a loss of stations or panels, laid over the whole plant's."""

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import asdict, dataclass, field, fields, replace
from datetime import date, datetime, timedelta
from functools import cached_property
from math import fsum
from typing import Any, Self

import numpy as np

from pyracast.forecast_method.contract import DatedFacts, DayForecast, FloatArray, PlantFacts
from pyracast.forecast_method.open_blend import in_force_on
from pyracast.incidents.capacity_timeline import CapacityTimeline, PartialOutage
from pyracast.incidents.evidence import (
    decode_instant,
    decode_moment,
    decode_panels,
    decode_stations,
)
from pyracast.local_time import local_day_bounds
from pyracast.plants.capacity import local_day
from pyracast.plants.numerics import PowerInterval
from pyracast.shared_correction.part_out import (
    HourPart,
    PartInService,
    PartSlice,
    WholePlantDay,
    with_part_out,
)

# In the stored stages of a forecast that a loss came near.
WHOLE_PLANT = "whole_plant"
_HOUR = timedelta(hours=1)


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
        return part.limit_mw
    if not part:
        return cap_mw
    total = fsum(piece.seconds for piece in part)
    return (
        fsum(
            piece.seconds * (cap_mw if piece.part is None else piece.part.limit_mw)
            for piece in part
        )
        / total
    )


def limits_mw(parts: Iterable[HourPart], cap_mw: float) -> FloatArray:
    return np.array([_hour_limit(part, cap_mw) for part in parts])


def has_split_hours(parts: Iterable[HourPart]) -> bool:
    return any(isinstance(part, tuple) and len(part) > 1 for part in parts)


def _offset_slices(
    slices: tuple[tuple[float, float | None, float], ...],
) -> list[tuple[float, float, float | None, float]]:
    cursor = 0.0
    positioned: list[tuple[float, float, float | None, float]] = []
    for seconds, power, limit in slices:
        positioned.append((cursor, cursor + seconds, power, limit))
        cursor += seconds
    return positioned


def quarter_part_profile(
    whole: WholePlantDay, parts: Sequence[HourPart]
) -> tuple[FloatArray, FloatArray]:
    """Per-quarter `(caps_mw, weights)` of shape `(len(parts), 4)` preserving sub-hour edges."""
    caps = np.empty((len(parts), 4), dtype=np.float64)
    weights = np.empty((len(parts), 4), dtype=np.float64)
    for hour_idx, (hour, part) in enumerate(zip(whole.hours, parts, strict=True)):
        positioned = _offset_slices(hour.slice_powers(part, whole.cap_mw))
        for q_idx in range(4):
            q_start = q_idx * 900.0
            q_end = (q_idx + 1) * 900.0
            cap_sum = 0.0
            weight_sum = 0.0
            for s_start, s_end, power, limit in positioned:
                overlap = min(q_end, s_end) - max(q_start, s_start)
                if overlap > 0.0:
                    cap_sum += overlap * limit
                    weight_sum += overlap * (0.0 if power is None else power)
            caps[hour_idx, q_idx] = cap_sum / 900.0
            weights[hour_idx, q_idx] = weight_sum / 900.0
    return caps, weights


def sliced_power_steps(
    whole: WholePlantDay, parts: Sequence[HourPart], hour_starts: Sequence[datetime]
) -> tuple[PowerInterval, ...]:
    """Power intervals preserving sub-hour partial-loss boundaries for downstream stop overlays."""
    result: list[PowerInterval] = []
    for hour_start, hour, part in zip(hour_starts, whole.hours, parts, strict=True):
        if not isinstance(part, tuple) or len(part) <= 1 or hour.power_mw is None:
            result.append(
                PowerInterval(hour_start, hour_start + _HOUR, hour.left_by_hour(part, whole.cap_mw))
            )
            continue
        cursor = hour_start
        for seconds, power, _ in hour.slice_powers(part, whole.cap_mw):
            end = cursor + timedelta(seconds=seconds)
            result.append(PowerInterval(cursor, end, power))
            cursor = end
    return tuple(result)


def _split_quarter_interval(
    q_step: PowerInterval,
    overlaps: Sequence[tuple[datetime, datetime, float, float, float]],
) -> list[PowerInterval]:
    if q_step.power_mw is None:
        return [q_step]
    target_energy = q_step.power_mw / 4.0
    caps = [limit * (seconds / 3600.0) for _, _, seconds, _, limit in overlaps]
    weights = [(seconds / 3600.0) * power for _, _, seconds, power, _ in overlaps]
    if fsum(weights) <= 0.0:
        weights = list(caps)
    if fsum(weights) <= 0.0:
        return [PowerInterval(s, e, 0.0) for s, e, _, _, _ in overlaps]
    energies = [0.0] * len(overlaps)
    fixed = [False] * len(overlaps)
    remaining = target_energy
    while True:
        free = [i for i, is_fixed in enumerate(fixed) if not is_fixed]
        if not free:
            break
        w_sum = fsum(weights[i] for i in free)
        if w_sum <= 0.0:
            w_sum = fsum(caps[i] for i in free)
            share_weights = [caps[i] for i in free]
        else:
            share_weights = [weights[i] for i in free]
        if w_sum <= 0.0:
            break
        clipped = False
        for i, w in zip(free, share_weights, strict=True):
            value = remaining * (w / w_sum)
            if value > caps[i] > 0.0:
                energies[i] = caps[i]
                fixed[i] = True
                clipped = True
            else:
                energies[i] = value
        if not clipped:
            break
        remaining = max(
            0.0, fsum([target_energy, *(-energies[i] for i in range(len(overlaps)) if fixed[i])])
        )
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
        if not isinstance(part, tuple) or len(part) <= 1 or hour.power_mw is None:
            result.extend(hour_quarters)
            continue
        positioned = _offset_slices(hour.slice_powers(part, whole.cap_mw))
        for q_idx, q_step in enumerate(hour_quarters):
            q_start_s = q_idx * 900.0
            q_end_s = (q_idx + 1) * 900.0
            overlaps: list[tuple[datetime, datetime, float, float, float]] = []
            for s_start, s_end, power, limit in positioned:
                a = max(q_start_s, s_start)
                b = min(q_end_s, s_end)
                if b > a:
                    overlaps.append(
                        (
                            hour_start + timedelta(seconds=a),
                            hour_start + timedelta(seconds=b),
                            b - a,
                            0.0 if power is None else power,
                            limit,
                        )
                    )
            if len(overlaps) <= 1:
                result.append(q_step)
            else:
                result.extend(_split_quarter_interval(q_step, overlaps))
    return tuple(result)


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
        parts = parts_in_service(self.timeline, [hour.start for hour in day.hours], cap_mw)
        left = with_part_out(day, whole, parts)
        known = {item.name: getattr(left, item.name) for item in fields(DayForecast)}
        kept = DayWithoutLosses(whole, near, self.plant.site.altitude_m)
        return PartOutDay(**known, without_losses=kept, parts=parts)


def parts_in_service(
    timeline: CapacityTimeline, hours: Sequence[datetime], cap_mw: float
) -> tuple[HourPart, ...]:
    result: list[HourPart] = []
    for hour in hours:
        spans = timeline.slices(hour, hour + _HOUR)
        if len(spans) == 1:
            result.append(spans[0][2].part_in_service(cap_mw))
            continue
        slices = tuple(
            PartSlice((end - start).total_seconds(), capacity.part_in_service(cap_mw))
            for start, end, capacity in spans
        )
        first = slices[0].part
        result.append(first if all(piece.part == first for piece in slices) else slices)
    return tuple(result)
