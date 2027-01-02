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
        # DUY 109(1)(c) as changed by RG 31.12.2026-33477 (5. mükerrer):
        # a balanced system takes the lower of PTF and this ceiling, so none exceeds it.
        return (
            self.floor <= prices.day_ahead <= self.day_ahead
            and self.floor <= prices.balancing <= self.balancing
        )


type PriceProblem = Literal["price_out_of_range"]


@dataclass(frozen=True)
class ImbalanceTerms:
    shortage_markup: Decimal
    surplus_discount: Decimal
    steps: PriceSteps | None
    limits: PriceLimits
    provisional: bool = False
    """The register has not confirmed the formula for the day."""


@dataclass(frozen=True)
class DeviationTerms:
    tolerance: Decimal
    coefficient: Decimal
    price_floor: Decimal


def shortage_price(prices: HourPrices, terms: ImbalanceTerms) -> Decimal:
    base, steps = prices.higher, terms.steps
    if steps and base == terms.limits.day_ahead:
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
    return quantity * price


def imbalance_open(quantity: Decimal, prices: HourPrices, terms: ImbalanceTerms) -> bool:
    """Whether the official texts leave open what this imbalance costs."""
    steps, limits = terms.steps, terms.limits
    if not terms.provisional or not quantity or not limits.accepts(prices):
        return False
    if steps is None:
        return True
    if quantity > 0:
        return prices.lower < steps.low_threshold
    # The last case: which of the two ceilings the step means is not said.
    return (
        prices.higher < steps.low_threshold
        or prices.day_ahead == limits.day_ahead
        or prices.day_ahead <= prices.balancing == limits.balancing
    )


def imbalance_cost(
    output: Decimal, reference: Decimal, prices: HourPrices, terms: ImbalanceTerms
) -> Decimal | PriceProblem:
    """Cost in TL of settling (output - reference) as imbalance instead of at day-ahead price."""
    # Business rule: priced hour by hour, never from sums or averages of a day or month. A shortage
    # and a surplus in different hours do not cancel out; each costs at its own hour's prices.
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


class NoSupportPrice(StrEnum):
    # The plant earns the market price that day, or has no licence.
    NOT_SUPPORTED = "not_supported"
    # A licensed plant whose pay is not known, which is not the market price.
    PAY_NOT_KNOWN = "pay_not_known"
    NOT_ENTERED = "not_entered"
    RATE_NOT_THERE = "rate_not_there"


@dataclass(frozen=True, slots=True)
class SupportTerms:
    threshold: Decimal
    solar_j: Decimal
    limits: PriceLimits


def support_loss(
    output: Decimal,
    reference: Decimal,
    prices: HourPrices,
    support_price: Decimal | None,
    threshold: Decimal,
    solar_j: Decimal,
) -> tuple[Decimal, Decimal | None]:
    # YEK 23(6), without instructions. Without K only the potential excess is known.
    qualifies = (
        prices.direction == Direction.SURPLUS
        and prices.lower < threshold
        and (support_price is None or prices.day_ahead < support_price)
    )
    excess = max(ZERO, output - reference) if qualifies else ZERO
    if support_price is None:
        return excess, None
    return excess, excess * (support_price - solar_j * prices.day_ahead)
