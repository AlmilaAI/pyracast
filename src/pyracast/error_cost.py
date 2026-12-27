from dataclasses import dataclass
from decimal import Decimal
from enum import StrEnum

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
    ceiling: Decimal
    ceiling_factor: Decimal


@dataclass(frozen=True)
class ImbalanceTerms:
    shortage_markup: Decimal
    surplus_discount: Decimal
    steps: PriceSteps | None


@dataclass(frozen=True)
class DeviationTerms:
    tolerance: Decimal
    coefficient: Decimal
    price_floor: Decimal


def shortage_price(prices: HourPrices, terms: ImbalanceTerms) -> Decimal:
    base, steps = prices.higher, terms.steps
    if steps and base >= steps.ceiling:
        base = steps.ceiling * steps.ceiling_factor
    elif steps:
        base = max(base, steps.low_threshold)
    return base * (ONE + terms.shortage_markup)


def surplus_price(prices: HourPrices, terms: ImbalanceTerms) -> Decimal:
    if terms.steps and prices.lower < terms.steps.low_threshold:
        return -terms.steps.low_charge * (ONE + terms.surplus_discount)
    return prices.lower * (ONE - terms.surplus_discount)


def imbalance_amount(quantity: Decimal, prices: HourPrices, terms: ImbalanceTerms) -> Decimal:
    price = shortage_price(prices, terms) if quantity < 0 else surplus_price(prices, terms)
    return quantity * price


def imbalance_cost(
    output: Decimal, reference: Decimal, prices: HourPrices, terms: ImbalanceTerms
) -> Decimal:
    """Cost in TL of settling (output - reference) as imbalance instead of at day-ahead price."""
    quantity = output - reference
    return quantity * prices.day_ahead - imbalance_amount(quantity, prices, terms)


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
