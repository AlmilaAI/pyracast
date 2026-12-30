from math import isclose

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


def produced(mean_power_mw: float, installed: Row | None) -> bool:
    """Whether the mean power of a whole plant hour shows production rather than a standstill."""
    if installed is None:
        return mean_power_mw > 0
    limit = PRODUCING_SHARE_OF_AC_CAPACITY * rated_power_mw(installed)
    return mean_power_mw > limit and not isclose(mean_power_mw, limit)
