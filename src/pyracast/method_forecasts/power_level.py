from statistics import fmean

# Above it a power, direction, unit or meter point on record is probably wrong. Sound plants reach
# 1.13 in autumn and winter.
WARNED_LEVEL = 1.20


def mean_level(diagnostics: object) -> float | None:
    """The mean of the weather models' levels that a calculated day stored."""
    method = diagnostics.get("method") if isinstance(diagnostics, dict) else None
    levels = method.get("levels") if isinstance(method, dict) else None
    return fmean(levels.values()) if isinstance(levels, dict) and levels else None


def warned_level(diagnostics: object) -> float | None:
    level = mean_level(diagnostics)
    return level if level is not None and level > WARNED_LEVEL else None
