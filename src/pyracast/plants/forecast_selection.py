from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, tzinfo
from decimal import Decimal
from typing import Any, Literal, get_args

type SelectionMode = Literal["auto", "manual"]
type SelectionRule = Literal["before_deadline", "latest"]
type IntervalKey = tuple[datetime, datetime]
type IntervalEnergies = Mapping[IntervalKey, Decimal]
SELECTION_MODES: tuple[str, ...] = get_args(SelectionMode.__value__)
SELECTION_RULES: tuple[str, ...] = get_args(SelectionRule.__value__)


@dataclass(frozen=True)
class ForecastOption:
    forecast_id: int
    fetched_at: datetime
    day_ahead: bool = False
    intervals: IntervalEnergies | None = None
    slot_at: datetime | None = None
    version_id: int | None = None
    committed_at: datetime | None = None


@dataclass(frozen=True)
class ForecastSelection:
    mode: SelectionMode
    rule: SelectionRule | None
    forecast_id: int | None
    options: tuple[ForecastOption, ...]


def day_total(result: Mapping[str, Any]) -> float | None:
    daylight: dict[str, Any] | None = result.get("daylight")
    summary = daylight if daylight is not None else result
    shown = summary.get("complete") is True or (
        daylight is not None and daylight.get("status") == "polar_night"
    )
    energy = summary.get("energy_mwh")
    return float(energy) if shown and energy is not None else None


def is_day_ahead(slot_at: datetime | None, target_date: date, zone: tzinfo) -> bool:
    if slot_at is None:
        return False
    return slot_at.astimezone(zone).date() >= target_date - timedelta(days=1)


def past_selection(
    options: tuple[ForecastOption, ...], standing: ForecastOption | None
) -> ForecastSelection:
    """Judged by the forecast that stood when the plan was due, never by its result."""
    return ForecastSelection(
        "auto", "before_deadline", standing.forecast_id if standing else None, options
    )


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
    return ForecastSelection(
        "auto", "latest", newest.forecast_id if newest and offered else None, options
    )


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
