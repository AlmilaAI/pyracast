"""What a loss of stations or panels leaves of an hour forecast for the whole plant."""

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from typing import Any, Self

import numpy as np

from pyracast.forecast_method.contract import DayForecast, FloatArray

# Below it the base is dawn and dusk noise and no divisor.
_LEAST_BASE_SHARE = 0.01


@dataclass(frozen=True, slots=True)
class PartInService:
    """What stands in an hour with a loss: the share of the panels and the power limit."""

    panel_share: float
    limit_mw: float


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
        by_share = min(part.limit_mw, part.panel_share * self.power_mw)
        if not self.uncapped_mw:
            return by_share
        steps = np.maximum(self.uncapped_mw, 0.0)
        whole = float(np.minimum(steps, cap_mw).mean())
        left = float(np.minimum(part.panel_share * steps, part.limit_mw).mean())
        if whole < _LEAST_BASE_SHARE * cap_mw or left <= part.panel_share * whole:
            return by_share
        return min(part.limit_mw, self.power_mw * (left / whole))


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

    def left_by(self, parts: Sequence[PartInService | None]) -> tuple[float | None, ...]:
        """Per hour; one without a loss keeps its figure to the last bit."""
        return tuple(
            hour.power_mw if part is None else hour.left_by(part, self.cap_mw)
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


def with_part_out(
    day: DayForecast, whole: WholePlantDay, parts: Sequence[PartInService | None]
) -> DayForecast:
    return replace(
        day,
        hours=tuple(
            replace(hour, power_mw=power)
            for hour, power in zip(day.hours, whole.left_by(parts), strict=True)
        ),
    )
