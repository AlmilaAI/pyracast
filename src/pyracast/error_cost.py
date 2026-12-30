from dataclasses import dataclass
from decimal import Decimal
from enum import StrEnum
from typing import Literal

ZERO, ONE = Decimal(0), Decimal(1)


class Direction(StrEnum):
    """State of the whole system in the hour, as the operator publishes it."""

    SHORT = "short"
    SURPLUS = "surplus"
    BALANCED = "balanced"


@dataclass(frozen=True)
class HourPrices:
    day_ahead: Decimal
    balancing: Decimal
    direction: Direction

    @property
    def higher(self) -> Decimal:
        return max(self.day_ahead, self.balancing)

    @property
    def lower(self) -> Decimal:
        return min(self.day_ahead, self.balancing)


@dataclass(frozen=True)
class PriceSteps:
    """The low-price and ceiling steps of DUY 110(1)-(2)."""

    low_threshold: Decimal
    low_charge: Decimal
    ceiling_factor: Decimal


@dataclass(frozen=True)
class PriceLimits:
    floor: Decimal
    day_ahead: Decimal
    balancing: Decimal

    def accepts(self, prices: HourPrices) -> bool:
        if not self.floor <= prices.day_ahead <= self.day_ahead:
            return False
        # DUY 109(1)(c) derives SMF from final PTF in a balanced system.
        return self.floor <= prices.balancing <= self.balancing or (
            prices.direction == Direction.BALANCED and prices.balancing == prices.day_ahead
        )


type PriceProblem = Literal["price_out_of_range", "ambiguous_ceiling"]


@dataclass(frozen=True)
class ImbalanceTerms:
    shortage_markup: Decimal
    surplus_discount: Decimal
    steps: PriceSteps | None
    limits: PriceLimits


@dataclass(frozen=True)
class DeviationTerms:
    tolerance: Decimal
    coefficient: Decimal
    price_floor: Decimal


def shortage_price(prices: HourPrices, terms: ImbalanceTerms) -> Decimal | PriceProblem:
    base, steps = prices.higher, terms.steps
    limits = terms.limits
    if steps and base in (limits.day_ahead, limits.balancing):
        if limits.day_ahead != limits.balancing:
            return "ambiguous_ceiling"
        base *= steps.ceiling_factor
    elif steps:
        base = max(base, steps.low_threshold)
    return base * (ONE + terms.shortage_markup)


def surplus_price(prices: HourPrices, terms: ImbalanceTerms) -> Decimal:
    if terms.steps and prices.lower < terms.steps.low_threshold:
        return -terms.steps.low_charge * (ONE + terms.surplus_discount)
    return prices.lower * (ONE - terms.surplus_discount)


def imbalance_amount(
    quantity: Decimal, prices: HourPrices, terms: ImbalanceTerms
) -> Decimal | PriceProblem:
    if not terms.limits.accepts(prices):
        return "price_out_of_range"
    price = shortage_price(prices, terms) if quantity < 0 else surplus_price(prices, terms)
    return quantity * price if isinstance(price, Decimal) else price


def imbalance_cost(
    output: Decimal, reference: Decimal, prices: HourPrices, terms: ImbalanceTerms
) -> Decimal | PriceProblem:
    """Cost in TL of settling (output - reference) as imbalance instead of at day-ahead price."""
    quantity = output - reference
    amount = imbalance_amount(quantity, prices, terms)
    return quantity * prices.day_ahead - amount if isinstance(amount, Decimal) else amount


def deviation_beyond_tolerance(metered: Decimal, expected: Decimal, tolerance: Decimal) -> Decimal:
    return max(abs(metered - expected) - tolerance * expected, ZERO)


def deviation_amount(
    metered: Decimal, expected: Decimal, prices: HourPrices, terms: DeviationTerms
) -> Decimal:
    beyond = deviation_beyond_tolerance(metered, expected, terms.tolerance)
    return -beyond * max(terms.price_floor, prices.higher) * terms.coefficient


def deviation_cost(
    output: Decimal, reference: Decimal, prices: HourPrices, terms: DeviationTerms
) -> Decimal:
    """KÜPST deviation charge in TL (positive is a cost)."""
    return -deviation_amount(output, reference, prices, terms)
