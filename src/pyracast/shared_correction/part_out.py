"""What a loss of stations or panels leaves of an hour forecast for the whole plant."""

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import timedelta
from math import fsum
from typing import Any, Self, cast

import numpy as np

from pyracast.forecast_method.contract import DayForecast, FloatArray

# Below it the base is dawn and dusk noise and no divisor.
_LEAST_BASE_SHARE = 0.01


@dataclass(frozen=True, slots=True)
class PartInService:
    """What stands in an hour with a loss: the share of the panels and the power limit."""

    panel_share: float
    limit_mw: float
    grid_limit_mw: float | None = None

    @property
    def export_mw(self) -> float:
        return (
            self.limit_mw if self.grid_limit_mw is None else min(self.limit_mw, self.grid_limit_mw)
        )


@dataclass(frozen=True, slots=True)
class PartSlice:
    duration: timedelta
    part: PartInService | None


@dataclass(frozen=True, slots=True)
class GridHour:
    """Delivered (duration, MW) pieces for stop overlays and their four quarter energies."""

    pieces: tuple[tuple[timedelta, float], ...]
    quarters_mwh: tuple[float, ...]
    equipment_split: bool


type HourPart = PartInService | tuple[PartSlice, ...] | GridHour | None


@dataclass(frozen=True, slots=True)
class WholeHour:
    """`uncapped_mw` holds the steps of the base before the cap; empty where the hour has no base
    or no power."""

    power_mw: float | None
    uncapped_mw: tuple[float, ...]

    def left_by(self, part: PartInService, cap_mw: float) -> float | None:
        """The hour keeps its share of the base's own loss: a plant that would have been cut at
        its cap loses less than its panels."""
        if self.power_mw is None:
            return None
        remaining = self._equipment_power(part, cap_mw, self.power_mw)
        grid = part.grid_limit_mw
        if grid is None or grid >= part.limit_mw:
            return remaining
        limited = min(remaining, grid)
        if not self.uncapped_mw:
            return limited
        steps = np.maximum(self.uncapped_mw, 0.0)
        base = float(np.minimum(steps, cap_mw).mean())
        if base < _LEAST_BASE_SHARE * cap_mw:
            return limited
        clipped = float(np.minimum(part.panel_share * steps, grid).mean())
        return min(limited, self.power_mw * (clipped / base))

    def _equipment_power(self, part: PartInService, cap_mw: float, power: float) -> float:
        by_share = min(part.limit_mw, part.panel_share * power)
        if not self.uncapped_mw:
            return by_share
        steps = np.maximum(self.uncapped_mw, 0.0)
        whole = float(np.minimum(steps, cap_mw).mean())
        left = float(np.minimum(part.panel_share * steps, part.limit_mw).mean())
        if whole < _LEAST_BASE_SHARE * cap_mw or left <= part.panel_share * whole:
            return by_share
        if left >= whole:
            return min(part.limit_mw, power)
        return min(part.limit_mw, power * (left / whole))

    def left_by_hour(self, part: HourPart, cap_mw: float) -> float | None:
        """An hour with no loss keeps its figure to the last bit; one split by a loss starting or
        ending within it takes the time-weighted mean of its pieces."""
        if part is None:
            return self.power_mw
        if isinstance(part, PartInService):
            return self.left_by(part, cap_mw)
        if isinstance(part, GridHour):
            return fsum(part.quarters_mwh)
        if self.power_mw is None or not part or all(piece.part is None for piece in part):
            return self.power_mw
        if len(part) == 1:
            only = part[0].part
            return self.power_mw if only is None else self.left_by(only, cap_mw)
        powers = [cast(float, power) for _, power, _ in self.slice_powers(part, cap_mw)]
        if all(value == self.power_mw for value in powers):
            return self.power_mw
        total = fsum(piece.duration.total_seconds() for piece in part)
        weighted = (
            fsum(
                piece.duration.total_seconds() * value
                for piece, value in zip(part, powers, strict=True)
            )
            / total
        )
        return min(cap_mw, max(powers), weighted)

    def slice_powers(
        self, part: HourPart, cap_mw: float
    ) -> tuple[tuple[timedelta, float | None, float], ...]:
        """`(duration, power_mw, limit_mw)` pieces preserving sub-hour edges."""
        if part is None:
            return ((timedelta(hours=1), self.power_mw, cap_mw),)
        if isinstance(part, PartInService):
            return ((timedelta(hours=1), self.left_by(part, cap_mw), part.export_mw),)
        if isinstance(part, GridHour):
            return tuple((duration, power, power) for duration, power in part.pieces)
        if not part:
            return ((timedelta(hours=1), self.power_mw, cap_mw),)
        slices: list[tuple[timedelta, float | None, float]] = []
        for piece in part:
            state = piece.part
            power = self.power_mw if state is None else self.left_by(state, cap_mw)
            limit = cap_mw if state is None else state.export_mw
            slices.append((piece.duration, power, limit))
        return tuple(slices)


def _steps(uncapped: FloatArray) -> tuple[float, ...]:
    # The recent record can lack an hour that the whole one has.
    return tuple(uncapped[np.isfinite(uncapped)].tolist())


@dataclass(frozen=True, slots=True)
class WholePlantDay:
    """A day forecast as if no part were out, with what any loss needs to be laid on it."""

    cap_mw: float
    hours: tuple[WholeHour, ...]

    @classmethod
    def of(cls, day: DayForecast, uncapped_mw: FloatArray | None, cap_mw: float) -> Self:
        steps: Iterable[tuple[float, ...]] = (
            ((),) * len(day.hours) if uncapped_mw is None else map(_steps, uncapped_mw)
        )
        return cls(
            cap_mw,
            tuple(
                WholeHour(hour.power_mw, uncapped if hour.power_mw else ())
                for hour, uncapped in zip(day.hours, steps, strict=True)
            ),
        )

    def left_by(self, parts: Sequence[HourPart]) -> tuple[float | None, ...]:
        """Per hour; one without a loss keeps its figure to the last bit."""
        return tuple(
            hour.left_by_hour(part, self.cap_mw)
            for hour, part in zip(self.hours, parts, strict=True)
        )

    def as_dict(self) -> dict[str, object]:
        return {
            "cap_mw": self.cap_mw,
            "whole_mw": [hour.power_mw for hour in self.hours],
            "uncapped_mw": [list(hour.uncapped_mw) for hour in self.hours],
        }

    @classmethod
    def from_dict(cls, stored: Mapping[str, Any]) -> Self:
        return cls(
            float(stored["cap_mw"]),
            tuple(
                WholeHour(None if power is None else float(power), tuple(map(float, steps)))
                for power, steps in zip(stored["whole_mw"], stored["uncapped_mw"], strict=True)
            ),
        )


def with_part_out(day: DayForecast, whole: WholePlantDay, parts: Sequence[HourPart]) -> DayForecast:
    return replace(
        day,
        hours=tuple(
            replace(hour, power_mw=power)
            for hour, power in zip(day.hours, whole.left_by(parts), strict=True)
        ),
    )
