from pyracast.plants.capacity import Row
from pyracast.plants.forecasting import physical_power_ceiling_mw

# The meter of a standing plant holds a small constant value rather than zero.
STANDING_SHARE_OF_AC_CAPACITY = 0.005
_MW_DECIMALS = 6


def within_standing_power(power_mw: float, installed: Row) -> bool:
    """Whether a reading that stays constant is small enough to mean that the plant stands still."""
    limit = STANDING_SHARE_OF_AC_CAPACITY * physical_power_ceiling_mw(installed)
    return round(power_mw, _MW_DECIMALS) < round(limit, _MW_DECIMALS)
