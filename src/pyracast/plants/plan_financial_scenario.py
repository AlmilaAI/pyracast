from collections.abc import Iterable
from dataclasses import dataclass
from decimal import Decimal, localcontext
from math import isfinite
from typing import Literal, TypedDict

type ScenarioReason = Literal[
    "no_matched_hours", "missing_costs", "mixed_currencies", "unsupported_basis", "out_of_range"
]
type HourCosts = tuple[Decimal, Decimal, Decimal]

# A year's hourly sums span the finite float energy range and the six-place decimal rates.
_COST_PRECISION = 660


@dataclass(frozen=True, slots=True)
class PlanScenarioHour:
    actual_mwh: Decimal
    plan_mwh: Decimal
    forecast_mwh: Decimal
    shortfall_cost_per_mwh: Decimal | None
    surplus_cost_per_mwh: Decimal | None
    currency: str | None


class PlanFinancialScenario(TypedDict):
    status: Literal["available", "unavailable"]
    reason: ScenarioReason | None
    currency: str | None
    matched_hours: int
    priced_hours: int
    plan_cost: Decimal | None
    pyracast_cost: Decimal | None
    savings: Decimal | None


def _hour_costs(hour: PlanScenarioHour) -> HourCosts | None:
    if (
        hour.currency is None
        or hour.shortfall_cost_per_mwh is None
        or hour.surplus_cost_per_mwh is None
    ):
        return None
    plan_deviation = hour.plan_mwh - hour.actual_mwh
    forecast_deviation = hour.forecast_mwh - hour.actual_mwh
    plan_rate = hour.shortfall_cost_per_mwh if plan_deviation > 0 else -hour.surplus_cost_per_mwh
    forecast_rate = (
        hour.shortfall_cost_per_mwh if forecast_deviation > 0 else -hour.surplus_cost_per_mwh
    )
    plan_cost = plan_deviation * plan_rate
    pyracast_cost = forecast_deviation * forecast_rate
    savings = (
        (hour.plan_mwh - hour.forecast_mwh) * plan_rate
        if plan_rate == forecast_rate
        else plan_cost - pyracast_cost
    )
    return plan_cost, pyracast_cost, savings


def _can_display(costs: HourCosts) -> bool:
    return all(isfinite(float(amount)) for amount in costs)


def scenario_hour_cost(hour: PlanScenarioHour) -> HourCosts | None:
    with localcontext(prec=_COST_PRECISION):
        costs = _hour_costs(hour)
    return costs if costs is not None and _can_display(costs) else None


def plan_financial_scenario(
    hours: Iterable[PlanScenarioHour], *, supported_basis: bool = True
) -> PlanFinancialScenario:
    zero = Decimal(0)
    matched_hours = priced_hours = 0
    currencies: set[str] = set()
    plan_cost = pyracast_cost = savings = zero
    has_unrepresentable_hour = False
    with localcontext(prec=_COST_PRECISION):
        for hour in hours:
            matched_hours += 1
            hour_costs = _hour_costs(hour) if supported_basis else None
            if hour_costs is None or hour.currency is None:
                continue
            priced_hours += 1
            currencies.add(hour.currency)
            if not _can_display(hour_costs):
                has_unrepresentable_hour = True
                continue
            plan_cost += hour_costs[0]
            pyracast_cost += hour_costs[1]
            savings += hour_costs[2]
    reason: ScenarioReason | None = None
    if not matched_hours:
        reason = "no_matched_hours"
    elif not supported_basis:
        reason = "unsupported_basis"
    elif priced_hours != matched_hours:
        reason = "missing_costs"
    elif len(currencies) != 1:
        reason = "mixed_currencies"
    elif has_unrepresentable_hour or not _can_display((plan_cost, pyracast_cost, savings)):
        reason = "out_of_range"
    return {
        "status": "available" if reason is None else "unavailable",
        "reason": reason,
        "currency": next(iter(currencies)) if reason is None else None,
        "matched_hours": matched_hours,
        "priced_hours": priced_hours,
        "plan_cost": plan_cost if reason is None else None,
        "pyracast_cost": pyracast_cost if reason is None else None,
        "savings": savings if reason is None else None,
    }
