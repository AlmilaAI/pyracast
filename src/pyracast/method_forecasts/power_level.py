from dataclasses import dataclass
from statistics import fmean

# Above it a power, direction, unit or meter point on record is probably wrong. Sound plants reach
# 1.13 in autumn and winter.
WARNED_LEVEL = 1.20


@dataclass(frozen=True)
class StoredLevel:
    """The mean of the weather models' levels that a calculated day stored."""

    mean: float
    # Whether the calculation saw stations or panels out of service; None where it did not say.
    equipment_out: bool | None


def stored_level(diagnostics: object) -> StoredLevel | None:
    stored = diagnostics if isinstance(diagnostics, dict) else {}
    method = stored.get("method")
    levels = method.get("levels") if isinstance(method, dict) else None
    if not isinstance(levels, dict) or not levels:
        return None
    return StoredLevel(fmean(levels.values()), stored.get("equipment_out"))


def warned_level(diagnostics: object) -> StoredLevel | None:
    level = stored_level(diagnostics)
    if level is None or level.equipment_out is None or level.mean <= WARNED_LEVEL:
        return None
    return level
