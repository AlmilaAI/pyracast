from dataclasses import dataclass
from datetime import datetime
from math import isfinite


@dataclass(frozen=True, slots=True)
class ProviderReading:
    start: datetime
    end: datetime
    energy_mwh: float


def decode_provider_reading(value: object) -> ProviderReading | None:
    if not isinstance(value, dict):
        return None
    total = value.get("total_mwh")
    if total is None or value.get("reported") is False:
        return None
    try:
        start = datetime.fromisoformat(value["period_start"])
        end = datetime.fromisoformat(value["period_end"])
        energy = float(total)
    except KeyError, OverflowError, TypeError, ValueError:
        return None
    if not isfinite(energy) or energy < 0:
        return None
    return ProviderReading(start, end, energy)
