from datetime import date, datetime
from decimal import Decimal, localcontext
from typing import Literal, get_args

from pyracast.energy import ENERGY_ROUNDING
from pyracast.epias import TIMEZONE as MARKET_ZONE
from pyracast.irradiance import local_day_bounds
from pyracast.plants.models import Plant, PlantConfiguration
from pyracast.plants.plan_source import OfficialPlanRead, compatible_plan_hours_by_day

type ComparisonSide = Literal["forecast", "plan"]
type PlanComparisonState = Literal["none", "paired", "missing", "late"]
COMPARISON_SIDES: tuple[str, ...] = get_args(ComparisonSide.__value__)
PLAN_COMPARISON_STATES: tuple[str, ...] = get_args(PlanComparisonState.__value__)


_LARGE_DECIMAL = Decimal("1e15")


def rounded_decimal(value: Decimal, *, quantum: Decimal) -> Decimal:
    if not value.is_finite() or abs(value) >= _LARGE_DECIMAL:
        return value
    exponent = quantum.as_tuple().exponent
    places = -exponent if isinstance(exponent, int) and exponent < 0 else 0
    with localcontext() as context:
        context.prec = max(context.prec, 20 + places)
        rounded = value.quantize(quantum, rounding=ENERGY_ROUNDING)
    return rounded if rounded else Decimal(0).quantize(quantum)


def lower_error_hour(
    forecast_error_mwh: Decimal | None,
    plan_error_mwh: Decimal | None,
    *,
    quantum: Decimal,
) -> ComparisonSide | None:
    if forecast_error_mwh is None or plan_error_mwh is None:
        return None
    shown_forecast = abs(rounded_decimal(forecast_error_mwh, quantum=quantum))
    shown_plan = abs(rounded_decimal(plan_error_mwh, quantum=quantum))
    if shown_forecast < shown_plan:
        return "forecast"
    if shown_plan < shown_forecast:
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
