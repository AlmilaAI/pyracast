from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta, tzinfo
from decimal import ROUND_HALF_UP, Decimal, localcontext
from typing import Any, Literal, get_args

type Day = Literal["past", "today", "future"]
type SelectionMode = Literal["auto", "best", "manual"]
type RequestedMode = Literal["auto", "best"]
type SelectionRule = Literal["closest_to_production", "latest"]
type IntervalKey = tuple[datetime, datetime]
type IntervalEnergies = Mapping[IntervalKey, Decimal]
SELECTION_MODES: tuple[str, ...] = get_args(SelectionMode.__value__)
SELECTION_RULES: tuple[str, ...] = get_args(SelectionRule.__value__)
REQUESTED_MODES: tuple[str, ...] = get_args(RequestedMode.__value__)
# Distances to production are compared to the watt-hour, so float noise never decides a tie.
DISTANCE_DECIMALS = 6
DISTANCE_QUANTUM = Decimal(10) ** -DISTANCE_DECIMALS
_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
_MICROSECOND = timedelta(microseconds=1)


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
    options: tuple[ForecastOption, ...],
    scored_actuals: IntervalEnergies | None,
    *,
    allow_non_day_ahead_fallback: bool = True,
) -> ForecastSelection:
    eligible = tuple(option for option in options if option.day_ahead)
    if not eligible:
        shown = _newest(options) if allow_non_day_ahead_fallback else None
        return _selection("auto", options, "latest", shown)
    if not scored_actuals:
        return _selection("auto", options, "latest", _newest(eligible))
    rule, closest = _closest(eligible, scored_actuals)
    return _selection("auto", options, rule, closest)


def best_selection(
    options: tuple[ForecastOption, ...], scored_actuals: IntervalEnergies | None
) -> ForecastSelection:
    """A past day's best forecast: every saved option competes; ties break to newest."""
    if not scored_actuals:
        return _selection("best", options, "latest", _newest(options))
    rule, closest = _closest(options, scored_actuals)
    return _selection("best", options, rule, closest)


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


def _instant_us(value: datetime) -> int:
    return (value.astimezone(UTC) - _EPOCH) // _MICROSECOND


def _recency_desc_key(option: ForecastOption) -> tuple[int, int, int]:
    return (
        -_instant_us(option.slot_at or option.fetched_at),
        -_instant_us(option.fetched_at),
        -option.forecast_id,
    )


def _complete_interval_error(
    intervals: IntervalEnergies, scored_actuals: IntervalEnergies
) -> Decimal | None:
    total = Decimal(0)
    for key, actual in scored_actuals.items():
        value = intervals.get(key)
        if value is None or not value.is_finite() or value < 0:
            return None
        total += abs(value - actual)
    with localcontext() as ctx:
        ctx.prec = max(ctx.prec, total.adjusted() + 10)
        return total.quantize(DISTANCE_QUANTUM, rounding=ROUND_HALF_UP)


def _closest(
    options: tuple[ForecastOption, ...], scored_actuals: IntervalEnergies
) -> tuple[SelectionRule, ForecastOption | None]:
    distances: list[tuple[Decimal, ForecastOption]] = []
    for option in options:
        if option.intervals is None:
            continue
        distance = _complete_interval_error(option.intervals, scored_actuals)
        if distance is not None:
            distances.append((distance, option))
    rule: SelectionRule = "closest_to_production" if len(distances) > 1 else "latest"
    # The newest forecast wins if the watt-hour distances tie.
    closest = min(
        distances,
        key=lambda pair: (pair[0], *_recency_desc_key(pair[1])),
        default=None,
    )
    return rule, closest[1] if closest is not None else None


def _newest(options: tuple[ForecastOption, ...]) -> ForecastOption | None:
    return min(options, key=_recency_desc_key, default=None)


def _selection(
    mode: SelectionMode,
    options: tuple[ForecastOption, ...],
    rule: SelectionRule,
    shown: ForecastOption | None,
) -> ForecastSelection:
    return ForecastSelection(mode, rule, shown.forecast_id if shown else None, options)
