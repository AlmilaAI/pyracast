from dataclasses import dataclass
from datetime import datetime
from itertools import pairwise

from pyracast.plants.numerics import PowerInterval


@dataclass(frozen=True)
class OperatingLimit:
    start: datetime
    end: datetime | None
    stopped: bool


def affected_power(
    intervals: tuple[PowerInterval, ...],
    limits: tuple[OperatingLimit, ...],
    *,
    normal_limit_mw: float | None,
    factor: float,
) -> tuple[PowerInterval, ...]:
    """A stopped hour gives nothing and an hour of unknown effect has no value."""
    result = []
    for interval in intervals:
        boundaries = {interval.start, interval.end}
        for limit in limits:
            for boundary in (limit.start, limit.end):
                if boundary is not None and interval.start < boundary < interval.end:
                    boundaries.add(boundary)
        for start, end in pairwise(sorted(boundaries)):
            active = next(
                (
                    limit
                    for limit in limits
                    if limit.start < end and (limit.end is None or limit.end > start)
                ),
                None,
            )
            power = interval.power_mw
            if active is not None:
                power = 0.0 if active.stopped else None
            if power is not None:
                power *= factor
                if normal_limit_mw is not None:
                    power = min(power, normal_limit_mw)
            result.append(PowerInterval(start, end, power))
    return tuple(result)
