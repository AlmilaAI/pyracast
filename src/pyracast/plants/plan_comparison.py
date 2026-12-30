from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime, time
from decimal import Decimal, localcontext
from typing import Literal, get_args
from zoneinfo import ZoneInfo

from pyracast.energy import ENERGY_ROUNDING
from pyracast.epias import TIMEZONE as MARKET_ZONE
from pyracast.local_time import local_day_bounds
from pyracast.plants.forecast_selection import (
    ForecastOption,
    IntervalEnergies,
    IntervalKey,
    update_time,
)
from pyracast.plants.models import Plant, PlantConfiguration
from pyracast.plants.plan_source import OfficialPlanRead, compatible_plan_hours_by_day

type ComparisonSide = Literal["forecast", "plan"]
type PlanComparisonState = Literal["none", "paired", "missing"]
type PlanMatchKind = Literal["compared", "other"]
COMPARISON_SIDES: tuple[str, ...] = get_args(ComparisonSide.__value__)
PLAN_COMPARISON_STATES: tuple[str, ...] = get_args(PlanComparisonState.__value__)
PLAN_MATCH_KINDS: tuple[str, ...] = get_args(PlanMatchKind.__value__)
# What a forecast is called: by the market decision it stood for, or by how it was made.
type ForecastName = Literal["sale", "plan", "intraday", "model", "forecast"]
FORECAST_NAMES: tuple[str, ...] = get_args(ForecastName.__value__)
# What the second column holds: the plan as filed, or our own forecast that stood when it was due.
type Beside = Literal["plan", "plan_forecast"]
BESIDE: tuple[str, ...] = get_args(Beside.__value__)

MIN_POSITIVE_PLAN_HOURS = 4
MAX_PLAN_DECIMALS = 3
SHARE_QUANTUM = Decimal("0.001")
_LARGE_DECIMAL = Decimal("1e15")


@dataclass(frozen=True, slots=True)
class PlanForecastMatch:
    kind: PlanMatchKind
    forecast_time: str | None = None


def error_share(
    error_total: Decimal | None, actual_total: Decimal, *, floor: Decimal
) -> Decimal | None:
    if error_total is None or actual_total <= floor:
        return None
    return error_total / actual_total


def _decimal_places(value: Decimal) -> int:
    exponent = value.normalize().as_tuple().exponent
    if not isinstance(exponent, int) or exponent >= 0:
        return 0
    return min(-exponent, MAX_PLAN_DECIMALS)


def _plan_equals_forecast(
    plan: IntervalEnergies,
    forecast: Mapping[IntervalKey, Decimal | None],
    *,
    quantum: Decimal,
) -> bool:
    return all(
        (energy := forecast.get(key)) is not None
        and rounded_decimal(energy, quantum=quantum) == planned
        for key, planned in plan.items()
    )


def _made_at(option: ForecastOption, zone: ZoneInfo) -> time | None:
    """An updated forecast bears the clock of its update, as the mail that carried it did."""
    if option.version_id is None or option.committed_at is None:
        return update_time(option, zone)
    return option.committed_at.astimezone(zone).time().replace(second=0, microsecond=0, fold=0)


def shows_a_copy(positive_plan_hours: int) -> bool:
    """Fewer hours cannot tell a copied plan from one that happens to agree."""
    return positive_plan_hours >= MIN_POSITIVE_PLAN_HOURS


def match_plan_to_forecast(
    compared_plan: IntervalEnergies,
    compared_forecast: Mapping[IntervalKey, Decimal | None],
    newest_first: Sequence[ForecastOption],
    zone: ZoneInfo,
) -> PlanForecastMatch | None:
    if not shows_a_copy(sum(planned > 0 for planned in compared_plan.values())):
        return None
    quantum = Decimal(1).scaleb(-max(_decimal_places(value) for value in compared_plan.values()))
    if _plan_equals_forecast(compared_plan, compared_forecast, quantum=quantum):
        return PlanForecastMatch("compared")
    # The plant copied the forecast that first said these figures, not an update that kept them.
    clocks: list[time] = []
    equal_before: dict[int, bool] = {}
    for option in reversed(newest_first):
        equal = option.intervals is not None and _plan_equals_forecast(
            compared_plan, option.intervals, quantum=quantum
        )
        clock = _made_at(option, zone)
        if equal and clock is not None and not equal_before.get(option.forecast_id, False):
            clocks.append(clock)
        equal_before[option.forecast_id] = equal
    if not clocks:
        return None
    return PlanForecastMatch("other", max(clocks).isoformat(timespec="minutes"))


def rounded_decimal(value: Decimal, *, quantum: Decimal) -> Decimal:
    if not value.is_finite() or abs(value) >= _LARGE_DECIMAL:
        return value
    exponent = quantum.as_tuple().exponent
    places = -exponent if isinstance(exponent, int) and exponent < 0 else 0
    with localcontext() as context:
        context.prec = max(context.prec, 20 + places)
        rounded = value.quantize(quantum, rounding=ENERGY_ROUNDING)
    return rounded if rounded else Decimal(0).quantize(quantum)


def shown_difference(*, actual: Decimal, expected: Decimal, quantum: Decimal) -> Decimal:
    """The difference of the two rounded figures, so that a row adds up as it is read."""
    return rounded_decimal(actual, quantum=quantum) - rounded_decimal(expected, quantum=quantum)


def lower_error_hour(
    forecast_error_mwh: Decimal | None, plan_error_mwh: Decimal | None
) -> ComparisonSide | None:
    if forecast_error_mwh is None or plan_error_mwh is None:
        return None
    if abs(forecast_error_mwh) < abs(plan_error_mwh):
        return "forecast"
    if abs(plan_error_mwh) < abs(forecast_error_mwh):
        return "plan"
    return None


def lower_error_summary(
    forecast_total_mwh: Decimal | None,
    forecast_average_mwh: Decimal | None,
    plan_total_mwh: Decimal | None,
    plan_average_mwh: Decimal | None,
    *,
    quantum: Decimal,
) -> ComparisonSide | None:
    if (
        forecast_total_mwh is None
        or forecast_average_mwh is None
        or plan_total_mwh is None
        or plan_average_mwh is None
    ):
        return None
    forecast_pair = (
        rounded_decimal(forecast_total_mwh, quantum=quantum),
        rounded_decimal(forecast_average_mwh, quantum=quantum),
    )
    plan_pair = (
        rounded_decimal(plan_total_mwh, quantum=quantum),
        rounded_decimal(plan_average_mwh, quantum=quantum),
    )
    if forecast_pair < plan_pair:
        return "forecast"
    if plan_pair < forecast_pair:
        return "plan"
    return None


def load_official_plan_hours(
    plant: Plant,
    first: date,
    last: date,
    now: datetime,
    *,
    official_read: OfficialPlanRead | None,
    zone_name: str,
    configuration: PlantConfiguration | None = None,
) -> dict[date, dict[tuple[datetime, datetime], Decimal]]:
    if official_read is None or zone_name != MARKET_ZONE.key:
        return {}
    start, _ = local_day_bounds(first, MARKET_ZONE.key)
    _, end = local_day_bounds(last, MARKET_ZONE.key)
    raw = official_read.hours(plant, start, end, known_by=now)
    if not raw:
        return {}
    return compatible_plan_hours_by_day(
        plant, raw, zone_name=zone_name, configuration=configuration
    )
