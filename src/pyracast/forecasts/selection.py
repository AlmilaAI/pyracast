from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import date, datetime, time, tzinfo
from typing import Any, Literal, get_args

type Day = Literal["past", "today", "future"]
type SelectionMode = Literal["auto", "best", "manual"]
type RequestedMode = Literal["auto", "best"]
type SelectionRule = Literal["closest_to_production", "latest"]
SELECTION_MODES: tuple[str, ...] = get_args(SelectionMode.__value__)
SELECTION_RULES: tuple[str, ...] = get_args(SelectionRule.__value__)
REQUESTED_MODES: tuple[str, ...] = get_args(RequestedMode.__value__)
# Distances to production are compared to the watt-hour, so float noise never decides a tie.
DISTANCE_DECIMALS = 6


@dataclass(frozen=True)
class ForecastOption:
    forecast_id: int
    fetched_at: datetime
    day_ahead: bool = False
    total_mwh: float | None = None
    slot_at: datetime | None = None
    version_id: int | None = None
    committed_at: datetime | None = None

    @property
    def energy_mwh(self) -> float | None:
        return self.total_mwh


@dataclass(frozen=True)
class ForecastSelection:
    mode: SelectionMode
    rule: SelectionRule | None
    forecast_id: int | None
    options: tuple[ForecastOption, ...]


def day_of(target_date: date, today: date) -> Day:
    if target_date < today:
        return "past"
    return "today" if target_date == today else "future"


def day_total(result: Mapping[str, Any]) -> float | None:
    daylight: dict[str, Any] | None = result.get("daylight")
    summary = daylight if daylight is not None else result
    shown = summary.get("complete") is True or (
        daylight is not None and daylight.get("status") == "polar_night"
    )
    energy = summary.get("energy_mwh")
    return float(energy) if shown and energy is not None else None


def is_day_ahead(fetched_at: datetime, previous_sunrise: datetime, *, by_approval: bool) -> bool:
    return not by_approval and fetched_at >= previous_sunrise


def automatic_selection(
    options: tuple[ForecastOption, ...], production_mwh: float | None
) -> ForecastSelection:
    eligible = tuple(option for option in options if option.day_ahead)
    rule, closest = _closest(eligible, production_mwh)
    return _selection("auto", options, rule, closest or _newest(eligible) or _newest(options))


def best_selection(
    options: tuple[ForecastOption, ...], production_mwh: float | None
) -> ForecastSelection:
    """A past day's best forecast: every saved option competes; `options` come newest first."""
    rule, closest = _closest(options, production_mwh)
    return _selection("best", options, rule, closest or _newest(options))


def live_selection(
    options: tuple[ForecastOption, ...], suppliers: Iterable[ForecastOption]
) -> ForecastSelection:
    """Today and later days name the newest fetch that supplied the shown figures, when the day
    offers it."""
    newest = max(
        suppliers, key=lambda option: (option.fetched_at, option.forecast_id), default=None
    )
    offered = newest is not None and any(
        option.forecast_id == newest.forecast_id for option in options
    )
    return _selection("auto", options, "latest", newest if offered else None)


def manual_selection(
    options: tuple[ForecastOption, ...], forecast_id: int
) -> ForecastSelection | None:
    if all(option.forecast_id != forecast_id for option in options):
        return None
    return ForecastSelection("manual", None, forecast_id, options)


def update_time(option: ForecastOption, zone: tzinfo) -> time | None:
    if not option.day_ahead or option.slot_at is None:
        return None
    return option.slot_at.astimezone(zone).time().replace(second=0, microsecond=0, fold=0)


def update_times(options: Iterable[ForecastOption], zone: tzinfo) -> tuple[time, ...]:
    clocks = {clock for option in options if (clock := update_time(option, zone)) is not None}
    return tuple(sorted(clocks, reverse=True))


def timed_selection(
    options: tuple[ForecastOption, ...], at: time, zone: tzinfo
) -> ForecastSelection:
    forecast_id = next(
        (option.forecast_id for option in options if update_time(option, zone) == at), None
    )
    return ForecastSelection("manual", None, forecast_id, options)


def _closest(
    options: tuple[ForecastOption, ...], production_mwh: float | None
) -> tuple[SelectionRule, ForecastOption | None]:
    if production_mwh is None:
        return "latest", None
    distances = [
        (round(abs(option.total_mwh - production_mwh), DISTANCE_DECIMALS), option)
        for option in options
        if option.total_mwh is not None
    ]
    rule: SelectionRule = "closest_to_production" if len(distances) > 1 else "latest"
    # The newest forecast wins if the distances tie.
    closest = min(distances, key=lambda pair: pair[0], default=None)
    return rule, closest[1] if closest is not None else None


def _newest(options: tuple[ForecastOption, ...]) -> ForecastOption | None:
    return options[0] if options else None


def _selection(
    mode: SelectionMode,
    options: tuple[ForecastOption, ...],
    rule: SelectionRule,
    shown: ForecastOption | None,
) -> ForecastSelection:
    return ForecastSelection(mode, rule, shown.forecast_id if shown else None, options)
