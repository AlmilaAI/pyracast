from bisect import bisect_right
from dataclasses import dataclass
from datetime import datetime
from math import isclose
from operator import itemgetter

from pyracast.plants.capacity import Row
from pyracast.plants.forecasting import physical_power_ceiling_mw

# The meter of a standing plant holds a small constant value rather than zero.
STANDING_SHARE_OF_AC_CAPACITY = 0.005
PRODUCING_SHARE_OF_AC_CAPACITY = 0.02


def within_standing_power(power_mw: float, installed: Row) -> bool:
    """Whether a reading that stays constant is small enough to mean that the plant stands still."""
    limit = STANDING_SHARE_OF_AC_CAPACITY * physical_power_ceiling_mw(installed)
    return power_mw < limit and not isclose(power_mw, limit)


def rated_power_mw(installed: Row) -> float:
    """The power a standstill is measured against."""
    ac_capacity = installed.inverter_capacity_mw
    # Panels exceed the inverters they feed, so an unknown AC capacity asks for more production.
    return installed.dc_capacity_mw if ac_capacity is None else ac_capacity


def producing_limit_mw(installed: Row, share_in_service: float) -> float:
    """Our rule: 2 % of the power in service, so that the running rest of a plant is no stop, but
    never less than the meter of a standing plant can hold."""
    share = max(PRODUCING_SHARE_OF_AC_CAPACITY * share_in_service, STANDING_SHARE_OF_AC_CAPACITY)
    return share * rated_power_mw(installed)


@dataclass(frozen=True, slots=True)
class ProducingLine:
    """The mean power in MW above which a plant hour shows production rather than a standstill,
    from each moment, in time order, at which the power in service changed."""

    steps: tuple[tuple[datetime, float], ...]

    def produced(self, mean_power_mw: float, hour: datetime) -> bool:
        index = bisect_right(self.steps, hour, key=itemgetter(0))
        if index == 0:
            return mean_power_mw > 0
        limit = self.steps[index - 1][1]
        return mean_power_mw > limit and not isclose(mean_power_mw, limit)
